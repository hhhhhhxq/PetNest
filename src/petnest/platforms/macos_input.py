"""Installed macOS builds use a separately authorised, per-user animation helper."""

from __future__ import annotations

import hashlib
import plistlib
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.parsers.expat import ExpatError

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QLocalServer

from petnest.platforms.physical_keys import MAC_KEYS

NAME = "PetNest Input.app"
FRAME_SIZE = 19  # status, activity, 128 physical-key bits, left/right mouse bits
PENDING = "正在连接 PetNest Input…"
DENIED = "请前往「我的宠物」，允许 PetNest Input 使用输入监控"
FAILED = "PetNest Input 连接中断，请重新检查"
LOCATION = "请将 PetNest.app 移到「应用程序」文件夹再启动键盘互动"
INVALID = "PetNest Input 校验失败，请检查组件或重新安装"
READY = "监听正常"


def _validate(app: Path) -> str:
    """Pin the installed executable across builds, even when the bundled seed changes."""
    contents = app / "Contents"
    binary = contents / "MacOS/PetNestInput"
    if app.is_symlink() or any(path.is_symlink() for path in app.rglob("*")):
        raise ValueError("Unexpected link in helper")
    try:
        info = plistlib.loads((contents / "Info.plist").read_bytes())
    except (ExpatError, plistlib.InvalidFileException) as error:
        raise ValueError("Invalid helper metadata") from error
    if not isinstance(info, dict) or (
        info.get("CFBundleIdentifier") != "com.petnest.input"
        or info.get("CFBundleExecutable") != binary.name
        or info.get("CFBundleVersion") != "1"
    ):
        raise ValueError("Unexpected helper version or identity")
    subprocess.run(
        [
            "/usr/bin/codesign",
            "--verify",
            "--strict",
            '-R=identifier "com.petnest.input"',
            str(app),
        ],
        check=True,
        capture_output=True,
        timeout=5,
    )
    return hashlib.sha256(binary.read_bytes()).hexdigest()


