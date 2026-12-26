#!/bin/sh
# Run Dumbo on Linux. The project folder is the folder you are in, not the one this file is in.
# To type `dumbo` anywhere: ln -s /path/to/dumbo.sh ~/.local/bin/dumbo

here=$(dirname -- "$(readlink -f -- "$0")")

# A virtual environment next to this file wins, so a local install is used.
python="$here/.venv/bin/python"
[ -x "$python" ] || python=$(command -v python3) || {
    echo "Dumbo needs Python 3.10 or newer, and no python3 was found." >&2
    exit 1
}
exec "$python" "$here/dumbo.py" "$@"
