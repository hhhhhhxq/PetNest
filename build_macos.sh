#!/usr/bin/env sh
set -eu
VENV="${PETNEST_VENV:-.venv}"
if [ ! -x "$VENV/bin/python" ]; then
  echo "未找到 .venv，请先创建并安装依赖。" >&2
  exit 1
fi
. "$VENV/bin/activate"
case "$(python -c 'import platform; print(platform.machine())')" in
  x86_64) ARCH=x64; MANIFEST=app-update-macos.json ;;
  arm64) ARCH=arm64; MANIFEST=app-update-macos-arm64.json ;;
  *) echo "不支持的 macOS 架构" >&2; exit 1 ;;
esac
VERSION="$(PYTHONPATH=src python -c 'from petnest import __version__; print(__version__)')"
RESOURCE_DATA="--add-data pets/sample_pet:pets/sample_pet --add-data pets/keyboard_cat:pets/keyboard_cat --add-data assets:assets --add-data src/petnest/core/codex-pricing.json:petnest/core"
if [ -d "effects" ]; then
  RESOURCE_DATA="$RESOURCE_DATA --add-data effects:effects"
fi
if [ -f "google-services.json" ]; then
  RESOURCE_DATA="$RESOURCE_DATA --add-data google-services.json:."
fi
pyinstaller --noconfirm --clean --onefile --console --name PetNestUpdater --paths src src/petnest_updater.py
pyinstaller --noconfirm --clean --onedir --windowed --additional-hooks-dir tools/pyinstaller_hooks --name PetNest \
  --runtime-hook tools/pyinstaller_hooks/macos_system_ca.py --osx-bundle-identifier com.petnest.app \
  --hidden-import ServiceManagement --hidden-import Quartz --hidden-import CoreFoundation \
  --icon assets/icons/petnest-app.png \
  --paths src $RESOURCE_DATA src/petnest_launcher.py
cp dist/PetNestUpdater dist/PetNest.app/Contents/MacOS/PetNestUpdater
chmod +x dist/PetNest.app/Contents/MacOS/PetNestUpdater
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VERSION" dist/PetNest.app/Contents/Info.plist
if ! /usr/libexec/PlistBuddy -c "Set :CFBundleVersion $VERSION" dist/PetNest.app/Contents/Info.plist 2>/dev/null; then
  /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string $VERSION" dist/PetNest.app/Contents/Info.plist
fi
sh tools/build_macos_input.sh dist/PetNest.app
codesign --force --deep --sign - dist/PetNest.app
codesign --verify --deep --strict dist/PetNest.app
mkdir -p dist/release
ARCHIVE="PetNest-macOS-$ARCH-$VERSION.zip"
ditto -c -k --keepParent --norsrc dist/PetNest.app "dist/release/$ARCHIVE"
python tools/create_app_update_manifest.py --version "$VERSION" --platform "macos-$ARCH" \
  --installer "dist/release/$ARCHIVE" --output "dist/release/$MANIFEST" \
  --notes-file "docs/release-notes-$VERSION.txt" \
  --url "https://github.com/hhhhhhxq/PetNest/releases/download/v$VERSION/$ARCHIVE"
echo "macOS 更新包：dist/release/$ARCHIVE"