def install_helper(seed: Path, directory: Path) -> Path:
    """Install once, atomically. App upgrades must not re-sign an authorised copy."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    version = directory / "v1"
    if directory.is_symlink() or version.is_symlink():
        raise ValueError("Unexpected installation link")
    if not version.exists():
        digest = _validate(seed)
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            staging = Path(tmp) / "v1"
            staging.mkdir(mode=0o700)
            subprocess.run(
                ["/usr/bin/ditto", str(seed), str(staging / NAME)],
                check=True,
                capture_output=True,
                timeout=10,
            )
            if _validate(staging / NAME) != digest:
                raise ValueError("Invalid helper copy")
            (staging / "sha256").write_text(digest, encoding="ascii")
            staging.rename(version)
    target = version / NAME
    checksum = version / "sha256"
    if checksum.is_symlink() or not checksum.is_file() or checksum.stat().st_size != 64:
        raise ValueError("Invalid helper checksum file")
    if _validate(target) != checksum.read_text(encoding="ascii"):
        raise ValueError("Installed helper changed")
    return target


def _launch(target, address, completion):
    from AppKit import NSWorkspace, NSWorkspaceOpenConfiguration
    from Foundation import NSURL

    config = NSWorkspaceOpenConfiguration.configuration()
    config.setActivates_(False)
    config.setAddsToRecentItems_(False)
    config.setCreatesNewApplicationInstance_(True)
    config.setArguments_([address])
    NSWorkspace.sharedWorkspace().openApplicationAtURL_configuration_completionHandler_(
        NSURL.fileURLWithPath_(str(target)), config, completion
    )


def _peer_pid(connection):
    # Darwin SOL_LOCAL / LOCAL_PEERPID. Duplicate so Qt retains ownership.
    with socket.fromfd(
        connection.socketDescriptor(), socket.AF_UNIX, socket.SOCK_STREAM
    ) as peer:
        return peer.getsockopt(0, 2)


class InstalledInputMonitor(QObject):
    """One private local connection per enabled session, closed on stop or quit."""

    supported = True
    _launched = Signal(int, int)

    def __init__(self):
        super().__init__()
        self.status_message = "已关闭"
        self._handler = self._activity = None
        self._held = set()
        self._server = self._connection = self._directory = None
        self._pid = None
        self._generation = 0
        self._retried = False
        self._buffer = bytearray()
        self._launched.connect(self._accept_launch)
        self._timeout = QTimer(self, singleShot=True, interval=12000)
        self._timeout.timeout.connect(self._failed)
        self._heartbeat = QTimer(self, interval=2000)
        self._heartbeat.timeout.connect(self._send_mode)

    @staticmethod
    def authorization_target():
        return Path.home() / "Library/Application Support/PetNest/Input/v1" / NAME

    def _install(self):
        executable = Path(sys.executable).resolve()
        suffix = Path("Applications/PetNest.app/Contents/MacOS/PetNest")
        if executable not in (Path("/") / suffix, Path.home() / suffix):
            raise PermissionError(LOCATION)
        seed = executable.parents[1] / "Helpers" / NAME
        return install_helper(seed, self.authorization_target().parents[1])

    def start(self, on_activity):
        # A running session includes waiting for user consent. Only 'R' frames
        # can activate the pet. No host preflight or automatic permission prompt.
        if self._server is not None:
            return True
        self._retried = False
        try:
            target = self._install()
            self._directory = tempfile.TemporaryDirectory(prefix="pn-", dir="/tmp")
            self._server = QLocalServer(self)
            self._server.newConnection.connect(self._accept)
            address = str(Path(self._directory.name) / "input")
            if not self._server.listen(address):
                raise OSError("Cannot bind private socket")
            self.status_message = PENDING
            self._activity = on_activity
            self._timeout.start()
            generation = self._generation

            def launched(app, error):
                pid = -1
                if (
                    app is not None
                    and error is None
                    and app.bundleURL() is not None
                    and Path(app.bundleURL().path()).resolve() == target.resolve()
                ):
                    pid = app.processIdentifier()
                self._launched.emit(generation, pid)

            _launch(target, address, launched)
            return True
        except (
            OSError,
            ValueError,
            subprocess.SubprocessError,
            ImportError,
            RuntimeError,
            AttributeError,
        ) as exc:
            self.stop()
            self.status_message = LOCATION if str(exc) == LOCATION else INVALID
            return False

    def _accept_launch(self, generation, pid):
        if generation != self._generation:
            return
        if pid <= 0:
            self._failed()
            return
        self._pid = pid
        self._accept()

    def _accept(self):
        if not self._server or not self._pid or self._connection:
            return
        while self._server.hasPendingConnections():
            candidate = self._server.nextPendingConnection()
            try:
                if _peer_pid(candidate) == self._pid:
                    self._connection = candidate
                    break
            except OSError:
                pass
            candidate.abort()
            candidate.deleteLater()
        if self._connection:
            self._server.close()
            self._connection.readyRead.connect(self._read)
            self._connection.disconnected.connect(self._failed)
            self._heartbeat.start()
            self._send_mode()

    def _send_mode(self):
        if self._connection:
            self._connection.write(b"K" if self._handler else b"A")

    def set_key_handler(self, handler):
        self._handler = handler
        self._held.clear()
        self._send_mode()

    def reconcile_keys(self, keys):
        return keys & self._held

    def _read(self):
        if not self._connection:
            return
        self._buffer.extend(bytes(self._connection.readAll()))
        while len(self._buffer) >= FRAME_SIZE:
            frame = self._buffer[:FRAME_SIZE]
            del self._buffer[:FRAME_SIZE]
            self._timeout.start()
            if frame[0] != ord("R"):
                status = DENIED if frame[0] == ord("P") else FAILED
                if self.status_message != status:
                    self.status_message = status
                    self._reset()
                continue
            self.status_message = READY
            if frame[1] and self._activity:
                self._activity()
            if not self._handler:
                continue
            mask = int.from_bytes(frame[2:18], "little")
            current = {name for code, name in MAC_KEYS.items() if mask & (1 << code)}
            if frame[18] & 1:
                current.add("MouseLeft")
            if frame[18] & 2:
                current.add("MouseRight")
            previous, self._held = self._held, current
            for key in sorted(previous ^ current):
                self._handler(key, key in current)

    @property
    def input_permission_required(self) -> bool | None:
        """Only a reply from the running helper settles the migration check."""
        if self.status_message == DENIED:
            return True
        if self.status_message == READY:
            return False
        return None

    def request_permission(self):
        from PySide6.QtGui import QDesktopServices

        if self._connection and self.status_message == DENIED:
            self._connection.write(b"P")
            QDesktopServices.openUrl(
                QUrl(
                    "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"
                )
            )

    def _reset(self):
        self._held.clear()
        if self._handler:
            self._handler("reset", False)

    def _failed(self):
        # macOS may terminate the waiting process on a grant. Relaunch once
        # for this session, without repeating the permission request.
        retry = not self._retried and self.status_message in (DENIED, READY)
        activity = self._activity
        self.stop()
        if retry and activity:
            self.status_message = PENDING
            generation = self._generation

            def reconnect():
                if generation == self._generation:
                    self.start(activity)
                    self._retried = True

            QTimer.singleShot(500, self, reconnect)
        else:
            self.status_message = FAILED

    def stop(self):
        self._generation += 1
        self._heartbeat.stop()
        self._timeout.stop()
        if self._connection:
            self._connection.disconnected.disconnect(self._failed)
            self._connection.abort()
            self._connection.deleteLater()
            self._connection = None
        if self._server:
            self._server.close()
            self._server.deleteLater()
            self._server = None
        if self._directory:
            self._directory.cleanup()
            self._directory = None
        self._pid = self._activity = None
        self._buffer.clear()
        self._reset()
        self.status_message = "已关闭"
