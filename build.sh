#!/bin/sh
# Build dist/rak: one executable file, which only needs the python3 of Debian 12.
# Usage: build.sh [version], such as v1.2.0. Without it, the build is called "dev".
set -eu
cd "$(dirname "$0")"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p dist "$work/rak"
cp rak/*.py "$work/rak/"
mv "$work/rak/__main__.py" "$work/__main__.py"
if [ $# -gt 0 ]; then sed -i "s/^__version__ = .*/__version__ = \"$1\"/" "$work/rak/__init__.py"; fi
python3 -m zipapp "$work" --python "/usr/bin/python3 -I" --compress --output dist/rak
echo "dist/rak"
