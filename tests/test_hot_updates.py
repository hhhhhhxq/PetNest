"""Offline checks for automatic updates, including real local pet archives."""

from dataclasses import replace
from datetime import timedelta
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from PySide6.QtWidgets import QDialog

from petnest.app import PetNest
from petnest.core import codex_pricing as pricing, codex_usage as usage, macos_updater, windows_updater
from petnest.core.app_update import (
    AppUpdateAsset, AppUpdateCheckResult, AppUpdateError, AppUpdateInfo, is_official_build,
)
from petnest.core.pet_updates import prepare_updates
from petnest.core.settings_manager import SettingsManager
from petnest.ui.settings_dialog import SettingsDialog
from tests.test_pet_store_service import _service
from tools.create_sample_pet import create_sample_pet


def _new_prices():
    raw = json.loads(pricing.BUNDLED.read_bytes())
    raw["version"] += 1
    raw["models"]["gpt-6.3-astra"].update(usd=[1, 0.1, 10], credits=[10, 1, 50], fast=3)
    return raw


def _feed(monkeypatch, raw):
    def open_feed(request, timeout):
        assert request.full_url == pricing.URL
        body = BytesIO(json.dumps(raw).encode())
        body.geturl = lambda: pricing.URL
        return body
    monkeypatch.setattr(pricing, "urlopen", open_feed)


def test_online_price_update_is_atomic_and_survives_offline_restart(tmp_path, monkeypatch):
    before = pricing.active
    monkeypatch.setattr(pricing, "active", before)
    cache = tmp_path / "cache.json"
    _feed(monkeypatch, _new_prices())
    prices = pricing.fetch(cache)
    assert pricing.active is before
    assert pricing.activate(prices)
    assert usage.codex_model_api_rates("GPT-6.3-ASTRA") == (1, 0.1, 10)
    tokens = usage.CodexTokenUsage(input_tokens=1_000_000, total_tokens=1_000_000)
    assert usage._weighted_credits("gpt-6.3-astra", tokens, "fast") == 30
    assert usage._weighted_credits("gpt-6.3-astra", tokens, "fast", before) == 400
    assert not pricing.activate(before)
    assert pricing.fetch(cache) is None
    pricing.active = before
    pricing.restore(cache)
    assert pricing.active.version == before.version + 1
    assert usage.LocalCodexUsage().weight_version == prices.version
    cache.write_text("{")
    pricing.restore(cache)
    assert pricing.active.version == prices.version


@pytest.mark.parametrize("bad", [
    {"fast": True}, {"ultrafast": -5}, {"usd": [1, 2]}, {"credits": [1, 2, float("nan")]},
    {"context": 0}, {"flex": "true"}, {"script": "invalid"},
])
def test_bad_prices_never_overwrite_cache(tmp_path, monkeypatch, bad):
    cache = tmp_path / "prices.json"
    cache.write_bytes(b"old")
    raw = _new_prices()
    raw["models"]["gpt-6.3-astra"].update(bad)
    _feed(monkeypatch, raw)
    with pytest.raises(ValueError):
        pricing.fetch(cache)
    assert cache.read_bytes() == b"old"


def _pet_update(tmp_path):
    service, cache, item = _service(tmp_path)
    cache.root = tmp_path
    cache.packages_root = tmp_path / "packages"
    cache.packages_root.mkdir()
    original = cache.package.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    (cache.packages_root / f"{digest}.zip").write_bytes(original)
    old = replace(item, package=replace(item.package, sha256=digest))
    service.confirm_install(service.install(old))
    cache.package = tmp_path / "new.zip"
    with ZipFile(BytesIO(original)) as src, ZipFile(cache.package, "w") as dest:
        for path in src.namelist():
            data = src.read(path)
            if path == "pet.json":
                data = json.dumps({**json.loads(data), "name": "New pet"}).encode()
            dest.writestr(path, data)
    new = replace(item, updated_at=item.updated_at + timedelta(days=1))
    cache.catalog = SimpleNamespace(pets=(new,))
    return service, service.pets_root / item.identifier / "pet.json"


