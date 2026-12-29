#!/bin/sh
# Build dist/rak: one executable file, which only needs the python3 of Debian 12.
set -eu
cd "$(dirname "$0")"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p dist "$work/rak"
cp rak/*.py "$work/rak/"
mv "$work/rak/__main__.py" "$work/__main__.py"
python3 -m zipapp "$work" --python "/usr/bin/python3 -I" --compress --output dist/rak
echo "dist/rak"
