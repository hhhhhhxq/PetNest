"""Prepare store updates off the UI thread, then swap only unmodified pets."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
import shutil
import tempfile

from .pet_package_importer import import_pet_package
from .pet_store_catalog import PetStoreItem
from .pet_store_service import PetStoreService
from .pet_store_state import PetStoreReceipt

LOGGER = logging.getLogger(__name__)


def _stamp(root: Path) -> dict[str, tuple[int, int, int]]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("宠物目录无效")
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("宠物资源中包含符号链接")
        if path.is_dir() or path.name == ".DS_Store":
            continue
        if not path.is_file():
            raise ValueError("宠物资源中包含特殊文件")
        stat = path.stat()
        files[path.relative_to(root).as_posix()] = (stat.st_size, stat.st_mtime_ns, stat.st_ino)
    return files


def _digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


@dataclass
class PreparedPet:
    item: PetStoreItem
    receipt: PetStoreReceipt
    stamp: dict[str, tuple[int, int, int]]
    stage: Path

    def discard(self) -> None:
        # Never delete the previous pet if restoring it failed.
        if not (self.stage / "previous").exists():
            shutil.rmtree(self.stage, ignore_errors=True)

    def apply(self, service: PetStoreService, reload_pet: Callable[[str], bool]) -> bool:
        identifier = self.item.identifier
        target = service.pets_root / identifier
        previous = self.stage / "previous"
        candidate = self.stage / identifier
        try:
            if service.state.receipt(identifier) != self.receipt or _stamp(target) != self.stamp:
                return False
            target.rename(previous)
            try:
                candidate.rename(target)
                if not reload_pet(identifier):
                    raise ValueError("新宠物无法载入")
                service.state.record_install(self.item)
            except Exception:
                if target.exists():
                    target.rename(candidate)
                previous.rename(target)
                reload_pet(identifier)
                raise
            shutil.rmtree(previous, ignore_errors=True)
            return True
        finally:
            self.discard()


def prepare_updates(service: PetStoreService) -> Iterator[PreparedPet]:
    receipts = service.state.load()
    if not receipts:
        return
    result = service.load_catalog()
    if result.offline:
        return
    for item in result.catalog.pets:
        receipt = receipts.get(item.identifier)
        if (receipt is None or item.updated_at <= receipt.catalog_updated_at
                or item.package.sha256 == receipt.package_sha256):
            continue
        original = service.cache.packages_root / f"{receipt.package_sha256}.zip"
        target = service.pets_root / item.identifier
        stage = None
        try:
            if not original.is_file() or _digest(original).hex() != receipt.package_sha256:
                continue
            stamp = _stamp(target)
            with tempfile.TemporaryDirectory(dir=service.cache.root) as tmp:
                baseline = import_pet_package(original, Path(tmp))
                if baseline.pet_id != item.identifier or _stamp(baseline.pet_root).keys() != stamp.keys():
                    continue
                if any(_digest(target / name) != _digest(baseline.pet_root / name) for name in stamp):
                    continue
            archive = service.cache.fetch_package(item.package)
            stage = Path(tempfile.mkdtemp(prefix=".store-update-", dir=service.pets_root))
            candidate = import_pet_package(archive, stage)
            if candidate.pet_id != item.identifier:
                raise ValueError("商店宠物 ID 不匹配")
            prepared = PreparedPet(item, receipt, stamp, stage)
            stage = None  # The receiving UI owns the staged directory now.
            yield prepared
        except Exception:
            LOGGER.warning("已跳过商店自动更新：%s", item.identifier, exc_info=True)
        finally:
            if stage is not None:
                shutil.rmtree(stage, ignore_errors=True)
