"""macOS 打包脚本的可选 Firebase 配置检查。"""

from pathlib import Path


def test_macos_build_includes_service_management_bridge() -> None:
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    requirements = Path("requirements.txt").read_text(encoding="utf-8")
    build_script = Path("build_macos.sh").read_text(encoding="utf-8")

    marker = "pyobjc-framework-ServiceManagement>=12.2,<13; sys_platform == 'darwin'"
    assert marker in pyproject
    assert marker in requirements
    assert "--hidden-import ServiceManagement" in build_script


def test_macos_build_includes_google_services_when_present() -> None:
    contents = Path("build_macos.sh").read_text(encoding="utf-8")
    ignored = Path(".gitignore").read_text(encoding="utf-8")

    assert '[ -f "google-services.json" ]' in contents
    assert "--add-data google-services.json:." in contents
    assert "/google-services.json" in ignored
    assert "pets/sample_pet:pets/sample_pet" in contents
    assert "PetNestUpdater" in contents
    assert "src/petnest_launcher.py" in contents
    assert "codesign --force --deep --sign -" in contents
    assert "PetNest-macOS-$ARCH-$VERSION.zip" in contents
    assert "app-update-macos-arm64.json" in contents
    assert "app-update-macos.json" in contents
    assert "codex-pricing.json:petnest/core" in contents


def test_packaged_mac_uses_system_certificates_without_overwriting_user_settings(monkeypatch) -> None:
    import os
    import runpy

    hook = "tools/pyinstaller_hooks/macos_system_ca.py"
    assert f"--runtime-hook {hook}" in Path("build_macos.sh").read_text(encoding="utf-8")
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    isfile = os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda path: path == "/etc/ssl/cert.pem" or isfile(path))
    runpy.run_path(hook)
    assert os.environ["SSL_CERT_FILE"] == "/etc/ssl/cert.pem"
    monkeypatch.setenv("SSL_CERT_FILE", "/custom/ca.pem")
    runpy.run_path(hook)
    assert os.environ["SSL_CERT_FILE"] == "/custom/ca.pem"
