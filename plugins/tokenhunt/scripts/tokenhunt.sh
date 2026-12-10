#!/usr/bin/env bash
# Runs the tokenhunt analysis with uv if available, otherwise with python3 (3.9 or newer).
set -euo pipefail
script="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/analyze.py"
if command -v uv >/dev/null 2>&1; then
  exec uv run --no-project --script "$script" "$@"
fi
if command -v python3 >/dev/null 2>&1 && python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
  exec python3 "$script" "$@"
fi
echo "tokenhunt needs uv (https://docs.astral.sh/uv/) or Python 3.9+ on the PATH." >&2
exit 1
