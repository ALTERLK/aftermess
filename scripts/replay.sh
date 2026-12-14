#!/usr/bin/env bash
set -eu
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if [[ -x "$here/../.venv/bin/python" ]]; then
    python="$here/../.venv/bin/python"
elif [[ -x "$here/../.venv/Scripts/python.exe" ]]; then
    python="$here/../.venv/Scripts/python.exe"
else
    python=python3
fi
exec "$python" -I -B -X utf8 "$here/replay.py" -- "$@"
