#!/bin/sh
set -eu
root=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
exec "$root/runtime/macos-arm64/bin/python3.12" -I -B "$root/app/start.py"