def test_pet_rejected_by_runtime_restores_original_and_receipt(tmp_path):
    service, config = _pet_update(tmp_path)
    before = config.read_bytes()
    receipt = service.state.receipt("sample_pet")
    pet, = prepare_updates(service)
    with pytest.raises(ValueError, match="无法载入"):
        pet.apply(service, lambda _: False)
    assert config.read_bytes() == before
    assert service.state.receipt("sample_pet") == receipt
    pet, = prepare_updates(service)
    assert pet.apply(service, lambda _: True)
    assert json.loads(config.read_bytes())["name"] == "New pet"
    assert list(prepare_updates(service)) == []


def test_pet_edited_before_or_during_download_is_kept(tmp_path):
    service, config = _pet_update(tmp_path)
    pet, = prepare_updates(service)
    modified = config.read_bytes() + b" "
    config.write_bytes(modified)
    assert not pet.apply(service, lambda _: True)
    assert list(prepare_updates(service)) == []
    assert config.read_bytes() == modified


def _release():
    return AppUpdateInfo("0.2.0", "macos-arm64", AppUpdateAsset(
        "https://github.com/hhhhhhxq/PetNest/releases/download/v0.2.0/PetNest-macOS-arm64-0.2.0.zip",
        3, hashlib.sha256(b"zip").hexdigest(),
    ))


def test_only_matching_project_release_is_automatic():
    info = _release()
    assert is_official_build(info, "darwin", "arm64")
    assert not is_official_build(info, "darwin", "x86_64")
    assert not is_official_build(info, "win32", "AMD64")
    other = replace(info, asset=replace(info.asset, url=info.asset.url.replace("PetNest/", "Other/")))
    assert not is_official_build(other, "darwin", "arm64")
    windows = replace(info, platform="windows-x64", asset=replace(
        info.asset, url=info.asset.url.replace("macOS-arm64", "Setup").replace(".zip", ".exe")))
    assert is_official_build(windows, "win32", "AMD64")


@pytest.fixture
def app(qtbot, tmp_path):
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"),
                          enable_tray=False)
    qtbot.addWidget(application.window)
    yield application
    application.shutdown()


def test_source_mode_and_auto_update_switch(app, monkeypatch, qtbot):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert not app._can_auto_install(_release())
    dialog = SettingsDialog(app.settings, initial_section="app_update")
    qtbot.addWidget(dialog)
    assert dialog.automatic_updates_input.isChecked()
    dialog.automatic_updates_input.setChecked(False)
    app.apply_settings(dialog.updated_settings())
    dialog.reject()
    assert not app.settings_manager.load().automatic_updates
    app._check_updates()
    assert app._hot_worker is None and app._app_update_worker is None


def test_automatic_install_waits_for_dialog_and_does_not_repeat(app, monkeypatch, tmp_path, qtbot):
    info = _release()
    calls = []
    installer = tmp_path / "installer.zip"
    installer.write_bytes(b"zip")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("petnest.app.platform.machine", lambda: "arm64")
    def download(update, *, automatic):
        calls.append((update, automatic))
        app._automatic_download = automatic
        app._app_update_results.put(("downloaded", (info, installer)))
    monkeypatch.setattr(app, "_schedule_app_update_download", download)
    monkeypatch.setattr(app, "_launch_app_installer", lambda *args: calls.append(args))
    editor = QDialog()
    qtbot.addWidget(editor)
    editor.show()
    app._app_update_results.put(("auto-check", AppUpdateCheckResult(True, False, info)))
    app._drain_app_update_results()
    assert calls == [(info, True)] and not app._shutdown
    editor.close()
    app._drain_app_update_results()
    assert calls[-1] == (installer, info.asset.sha256) and app._shutdown
    assert not app._can_auto_install(info)


