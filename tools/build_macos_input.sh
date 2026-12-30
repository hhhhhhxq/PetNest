#!/bin/sh
# Install a versioned, separately signed seed inside the host before signing it.
set -eu
cd "$(dirname "$0")/.."
contents="${1:?expected path to PetNest.app}/Contents/Helpers/PetNest Input.app/Contents"
mkdir -p "$contents/MacOS"
cp native/macos_input/Info.plist "$contents/Info.plist"
# Reuse the host icon so the new entry is identifiable in System Settings.
for icon in "$1"/Contents/Resources/*.icns; do
  [ -f "$icon" ] || continue
  mkdir -p "$contents/Resources"
  cp "$icon" "$contents/Resources/PetNestInput.icns"
  /usr/libexec/PlistBuddy -c "Add :CFBundleIconFile string PetNestInput.icns" "$contents/Info.plist"
  break
done
xcrun clang -arch "$(uname -m)" -mmacosx-version-min=12.0 -fobjc-arc -O2 -Wall -Werror \
  -framework AppKit -framework CoreGraphics -framework Security \
  native/macos_input/Input.m -o "$contents/MacOS/PetNestInput"
codesign --force --sign "${2:--}" --timestamp=none "$contents/.."
codesign --verify --strict "$contents/.."
