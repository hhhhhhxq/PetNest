"""Installed keyboard companion, with no real keyboard access during tests."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtNetwork import QLocalSocket

from petnest.platforms import macos_input as component
from petnest.platforms.keyboard import create_keyboard_activity_monitor


def test_only_frozen_macos_uses_helper(monkeypatch, qtbot):
    from petnest.platforms.macos_keyboard import MacOSKeyboardActivityMonitor
    from petnest.platforms.windows_keyboard import WindowsKeyboardActivityMonitor

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert isinstance(
        create_keyboard_activity_monitor("darwin"), MacOSKeyboardActivityMonitor
    )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert isinstance(
        create_keyboard_activity_monitor("win32"), WindowsKeyboardActivityMonitor
    )
    monitor = create_keyboard_activity_monitor("darwin")
    assert isinstance(monitor, component.InstalledInputMonitor)
    assert monitor.status_message == "已关闭"
    assert monitor.authorization_target().name == "PetNest Input.app"
    assert not monitor.authorization_target().exists()
    monkeypatch.setattr(sys, "executable", "/tmp/PetNest.app/Contents/MacOS/PetNest")
    assert not monitor.start(lambda: None)
    assert monitor.status_message == component.LOCATION
    assert not monitor.authorization_target().exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="native signing and copying")
def test_install_survives_two_host_replacements_and_rejects_corruption(tmp_path):
    host = tmp_path / "PetNest.app"
    subprocess.run(["sh", "tools/build_macos_input.sh", str(host)], check=True)
    seed = host / "Contents/Helpers" / component.NAME
    root = tmp_path / "Input"
    installed = component.install_helper(seed, root)
    binary = installed / "Contents/MacOS/PetNestInput"
    initial = binary.stat()
    seed.rename(tmp_path / "old-seed")
    for _ in range(2):
        assert component.install_helper(seed, root) == installed
        assert binary.stat().st_ino == initial.st_ino
        assert binary.stat().st_mtime_ns == initial.st_mtime_ns
    binary.write_bytes(b"damaged")
    with pytest.raises(subprocess.CalledProcessError):
        component.install_helper(seed, root)
    assert binary.read_bytes() == b"damaged"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symbolic links")
def test_rejects_invalid_checksum_without_touching_installed_files(tmp_path):
    version = tmp_path / "v1"
    version.mkdir()
    checksum = version / "sha256"
    checksum.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="checksum"):
        component.install_helper(tmp_path, tmp_path)
    assert checksum.read_bytes() == b"invalid"
    external = tmp_path / "external"
    external.write_bytes(b"0" * 64)
    checksum.unlink()
    checksum.symlink_to(external)
    with pytest.raises(ValueError, match="checksum"):
        component.install_helper(tmp_path, tmp_path)
    assert external.read_bytes() == b"0" * 64


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symbolic links")
def test_refuse_link_to_other_directory(tmp_path):
    root = tmp_path / "Input"
    root.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        component.install_helper(tmp_path, root)


@pytest.fixture
def link(qtbot, monkeypatch, tmp_path):
    if sys.platform == "win32":
        pytest.skip("The installed Mac helper uses a Unix domain socket")
    app = component.InstalledInputMonitor()
    client = QLocalSocket()
    callbacks = []
    monkeypatch.setattr(app, "_install", lambda: tmp_path)
    monkeypatch.setattr(
        component, "_launch", lambda target, path, cb: callbacks.append((path, cb))
    )
    if sys.platform != "darwin":
        monkeypatch.setattr(component, "_peer_pid", lambda peer: os.getpid())
    yield app, client, callbacks
    app.stop()
    client.abort()


def connect(link, qtbot, activity):
    monitor, client, callbacks = link
    assert monitor.start(activity)
    path, launched = callbacks[-1]
    client.connectToServer(path)
    qtbot.waitUntil(
        lambda: client.state() == QLocalSocket.LocalSocketState.ConnectedState
    )
    launched(
        SimpleNamespace(
            processIdentifier=os.getpid,
            bundleURL=lambda: SimpleNamespace(path=lambda: str(monitor._install())),
        ),
        None,
    )
    qtbot.waitUntil(lambda: client.bytesAvailable() > 0)
    return bytes(client.readAll())


def frame(status=b"R", activity=0, keys=0, mouse=0):
    return status + bytes([activity]) + keys.to_bytes(16, "little") + bytes([mouse])


def test_keyboard_interaction_permissions_and_disconnect(qtbot, link):
    monitor, peer, _ = link
    keys, activity = [], []
    monitor.set_key_handler(lambda name, down: keys.append((name, down)))
    assert connect(link, qtbot, lambda: activity.append(True)) == b"K"
    peer.write(frame(b"P", 1, 1))
    qtbot.waitUntil(lambda: monitor.status_message == component.DENIED)
    assert not activity and keys == [("reset", False)]
    snapshot = frame(activity=1, keys=1 | (1 << 56), mouse=3)
    peer.write(snapshot[:6])
    peer.flush()
    qtbot.wait(10)
    assert not activity
    peer.write(snapshot[6:] + frame(keys=1))
    qtbot.waitUntil(lambda: ("ShiftL", False) in keys)
    assert monitor.status_message == component.READY
    assert activity == [True]
    assert ("MouseLeft", True) in keys and ("MouseRight", False) in keys
    assert monitor.reconcile_keys({"A", "ShiftL"}) == {"A"}
    peer.write(frame(b"P"))
    qtbot.waitUntil(lambda: monitor.status_message == component.DENIED)
    assert keys[-1] == ("reset", False) and not monitor.reconcile_keys({"A"})
    peer.disconnectFromServer()
    qtbot.waitUntil(lambda: len(link[2]) == 2)
    assert monitor.status_message == component.PENDING
    assert not monitor._heartbeat.isActive()
    link[2][-1][1](None, "failed launch")
    assert monitor.status_message == component.FAILED


def test_generic_activity_and_stop(qtbot, link):
    monitor, peer, callbacks = link
    activity = []
    assert connect(link, qtbot, lambda: activity.append(True)) == b"A"
    peer.write(frame(activity=1))
    qtbot.waitUntil(lambda: len(activity) == 1)
    assert not monitor._held
    monitor.stop()
    qtbot.waitUntil(
        lambda: peer.state() == QLocalSocket.LocalSocketState.UnconnectedState
    )
    assert not Path(callbacks[0][0]).exists()
    assert monitor.status_message == "已关闭"


def test_stopping_during_reconnect_never_relaunches_helper(qtbot, link):
    monitor, peer, callbacks = link
    assert connect(link, qtbot, lambda: None) == b"A"
    peer.write(frame(b"P"))
    qtbot.waitUntil(lambda: monitor.status_message == component.DENIED)
    peer.disconnectFromServer()
    qtbot.waitUntil(lambda: monitor.status_message == component.PENDING)
    monitor.stop()
    qtbot.wait(650)
    assert len(callbacks) == 1
    assert monitor.status_message == "已关闭"


def test_ignores_stale_launch_and_unrelated_peer(link, qtbot):
    monitor, peer, callbacks = link
    assert monitor.start(lambda: None)
    monitor.stop()
    assert monitor.start(lambda: None)
    callbacks[0][1](None, "late")
    assert monitor.status_message == component.PENDING
    path, launched = callbacks[-1]
    launched(
        SimpleNamespace(
            processIdentifier=lambda: os.getpid() + 1,
            bundleURL=lambda: SimpleNamespace(path=lambda: str(monitor._install())),
        ),
        None,
    )
    peer.connectToServer(path)
    qtbot.waitUntil(
        lambda: peer.state() == QLocalSocket.LocalSocketState.UnconnectedState
    )
    assert monitor._connection is None


@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS animation frames")
def test_native_short_taps_and_activity_only_frames(tmp_path):
    binary = tmp_path / "frames"
    subprocess.run(
        [
            "xcrun",
            "clang",
            "-fobjc-arc",
            "-Wall",
            "-Werror",
            "-framework",
            "AppKit",
            "-framework",
            "CoreGraphics",
            "-framework",
            "Security",
            "tests/macos_input_frames.m",
            "-o",
            str(binary),
        ],
        check=True,
    )
    subprocess.run([str(binary)], check=True, timeout=10)
