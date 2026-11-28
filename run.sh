#!/bin/sh
# One entry point, no shell activation and no Node/Docker required.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$ROOT"
COMMAND=${1:-help}
if [ "$#" -gt 0 ]; then shift; fi
PY="$ROOT/.venv/bin/python"

require_setup() {
    if [ ! -x "$PY" ]; then
        echo 'Run ./run.sh setup first.' >&2
        exit 1
    fi
}

case "$COMMAND" in
    setup)
        command -v uv >/dev/null 2>&1 || { echo 'Install uv first: https://docs.astral.sh/uv/' >&2; exit 1; }
        uv sync --locked
        "$PY" scripts/postgres.py install
        "$PY" scripts/postgres.py start
        "$PY" -m app.cli db-init
        ;;
    start-db|stop-db|status-db|backup-db)
        require_setup
        case "$COMMAND" in
            start-db) ACTION=start ;;
            stop-db) ACTION=stop ;;
            status-db) ACTION=status ;;
            backup-db) ACTION=backup ;;
        esac
        "$PY" scripts/postgres.py "$ACTION"
        ;;
    start)
        require_setup
        "$PY" scripts/postgres.py start
        exec "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port 8000 "$@"
        ;;
    ingest)
        require_setup
        "$PY" scripts/postgres.py start
        exec "$PY" -m app.cli ingest "$@"
        ;;
    demo)
        require_setup
        "$PY" scripts/postgres.py start
        exec "$PY" scripts/verify_sample.py "$@"
        ;;
    stats|inspect|db-init|ask)
        require_setup
        exec "$PY" -m app.cli "$COMMAND" "$@"
        ;;
    test)
        require_setup
        "$PY" scripts/postgres.py start
        RUN_DB_TESTS=1 "$PY" -m pytest "$@"
        ;;
    build-css)
        require_setup
        exec "$PY" scripts/build_css.py
        ;;
    browser-test)
        require_setup
        exec "$PY" scripts/browser_checks.py "$@"
        ;;
    gemini-demo)
        require_setup
        exec "$PY" scripts/verify_gemini.py "$@"
        ;;
    help|--help|-h)
        printf '%s\n' \
          './run.sh setup             Install locked Python deps + PostgreSQL, create schema' \
          './run.sh demo              Ingest sample twice and verify stored annotations' \
          './run.sh start             Dashboard at http://127.0.0.1:8000 (API: /docs)' \
          './run.sh ask "QUESTION" --repo sample_repo [--perspective errors]' \
          './run.sh build-css         Compile local Tailwind CSS (no Node)' \
          './run.sh browser-test      Offline Chrome checks (install browser dependency group)' \
          './run.sh gemini-demo       Live Gemini check: re-index sample_repo, ask 3 questions' \
          './run.sh ingest PATH       Index a local repository, any supported language (--name NAME, --force)' \
          './run.sh stats             Show server, provider, repository counts' \
          './run.sh inspect --repo sample_repo --qualname charge_order' \
          './run.sh test -q           Run unit + PostgreSQL integration tests' \
          './run.sh start-db | stop-db | status-db | backup-db'
        ;;
    *) echo "Unknown command: $COMMAND. Use ./run.sh help." >&2; exit 2 ;;
esac
