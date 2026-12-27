#!/bin/sh
# ESHU CODEX container entrypoint (Railway / Docker).
# Seed a fresh persistent data directory from the files in the image, then
# start the web panel on 0.0.0.0:$PORT (Railway injects PORT; default 8765).
set -eu

APP_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
DATA_DIR="${JNL_DATA_DIR:-/data}"
mkdir -p "$DATA_DIR"
DATA_DIR="$(CDPATH= cd -- "$DATA_DIR" && pwd)"

seed_file() {
    dst="$1"
    shift
    if [ -s "$dst" ]; then
        return 0
    fi
    for src in "$@"; do
        if [ -s "$src" ] && [ "$src" != "$dst" ]; then
            mkdir -p "$(dirname -- "$dst")"
            cp "$src" "$dst"
            echo "[ESHU CODEX] Seeded $(basename -- "$dst") -> $dst"
            return 0
        fi
    done
}

# Only fills missing files: existing volume data is never overwritten.
# Root-level seed copies support a flat upload (no webapp/ folder); the
# webapp/instance fallback keeps local layouts working.
seed_file "$DATA_DIR/jnlnalso.db" "$APP_DIR/jnlnalso.db" "$APP_DIR/webapp/instance/jnlnalso.db"
seed_file "$DATA_DIR/proxies.txt" "$APP_DIR/proxies.txt"
seed_file "$DATA_DIR/.proxy_auto_keys.json" "$APP_DIR/.proxy_auto_keys.json"

export JNL_DATA_DIR="$DATA_DIR"
export JNL_LOG_DIR="${JNL_LOG_DIR:-$DATA_DIR/logs}"
mkdir -p "$JNL_LOG_DIR"

# Railway/Docker may pass a custom command/args; run it after seeding.
if [ "$#" -gt 0 ]; then
    exec "$@"
fi

exec python main.py --host 0.0.0.0 --no-browser
