#!/usr/bin/env sh
# Sudarshan installer wrapper: finds Python 3.9 or newer and runs install.py
# with the same arguments. Set SUDARSHAN_PYTHON to choose the interpreter.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

is_supported_python() {
    "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1
}

PYTHON_BIN=""
if [ -n "${SUDARSHAN_PYTHON:-}" ]; then
    if ! is_supported_python "$SUDARSHAN_PYTHON"; then
        echo "ERROR: SUDARSHAN_PYTHON ($SUDARSHAN_PYTHON) is not Python 3.9 or newer" >&2
        exit 1
    fi
    PYTHON_BIN=$SUDARSHAN_PYTHON
else
    for candidate in python3 python; do
        if command -v "$candidate" >/dev/null 2>&1 && is_supported_python "$candidate"; then
            PYTHON_BIN=$candidate
            break
        fi
    done
fi

if [ -z "$PYTHON_BIN" ]; then
    echo "ERROR: Python 3.9 or newer is required (tried python3 and python; set SUDARSHAN_PYTHON to choose one)" >&2
    exit 1
fi

if [ ! -f "$SCRIPT_DIR/install.py" ]; then
    echo "ERROR: install.py not found next to install.sh. From a wheel install run: python -m install --agent-root PATH" >&2
    exit 1
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/install.py" "$@"
