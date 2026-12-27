#!/usr/bin/env python3
"""ESHU CODEX launcher — starts the web control panel + continuous runner.

Running ``python main.py`` prints a localhost URL, serves the ESHU CODEX
dashboard and lets you start/stop the continuous session, edit proxies live,
import accounts and watch live logs.  Override bind address/port with
``--host`` / ``--port`` or the ``HOST`` / ``PORT`` environment variables.
"""
from pathlib import Path
import os
import sys

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("JNL_EMBEDDED_WORKER", "0")
os.environ.setdefault("JNL_TG_BOT", "0")
os.environ.setdefault("JNL_POOL_MONITOR", "0")
os.environ.setdefault("JNL_TG_BACKUP", "0")
os.environ.setdefault("JNL_ROTATION", "0")

for entry in (str(ROOT), str(ROOT / "webapp")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

try:
    import ui_server
except Exception as exc:  # pragma: no cover - startup diagnostics
    print(f"[ESHU CODEX] Failed to load the control panel server: {exc}")
    print(f"[ESHU CODEX] Python: {sys.executable}  Folder: {ROOT}")
    raise


if __name__ == "__main__":
    raise SystemExit(ui_server.main())
