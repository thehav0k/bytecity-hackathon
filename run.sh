#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
  UVICORN=".venv/bin/uvicorn"
else
  PYTHON="${PYTHON:-python3}"
  UVICORN="uvicorn"
fi

# Load .env if present without exporting comments/blank lines or echoing values
if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source ".env"
  set +a
fi

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"

usage() {
  cat <<'EOF'
Usage: ./run.sh [command] [args...]

Commands:
  serve              Start Night Watch HTTP service (single worker; default)
  test               Run full pytest suite + Night 0 replay
  replay [URL]       Replay Night 0 (in-process if URL omitted)
  sim [URL]          Run 48-hour continuous simulation (in-process if URL omitted)
  verify [URL]       Run 51-case functional & latency suite (in-process if URL omitted)
  docker             Build and run the single-worker Docker container
EOF
}

cmd="${1:-serve}"
if [[ $# -gt 0 ]]; then
  shift
fi

case "$cmd" in
  serve|start)
    exec "$UVICORN" app.main:app --host "$HOST" --port "$PORT" --workers 1 "$@"
    ;;
  test)
    "$PYTHON" -m pytest -v "$@"
    "$PYTHON" scripts/replay.py tests/fixtures/night0.json -v
    ;;
  replay)
    if [[ $# -ge 1 ]]; then
      exec "$PYTHON" scripts/replay.py tests/fixtures/night0.json --url "$1" -v
    else
      exec "$PYTHON" scripts/replay.py tests/fixtures/night0.json -v
    fi
    ;;
  sim)
    if [[ $# -ge 1 ]]; then
      exec "$PYTHON" scripts/simulate_48h.py --url "$1"
    else
      exec "$PYTHON" scripts/simulate_48h.py
    fi
    ;;
  verify)
    if [[ $# -ge 1 ]]; then
      exec "$PYTHON" scripts/verify_live.py --url "$1"
    else
      exec "$PYTHON" scripts/verify_live.py
    fi
    ;;
  docker)
    docker build -t nightwatch .
    exec docker run --rm -p "${PORT}:${PORT}" -e PORT="$PORT" nightwatch
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    echo "Unknown command: $cmd" >&2
    usage >&2
    exit 2
    ;;
esac
