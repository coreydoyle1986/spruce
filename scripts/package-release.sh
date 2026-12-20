#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
name="spruce-1.0.3"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/$name"
rsync -a --exclude '.git' --exclude '.venv' --exclude 'venv' --exclude 'data' --exclude '.env' \
  --exclude '__pycache__' --exclude '*.sqlite3' --exclude '.pytest_cache' \
  --exclude 'dist' --exclude 'build' --exclude 'packaging/icons' \
  "$root/" "$stage/$name/"
(
  cd "$stage"
  zip -qr "$root/${name}.zip" "$name"
)
echo "$root/${name}.zip"
