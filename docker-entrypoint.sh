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
    src="$1"
    dst="$2"
    if [ ! -s "$dst" ] && [ -s "$src" ] && [ "$src" != "$dst" ]; then
        mkdir -p "$(dirname -- "$dst")"
        cp "$src" "$dst"
        echo "[ESHU CODEX] Seeded $(basename -- "$dst") -> $dst"
    fi
}

# Only fills missing files: existing volume data is never overwritten.
seed_file "$APP_DIR/webapp/instance/jnlnalso.db" "$DATA_DIR/jnlnalso.db"
seed_file "$APP_DIR/proxies.txt" "$DATA_DIR/proxies.txt"
seed_file "$APP_DIR/.proxy_auto_keys.json" "$DATA_DIR/.proxy_auto_keys.json"

export JNL_DATA_DIR="$DATA_DIR"
export JNL_LOG_DIR="${JNL_LOG_DIR:-$DATA_DIR/logs}"
mkdir -p "$JNL_LOG_DIR"

# Railway/Docker may pass a custom command/args; run it after seeding.
if [ "$#" -gt 0 ]; then
    exec "$@"
fi

exec python main.py --host 0.0.0.0 --no-browser
