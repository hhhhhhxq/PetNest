"""Versioned, data-only Codex prices. A scan holds one immutable price list."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
import sys
from types import MappingProxyType
from typing import Mapping
from urllib.request import Request, urlopen
from uuid import uuid4

BUNDLED = Path(__file__).with_name("codex-pricing.json")
URL = "https://raw.githubusercontent.com/hhhhhhxq/PetNest/main/src/petnest/core/codex-pricing.json"
MAX_BYTES = 128 * 1024


@dataclass(frozen=True)
class ModelPrice:
    credits: tuple[float, float, float]
    usd: tuple[float, float, float]
    fast: float | None = None
    ultrafast: float | None = None
    context: int | None = None
    flex: bool = False


@dataclass(frozen=True)
class PriceList:
    version: int
    reviewed: str
    models: Mapping[str, ModelPrice]


def _number(value: object, maximum: int) -> bool:
    return type(value) in (float, int) and 0 < value <= maximum


def parse(payload: bytes) -> PriceList:
    if len(payload) > MAX_BYTES:
        raise ValueError("价目表过大")
    raw = json.loads(payload)
    if not isinstance(raw, dict) or type(raw.get("schema")) is not int or raw["schema"] != 1:
        raise ValueError("不支持的价目表格式")
    version, reviewed, rows = raw.get("version"), raw.get("reviewed"), raw.get("models")
    if type(version) is not int or not 1 <= version <= 1_000_000:
        raise ValueError("价目表版本无效")
    if not isinstance(reviewed, str) or date.fromisoformat(reviewed).isoformat() != reviewed:
        raise ValueError("价格核对日期无效")
    if not isinstance(rows, dict) or not 1 <= len(rows) <= 256:
        raise ValueError("价目表模型数量无效")
    models = {}
    for name, row in rows.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,79}", name) or not isinstance(row, dict):
            raise ValueError("模型名称或费率无效")
        if row.keys() - ModelPrice.__dataclass_fields__.keys():
            raise ValueError(f"{name} 包含未知字段")
        for key in ("credits", "usd"):
            rates = row.get(key)
            if not isinstance(rates, list) or len(rates) != 3 or not all(_number(v, 10**6) for v in rates):
                raise ValueError(f"{name} 单价无效")
            row[key] = tuple(rates)
        for key in ("fast", "ultrafast"):
            if key in row and not _number(row[key], 100):
                raise ValueError(f"{name} 速度倍率无效")
        if "context" in row and (type(row["context"]) is not int or not 1 <= row["context"] <= 10**8):
            raise ValueError(f"{name} 上下文长度无效")
        if not isinstance(row.get("flex", False), bool):
            raise ValueError(f"{name} Flex 设置无效")
        models[name] = ModelPrice(**row)
    return PriceList(version, reviewed, MappingProxyType(models))


def _read(path: Path) -> bytes:
    with path.open("rb") as stream:
        return stream.read(MAX_BYTES + 1)


active = parse(_read(BUNDLED))


def activate(prices: PriceList) -> bool:
    global active
    if prices.version <= active.version or not active.models.keys() <= prices.models.keys():
        return False
    active = prices
    return True


def restore(cache: Path) -> None:
    try:
        activate(parse(_read(cache)))
    except (OSError, ValueError, RecursionError):
        pass  # The bundled rates remain available offline.


def fetch(cache: Path) -> PriceList | None:
    """Stage a complete newer list on disk before handing it to the UI."""
    if not getattr(sys, "frozen", False):
        # A developer can verify a local revision before publishing it.
        local = parse(_read(BUNDLED))
        if local.version > active.version and active.models.keys() <= local.models.keys():
            return local
    with urlopen(Request(URL, headers={"Cache-Control": "no-cache"}), timeout=12) as response:
        if response.geturl() != URL:
            raise ValueError("价格地址不匹配")
        payload = response.read(MAX_BYTES + 1)
    prices = parse(payload)
    if prices.version <= active.version:
        return None
    if not active.models.keys() <= prices.models.keys():
        raise ValueError("新价目表缺少历史模型")
    cache.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(payload)
        temporary.replace(cache)
    finally:
        temporary.unlink(missing_ok=True)
    return prices