def test_macos_reopens_previous_app_on_bad_digest(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(macos_updater, "wait_for_process_exit", lambda _: True)
    target = tmp_path / "PetNest.app"
    target.mkdir()
    archive = tmp_path / "bad.zip"
    archive.write_bytes(b"bad")
    calls = []
    monkeypatch.setattr(macos_updater.subprocess, "run", lambda cmd, **kwargs: calls.append(cmd))
    with pytest.raises(AppUpdateError, match="SHA-256"):
        macos_updater.run_macos_update(macos_updater.MacUpdaterArguments(1, archive, target, "0" * 64))
    assert calls == [["/usr/bin/open", "-n", str(target)]]


def test_windows_rechecks_digest_before_install(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(windows_updater, "wait_for_process_exit", lambda _: True)
    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"bad")
    monkeypatch.setattr(windows_updater, "_run_elevated_installer", lambda _: pytest.fail("unexpected launch"))
    with pytest.raises(AppUpdateError, match="SHA-256"):
        windows_updater.run_installer(windows_updater.UpdaterArguments(1, installer, sha256="0" * 64))


def test_local_source_price_check_refreshes_ui_without_restart(app, monkeypatch, tmp_path, qtbot):
    local = tmp_path / "codex-pricing.json"
    local.write_text(json.dumps(_new_prices()))
    monkeypatch.setattr(pricing, "BUNDLED", local)
    monkeypatch.setattr(pricing, "active", pricing.active)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(app, "_schedule_resource_check", lambda **kwargs: None)
    calls = []
    app._codex_usage_dialog = SimpleNamespace(refresh_prices=lambda: calls.append("updated"), close=lambda: None)
    app._check_updates(force=True)
    qtbot.waitUntil(lambda: not app._hot_worker.is_alive(), timeout=5000)
    app._drain_app_update_results()
    assert calls == ["updated"]
    assert usage.codex_model_api_rates("gpt-6.3-astra") == (1, 0.1, 10)
    assert app._app_update_worker is None and not app._shutdown
    app._codex_usage_dialog = None


def test_mac_launch_failure_restores_old_bundle(tmp_path, monkeypatch):
    import subprocess
    target = tmp_path / "PetNest.app"
    target.mkdir()
    (target / "old").write_bytes(b"old")
    archive = tmp_path / "release.zip"
    with ZipFile(archive, "w") as package:
        package.writestr("PetNest.app/Contents/Info.plist", b"test")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(macos_updater, "wait_for_process_exit", lambda _: True)
    monkeypatch.setattr(macos_updater, "_verify_app_bundle", lambda _: None)
    launches = []

    def invoke(cmd, **kwargs):
        if cmd[0] == "/usr/bin/ditto":
            (Path(cmd[-1]) / "PetNest.app").mkdir()
        else:
            launches.append((target / "old").exists())
            if len(launches) == 1:
                raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(macos_updater.subprocess, "run", invoke)
    with pytest.raises(AppUpdateError, match="恢复旧版本"):
        macos_updater.run_macos_update(macos_updater.MacUpdaterArguments(1, archive, target))
    assert launches == [False, True]
    assert (target / "old").read_bytes() == b"old"


def test_price_refresh_keeps_selected_peer_and_cycle(tmp_path, qtbot):
    from petnest.ui.codex_usage_dialog import CodexUsageDialog
    from tests.test_codex_usage_dialog import _report

    report = _report(tmp_path)
    peer = usage.CodexDeviceUsageSnapshot.from_report(report, device_id="other", device_label="Office")
    path = tmp_path / "history.json"
    store = usage.CodexDeviceUsageStore(usage.codex_device_usage_path(path))
    peer = replace(peer, account_key="b" * 24)
    store.save(peer)
    store.save(replace(peer, window_resets_at=peer.window_resets_at - 7 * 86400))
    dialog = CodexUsageDialog(path, auto_refresh=False, client_factory=lambda: SimpleNamespace(fetch_report=lambda: report))
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.cycle_selector.setCurrentIndex(1)
    selected = dialog.cycle_selector.currentData()
    assert selected is not None
    dialog.refresh_prices()
    qtbot.waitUntil(lambda: dialog._worker is None)
    assert dialog.account_selector.currentData() == peer.account_key
    assert dialog.cycle_selector.currentData() == selected


def test_packager_includes_ssl_runtime_data_only_when_present(tmp_path, monkeypatch):
    import runpy
    import ssl

    hook = Path("tools/pyinstaller_hooks/hook-ssl.py")
    for script in ("build_macos.sh", "build_windows.bat"):
        assert "--additional-hooks-dir tools/pyinstaller_hooks" in Path(script).read_text(encoding="utf-8")
    monkeypatch.setattr(ssl, "__file__", str(tmp_path / "ssl.py"))
    assert runpy.run_path(str(hook))["datas"] == []
    bundle = tmp_path / "codex-rejected-cas.pem"
    bundle.write_text("test data")
    assert runpy.run_path(str(hook))["datas"] == [(str(bundle), ".")]
