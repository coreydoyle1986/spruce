#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
arch="${1:-$(uname -m)}"
case "$arch" in
  arm64|aarch64) label="arm64" ;;
  x86_64|amd64) label="x64" ;;
  *) echo "Unknown Mac architecture: $arch" >&2; exit 1 ;;
esac
cd "$root"
python3 packaging/make_icons.py
iconutil -c icns packaging/icons/spruce.iconset -o packaging/icons/spruce.icns
python3 -m PyInstaller --noconfirm --clean packaging/spruce.spec
stage="$root/dist/Spruce-macos-${label}"
rm -rf "$stage"
mkdir -p "$stage"
cp -R "$root/dist/Spruce.app" "$stage/Spruce.app"
(
  cd "$stage"
  zip -qry "$root/dist/Spruce-macos-${label}.zip" Spruce.app
)
echo "$root/dist/Spruce-macos-${label}.zip"
