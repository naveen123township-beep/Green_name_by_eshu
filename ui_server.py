#!/usr/bin/env python3
"""ESHU CODEX — web control panel + continuous match runner server.

`python main.py` starts this server, prints the local URL and serves
index.html.  Pure stdlib HTTP (ThreadingHTTPServer) so it runs on Termux,
Linux VPS or Docker without extra web framework dependencies.

Endpoints
---------
GET  /                      control panel (index.html)
GET  /api/status            runner + account + proxy summary
GET  /api/logs?since=ID     live log tail
GET  /api/accounts          paginated account pool
GET  /api/proxies           live proxy pool
GET  /api/runs              recent session history
POST /api/start             start continuous run (all accounts, until Stop)
POST /api/stop              stop active run
POST /api/accounts/import   merge/replace accounts (JSON or TXT body)
POST /api/proxies/add       add proxies live while running
POST /api/proxies/remove    remove a proxy live
POST /api/proxies/auto      toggle the automatic proxy refill engine
POST /api/proxies/auto/run  trigger an auto-proxy fetch/validation now
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Importing cli loads .env, wires webapp/ onto sys.path and gives us the
# shared DB helpers + RunnerManager singleton.
import cli as core  # noqa: E402
import proxy as proxy_mod  # noqa: E402
import proxy_auto  # noqa: E402
from protocol import build_match_start  # noqa: E402

INDEX_FILE = BASE_DIR / "index.html"
# Resolved through proxy.proxies_file(): JNL_PROXIES_FILE, JNL_DATA_DIR/proxies.txt
# (Railway/Docker volume), or proxies.txt next to main.py.
PROXIES_FILE = proxy_mod.proxies_file()
PROXIES_PERSIST_LOCK = threading.Lock()
SERVER_STARTED = time.time()
DEFAULT_MAP_CODE = "#FREEFIRE7D352C8DDCEBBFEAF4CBA3EE7AD98CDCQ152"
_auto_manager = None   # proxy_auto.AutoProxyManager, started in main()


# ═══════════════════════════════════════════════════════════════════════
#  Small DB helpers
# ═══════════════════════════════════════════════════════════════════════
def user_id() -> int:
    return int(core.current_user["id"])


def server_log(level: str, message: str) -> None:
    try:
        with closing(core.dbconn()) as conn:
            conn.execute(
                "INSERT INTO bot_logs (user_id, job_id, level, message, created_at)"
                " VALUES (?, NULL, ?, ?, ?)",
                (user_id(), level, str(message)[:900], core.now()))
            conn.commit()
    except Exception:
        pass


def get_setting(key: str, default: str = "") -> str:
    try:
        with closing(core.dbconn()) as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default
    except Exception:
        return default


def set_setting(key: str, value: str) -> None:
    try:
        with closing(core.dbconn()) as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)))
            conn.commit()
    except Exception:
        pass


def recover_stale_runs() -> None:
    """On boot there is no live runner yet: close stale runs from dead procs."""
    uid = user_id()
    try:
        with closing(core.dbconn()) as conn:
            conn.execute(
                "UPDATE match_runs SET status = 'stopped', stopped_at = COALESCE(stopped_at, ?)"
                " WHERE user_id = ? AND status IN ('running', 'starting', 'queued')",
                (core.now(), uid))
            conn.execute(
                "UPDATE bot_accounts SET status = 'idle'"
                " WHERE user_id = ? AND status IN ('online', 'offline')", (uid,))
            conn.commit()
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════
#  Account import (JSON list / wrapper dict / lines) — merge or replace
# ═══════════════════════════════════════════════════════════════════════
def _pick(lc: dict, *keys: str) -> str:
    for key in keys:
        value = lc.get(key)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return ""


def _account_from_dict(item: dict):
    lc = {re.sub(r"[^a-z0-9]", "", str(k).lower()): v for k, v in item.items()}
    uid = _pick(lc, "uid", "userid", "user", "loginuid", "gameuid",
                "accountid", "username", "login", "id")
    pwd = _pick(lc, "password", "pass", "pwd", "passwd", "pin")
    if uid and pwd:
        return uid, pwd
    return None


def parse_accounts(raw) -> list[tuple[str, str]]:
    """Accept JSON (list, {'accounts': [...]}, pairs) or TXT lines."""
    if isinstance(raw, list):
        data = raw
        text = None
    else:
        text = str(raw or "").strip()
        if not text:
            return []
        data = None
        try:
            data = json.loads(text)
        except Exception:
            data = None

    pairs: list[tuple[str, str]] = []
    if data is not None:
        if isinstance(data, dict):
            for key in ("accounts", "data", "users", "ids", "list"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
            else:
                # flat mapping uid -> password
                if all(isinstance(v, (str, int)) for v in data.values()):
                    data = [{"uid": k, "password": v} for k, v in data.items()]
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    pair = _account_from_dict(item)
                    if pair:
                        pairs.append(pair)
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    uid = str(item[0] or "").strip()
                    pwd = str(item[1] or "").strip()
                    if uid and pwd:
                        pairs.append((uid, pwd))
    elif text:
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = re.match(r"^([^:,\s|;]+)[\s:,\t|;]+(.+)$", line)
            if match:
                uid = match.group(1).strip()
                pwd = match.group(2).strip()
                if uid and pwd:
                    pairs.append((uid, pwd))

    seen, out = set(), []
    for uid, pwd in pairs:
        if uid not in seen:
            seen.add(uid)
            out.append((uid, pwd))
    return out


def import_accounts(entries: list[tuple[str, str]], mode: str = "merge") -> dict:
    uid = user_id()
    stamp = core.now()
    mode = "replace" if str(mode).lower() == "replace" else "merge"
    added = updated = 0
    new_rows: list[dict] = []
    updated_rows: list[dict] = []
    with closing(core.dbconn()) as conn:
        if mode == "replace":
            conn.execute("DELETE FROM bot_accounts WHERE user_id = ?", (uid,))
            existing: dict[str, tuple[int, str]] = {}
        else:
            existing = {
                str(r["uid"]): (int(r["id"]), str(r["password"]))
                for r in conn.execute(
                    "SELECT id, uid, password FROM bot_accounts WHERE user_id = ?",
                    (uid,)).fetchall()
            }
        for raw_uid, raw_pwd in entries:
            u, p = str(raw_uid).strip(), str(raw_pwd).strip()
            if not u or not p:
                continue
            if u in existing:
                acc_id, old_pwd = existing[u]
                if old_pwd != p:
                    conn.execute(
                        "UPDATE bot_accounts SET password = ?, updated_at = ?"
                        " WHERE id = ? AND user_id = ?", (p, stamp, acc_id, uid))
                    existing[u] = (acc_id, p)
                    updated += 1
                    updated_rows.append({"uid": u, "password": p})
            else:
                cur = conn.execute(
                    "INSERT INTO bot_accounts(user_id, uid, password, status,"
                    " created_at, updated_at) VALUES(?, ?, ?, 'idle', ?, ?)",
                    (uid, u, p, stamp, stamp))
                acc_id = int(cur.lastrowid)
                existing[u] = (acc_id, p)
                new_rows.append({
                    "id": acc_id, "uid": u, "password": p,
                    "matches_joined": 0, "fail_streak": 0, "status": "idle",
                })
                added += 1
        conn.commit()
        total = int(conn.execute(
            "SELECT COUNT(*) FROM bot_accounts WHERE user_id = ?",
            (uid,)).fetchone()[0])

    live_added = 0
    for handle in core.manager.handles_for(uid):
        try:
            if handle.thread.is_alive():
                if new_rows:
                    live_added += handle.runner.add_accounts_live(new_rows)
                if updated_rows:
                    handle.runner.update_accounts_live(updated_rows)
        except Exception:
            pass
    return {"added": added, "updated": updated, "total": total,
            "live_added": live_added, "mode": mode}


# ═══════════════════════════════════════════════════════════════════════
#  Live proxy pool (mutates the shared ProxyPool + persists proxies.txt)
# ═══════════════════════════════════════════════════════════════════════
def persist_proxies(pool) -> None:
    lines = [
        "# ESHU CODEX proxy pool — host:port:username:password (one per line)",
        "# Edits from the web panel apply live to every running bot.",
    ]
    lines.extend(proxy_mod.format_line(px) for px in pool.snapshot())
    with PROXIES_PERSIST_LOCK:
        PROXIES_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PROXIES_FILE.with_name(
            f".proxies.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, PROXIES_FILE)


def proxy_add(raw) -> dict:
    pool = proxy_mod.get_pool()
    added, skipped = pool.add_lines(raw)
    if added:
        persist_proxies(pool)
    return {"added": added, "skipped": skipped, "total": len(pool)}


def proxy_remove(raw) -> dict:
    pool = proxy_mod.get_pool()
    removed = 0
    for line in str(raw or "").replace(",", "\n").splitlines():
        line = line.strip()
        if line:
            removed += pool.remove(line)
    if removed:
        persist_proxies(pool)
    return {"removed": removed, "total": len(pool)}


# ═══════════════════════════════════════════════════════════════════════
#  Status / logs / accounts / runs payloads
# ═══════════════════════════════════════════════════════════════════════
def load_config(run=None) -> dict:
    map_default = DEFAULT_MAP_CODE
    match_default = 320.0
    delay_default = 5.0
    if run is not None:
        code = str(run["map_code"] or "")
        if code and not code.upper().startswith("FREEFIRE"):
            code = f"#FREEFIRE{code}" if len(code) == 36 else code
        map_default = code
        match_default = float(run["match_time"] or 320)
        delay_default = float(run["delay"] if run["delay"] is not None else 5)
    return {
        "map_code": get_setting("cfg_map_code", map_default) or map_default,
        "match_time": float(get_setting("cfg_match_time", match_default) or match_default),
        "delay": float(get_setting("cfg_delay", delay_default) or delay_default),
        "concurrency": int(float(get_setting("cfg_concurrency", "0") or 0)),
    }


def status_payload() -> dict:
    uid = user_id()
    running = core.manager.is_running(uid)
    with closing(core.dbconn()) as conn:
        counts = conn.execute(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(status='online'), 0) AS online,"
            " COALESCE(SUM(status='idle'), 0) AS idle,"
            " COALESCE(SUM(status='offline'), 0) AS offline"
            " FROM bot_accounts WHERE user_id = ?", (uid,)).fetchone()
        lifetime = int(conn.execute(
            "SELECT COALESCE(SUM(matches_joined), 0) FROM bot_accounts"
            " WHERE user_id = ?", (uid,)).fetchone()[0])
        run_stats = conn.execute(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(status = 'completed'), 0) AS completed,"
            " COALESCE(SUM(likes_sent), 0) AS likes,"
            " COALESCE(SUM(points), 0) AS points"
            " FROM match_runs WHERE user_id = ?", (uid,)).fetchone()
        run_row = conn.execute(
            "SELECT * FROM match_runs WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (uid,)).fetchone()
        prev_row = conn.execute(
            "SELECT * FROM match_runs WHERE user_id = ? AND id != COALESCE(?, -1)"
            " ORDER BY id DESC LIMIT 1",
            (uid, run_row["id"] if run_row is not None else None)).fetchone()
    run = dict(run_row) if run_row is not None else None
    elapsed = 0.0
    if run is not None and running:
        try:
            started = float(run.get("started_epoch") or 0)
            if started <= 0 and run.get("started_at"):
                started = time.mktime(time.strptime(
                    str(run["started_at"]), "%Y-%m-%d %H:%M:%S"))
            if started > 0:
                elapsed = max(0.0, time.time() - started)
        except Exception:
            elapsed = 0.0
    proxies = proxy_mod.get_pool().status()
    return {
        "ok": True,
        "running": running,
        "server_uptime": round(time.time() - SERVER_STARTED, 1),
        "accounts_total": int(counts["total"]),
        "online": int(counts["online"]),
        "idle": int(counts["idle"]),
        "offline": int(counts["offline"]),
        "lifetime_matches": lifetime,
        "runs_total": int(run_stats["total"]),
        "runs_completed": int(run_stats["completed"]),
        "likes_total": int(run_stats["likes"]),
        "points_total": int(run_stats["points"]),
        "run": run,
        "elapsed": round(elapsed, 1),
        "proxies": {
            "total": len(proxies),
            "cooling": sum(1 for p in proxies if p["cooling_s"] > 0),
            "ok": sum(1 for p in proxies if p["cooling_s"] <= 0),
        },
        "auto_proxy": (_auto_manager.status()
                       if _auto_manager is not None else None),
        "config": load_config(run or prev_row),
    }


def logs_payload(since: int, limit: int = 250) -> dict:
    uid = user_id()
    limit = max(1, min(500, int(limit or 250)))
    with closing(core.dbconn()) as conn:
        if since > 0:
            rows = conn.execute(
                "SELECT id, created_at, level, message FROM bot_logs"
                " WHERE user_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (uid, since, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, created_at, level, message FROM bot_logs"
                " WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (uid, limit)).fetchall()
            rows = list(reversed(rows))
    entries = [dict(r) for r in rows]
    next_id = int(entries[-1]["id"]) if entries else int(since)
    return {"ok": True, "logs": entries, "next": next_id}


def accounts_payload(query: str = "", status: str = "",
                     offset: int = 0, limit: int = 100) -> dict:
    uid = user_id()
    limit = max(1, min(500, int(limit or 100)))
    offset = max(0, int(offset or 0))
    where = ["user_id = ?"]
    params: list = [uid]
    query = str(query or "").strip()
    if query:
        where.append("uid LIKE ?")
        params.append(f"%{query}%")
    if status in ("idle", "online", "offline", "banned"):
        where.append("status = ?")
        params.append(status)
    clause = " AND ".join(where)
    with closing(core.dbconn()) as conn:
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM bot_accounts WHERE {clause}",
            params).fetchone()[0])
        rows = conn.execute(
            f"SELECT id, uid, status, matches_joined, fail_streak, last_error,"
            f" updated_at FROM bot_accounts WHERE {clause}"
            f" ORDER BY id LIMIT ? OFFSET ?", params + [limit, offset]).fetchall()
    return {"ok": True, "total": total, "offset": offset, "limit": limit,
            "accounts": [dict(r) for r in rows]}


def runs_payload(limit: int = 15) -> dict:
    uid = user_id()
    with closing(core.dbconn()) as conn:
        rows = conn.execute(
            "SELECT id, map_code, code_type, match_time, delay, concurrency,"
            " status, total_bots, joined, points, likes_sent, started_at,"
            " stopped_at, error FROM match_runs WHERE user_id = ?"
            " ORDER BY id DESC LIMIT ?", (uid, max(1, min(50, int(limit or 15))))).fetchall()
    return {"ok": True, "runs": [dict(r) for r in rows]}


def proxies_payload() -> dict:
    pool = proxy_mod.get_pool()
    rows = sorted(pool.status(), key=lambda r: (r["cooling_s"] > 0, r["display"]))
    return {"ok": True, "total": len(rows),
            "cooling": sum(1 for r in rows if r["cooling_s"] > 0),
            "proxies": rows}


# ═══════════════════════════════════════════════════════════════════════
#  Start / stop continuous session
# ═══════════════════════════════════════════════════════════════════════
def start_session(body: dict) -> tuple[int, dict]:
    uid = user_id()
    if core.manager.is_running(uid):
        return 409, {"ok": False, "error": "A continuous session is already running."}
    raw_map = str(body.get("map_code") or "").strip()
    try:
        map_id, kind = core.map_code(raw_map)
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    try:
        build_match_start(map_id)
    except Exception as exc:
        return 400, {"ok": False, "error": f"Invalid map code: {exc}"}

    def _num(name: str, default: float, lo: float, hi: float) -> float:
        try:
            value = float(body.get(name, default))
        except (TypeError, ValueError):
            value = float(default)
        return max(lo, min(hi, value))

    match_time = _num("match_time", 320.0, 10.0, 86400.0)
    delay = _num("delay", 5.0, 0.0, 3600.0)

    with closing(core.dbconn()) as conn:
        rows = conn.execute(
            "SELECT * FROM bot_accounts WHERE user_id = ? ORDER BY id",
            (uid,)).fetchall()
    accounts = [dict(r) for r in rows]
    if not accounts:
        return 400, {"ok": False, "error": "No accounts loaded. Import accounts first."}
    total = len(accounts)
    try:
        raw_conc = int(float(body.get("concurrency", 0) or 0))
    except (TypeError, ValueError):
        raw_conc = 0
    concurrency = total if raw_conc <= 0 or raw_conc > total else raw_conc

    stamp = core.now()
    epoch = time.time()
    with closing(core.dbconn()) as conn:
        conn.execute(
            "UPDATE bot_accounts SET status = 'idle', fail_streak = 0,"
            " last_error = NULL WHERE user_id = ?", (uid,))
        cur = conn.execute(
            "INSERT INTO match_runs(user_id, map_code, code_type, match_time,"
            " delay, rounds, concurrency, status, total_bots, started_at,"
            " started_epoch, enqueued_at, available_at, points, likes_sent)"
            " VALUES(?, ?, ?, ?, ?, 0, ?, 'starting', ?, ?, ?, ?, ?, 0, 0)",
            (uid, map_id, kind, match_time, delay, concurrency, total,
             stamp, epoch, epoch, epoch))
        run_id = int(cur.lastrowid)
        conn.commit()

    set_setting("cfg_map_code", raw_map)
    set_setting("cfg_match_time", f"{match_time:g}")
    set_setting("cfg_delay", f"{delay:g}")
    set_setting("cfg_concurrency", str(raw_conc if raw_conc > 0 else 0))

    like_url = (os.environ.get("LIKE_API_URL")
                or "https://clientbp.freefireind.in/SendWorkshopLike").strip()
    try:
        core.manager.start(
            run_id=run_id, user_id=uid, accounts=accounts,
            map_code=map_id, match_time=match_time, delay=delay,
            rounds=0, concurrency=concurrency, like_api_url=like_url,
            points_target=0, allow_multiple=False)
    except Exception as exc:
        with closing(core.dbconn()) as conn:
            conn.execute(
                "UPDATE match_runs SET status = 'failed', stopped_at = ?,"
                " error = ? WHERE id = ?", (core.now(), str(exc)[:500], run_id))
            conn.commit()
        return 500, {"ok": False, "error": str(exc)}

    server_log("ok", f"Continuous session #{run_id} started · {total} accounts ·"
                     f" parallel {concurrency} · match {match_time:g}s ·"
                     f" delay {delay:g}s · map {map_id} ({kind})")
    return 200, {"ok": True, "run_id": run_id, "accounts": total,
                 "concurrency": concurrency, "map_code": map_id, "kind": kind,
                 "match_time": match_time, "delay": delay}


def stop_session() -> tuple[int, dict]:
    uid = user_id()
    if not core.manager.is_running(uid):
        with closing(core.dbconn()) as conn:
            conn.execute(
                "UPDATE match_runs SET status = 'stopped', stopped_at = ?"
                " WHERE user_id = ? AND status IN ('running', 'starting', 'queued')",
                (core.now(), uid))
            conn.execute(
                "UPDATE bot_accounts SET status = 'idle'"
                " WHERE user_id = ? AND status = 'online'", (uid,))
            conn.commit()
        return 200, {"ok": True, "stopped": False,
                     "message": "No active session was running."}
    core.manager.stop(uid, wait=6.0)
    # Normalize rows even if a runner thread took slightly longer than the
    # wait window to flush its own terminal transition.
    try:
        with closing(core.dbconn()) as conn:
            conn.execute(
                "UPDATE match_runs SET status = 'stopped', stopped_at = COALESCE(stopped_at, ?)"
                " WHERE user_id = ? AND status IN ('running', 'starting', 'queued')",
                (core.now(), uid))
            conn.execute(
                "UPDATE bot_accounts SET status = 'idle'"
                " WHERE user_id = ? AND status IN ('online', 'offline')", (uid,))
            conn.commit()
    except Exception:
        pass
    server_log("warn", "Stop requested from web panel")
    return 200, {"ok": True, "stopped": True, "message": "Session stopped."}


# ═══════════════════════════════════════════════════════════════════════
#  HTTP layer
# ═══════════════════════════════════════════════════════════════════════
def panel_auth_enabled() -> bool:
    """HTTP Basic Auth is active whenever JNL_PANEL_PASSWORD is non-empty."""
    return bool(os.environ.get("JNL_PANEL_PASSWORD", ""))


def _panel_credentials() -> tuple[str, str]:
    user = (os.environ.get("JNL_PANEL_USER") or "admin").strip() or "admin"
    password = os.environ.get("JNL_PANEL_PASSWORD") or ""
    return user, password


class PanelServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    server_version = "EshuCodexPanel/1.0"

    def log_message(self, fmt, *args):  # keep terminal quiet
        return

    def _authorized(self) -> bool:
        """Validate Basic Auth when JNL_PANEL_PASSWORD is configured."""
        expected_user, expected_password = _panel_credentials()
        if not expected_password:
            return True
        header = self.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        user = sep = supplied = ""
        if scheme.lower() == "basic" and token.strip():
            try:
                decoded = base64.b64decode(
                    token.strip(), validate=True).decode("utf-8")
                user, sep, supplied = decoded.partition(":")
            except Exception:
                user, sep, supplied = "", "", ""
            if sep and hmac.compare_digest(
                    user.encode("utf-8"), expected_user.encode("utf-8")) and \
                    hmac.compare_digest(
                        supplied.encode("utf-8"),
                        expected_password.encode("utf-8")):
                return True
        body = b'{"ok": false, "error": "Authentication required."}'
        self.send_response(401)
        self.send_header("WWW-Authenticate",
                         'Basic realm="ESHU CODEX Panel", charset="UTF-8"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        return False

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code: int, data: dict) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 32 * 1024 * 1024))
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return {"raw": raw.decode("utf-8", errors="replace")}
        return data if isinstance(data, dict) else {"raw": data}

    # ── GET ────────────────────────────────────────────────────
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path not in ("/healthz", "/api/health", "/favicon.ico"):
            if not self._authorized():
                return
        if path in ("/", "/index.html"):
            try:
                body = INDEX_FILE.read_bytes()
            except OSError:
                self._json(500, {"ok": False, "error": "index.html missing"})
                return
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path in ("/healthz", "/api/health"):
            self._json(200, {"ok": True})
            return
        try:
            if path == "/api/status":
                self._json(200, status_payload())
            elif path == "/api/logs":
                since = int((query.get("since") or ["0"])[0] or 0)
                limit = int((query.get("limit") or ["250"])[0] or 250)
                self._json(200, logs_payload(since, limit))
            elif path == "/api/accounts":
                self._json(200, accounts_payload(
                    query=(query.get("q") or [""])[0],
                    status=(query.get("status") or [""])[0],
                    offset=int((query.get("offset") or ["0"])[0] or 0),
                    limit=int((query.get("limit") or ["100"])[0] or 100)))
            elif path == "/api/proxies":
                self._json(200, proxies_payload())
            elif path == "/api/runs":
                self._json(200, runs_payload(
                    int((query.get("limit") or ["15"])[0] or 15)))
            else:
                self._json(404, {"ok": False, "error": "Not found"})
        except Exception as exc:
            self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    # ── POST ───────────────────────────────────────────────────
    def do_POST(self):
        if not self._authorized():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json()
        try:
            if path == "/api/start":
                code, data = start_session(body)
                self._json(code, data)
            elif path == "/api/stop":
                code, data = stop_session()
                self._json(code, data)
            elif path in ("/api/accounts/import", "/api/upload-accounts"):
                raw = body.get("raw")
                if raw is None:
                    raw = body.get("accounts")
                if raw is None:
                    raw = body.get("text")
                entries = parse_accounts(raw)
                if not entries:
                    self._json(400, {"ok": False,
                                     "error": "No valid uid/password pairs found."})
                    return
                mode = str(body.get("mode") or "merge").lower()
                if mode == "replace" and core.manager.is_running(user_id()):
                    self._json(409, {
                        "ok": False,
                        "error": "A session is running. Stop it before replacing "
                                 "accounts, or use Merge to add accounts live.",
                    })
                    return
                result = import_accounts(entries, mode)
                server_log(
                    "ok",
                    f"Accounts {result['mode']}: +{result['added']} new ·"
                    f" {result['updated']} updated · {result['total']} total"
                    + (f" · {result['live_added']} attached live"
                       if result["live_added"] else ""))
                self._json(200, {"ok": True, **result})
            elif path == "/api/proxies/add":
                raw = body.get("raw")
                if raw is None:
                    raw = body.get("proxies")
                if raw is None:
                    raw = body.get("text")
                if isinstance(raw, list):
                    raw = "\n".join(str(x) for x in raw)
                if not raw or not str(raw).strip():
                    self._json(400, {"ok": False,
                                     "error": "Paste at least one proxy line."})
                    return
                result = proxy_add(raw)
                server_log("ok", f"Proxies added live: +{result['added']}"
                                 f" · {result['total']} total")
                self._json(200, {"ok": True, **result})
            elif path == "/api/proxies/remove":
                raw = body.get("raw")
                if raw is None:
                    raw = body.get("proxy")
                if raw is None:
                    raw = body.get("proxies")
                if isinstance(raw, list):
                    raw = "\n".join(str(x) for x in raw)
                if not raw or not str(raw).strip():
                    self._json(400, {"ok": False, "error": "Missing proxy."})
                    return
                result = proxy_remove(raw)
                if result["removed"]:
                    server_log("warn",
                               f"Proxies removed live: -{result['removed']}"
                               f" · {result['total']} total")
                self._json(200, {"ok": True, **result})
            elif path == "/api/proxies/auto":
                if _auto_manager is None:
                    self._json(503, {"ok": False,
                                     "error": "Auto proxy engine is not initialized."})
                    return
                raw_enabled = body.get("enabled")
                if isinstance(raw_enabled, str):
                    enabled = raw_enabled.strip().lower() in (
                        "1", "true", "yes", "on", "enabled")
                elif raw_enabled is None:
                    self._json(400, {"ok": False,
                                     "error": "Missing 'enabled' boolean."})
                    return
                else:
                    enabled = bool(raw_enabled)
                _auto_manager.set_enabled(enabled)
                set_setting("auto_proxy_enabled", "1" if enabled else "0")
                server_log("info",
                           f"Auto proxy engine {'ENABLED' if enabled else 'DISABLED'}"
                           " from the control panel")
                self._json(200, {"ok": True, "enabled": enabled,
                                 "auto_proxy": _auto_manager.status()})
            elif path == "/api/proxies/auto/run":
                if _auto_manager is None:
                    self._json(503, {"ok": False,
                                     "error": "Auto proxy engine is not initialized."})
                    return
                if not _auto_manager.enabled:
                    self._json(409, {"ok": False,
                                     "error": "Auto proxy engine is OFF. Turn it on first."})
                    return
                if not _auto_manager.trigger():
                    self._json(409, {"ok": False,
                                     "error": "Auto proxy engine is OFF. Turn it on first."})
                    return
                server_log("info", "Auto proxy manual fetch requested from panel")
                self._json(200, {"ok": True, "triggered": True,
                                 "auto_proxy": _auto_manager.status()})
            else:
                self._json(404, {"ok": False, "error": "Not found"})
        except Exception as exc:
            self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})


# ═══════════════════════════════════════════════════════════════════════
#  Main
# ═══════════════════════════════════════════════════════════════════════
def _local_ip() -> str:
    try:
        sock = __import__("socket").socket(__import__("socket").AF_INET,
                                           __import__("socket").SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _open_browser(url: str) -> None:
    if shutil.which("termux-open-url"):
        try:
            subprocess.Popen(["termux-open-url", url],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return
        except Exception:
            pass
    if os.environ.get("DISPLAY") or sys.platform in ("win32", "darwin"):
        try:
            webbrowser.open(url)
        except Exception:
            pass


def _write_pid_file(port: int) -> None:
    try:
        (BASE_DIR / ".web_panel.pid").write_text(
            f"{os.getpid()}:{port}\n", encoding="utf-8")
    except Exception:
        pass


def _active_panel_url():
    """Return the URL of an already-running panel recorded in .web_panel.pid."""
    try:
        raw = (BASE_DIR / ".web_panel.pid").read_text(encoding="utf-8").strip()
        pid_s, port_s = raw.split(":", 1)
        pid, port = int(pid_s), int(port_s)
    except Exception:
        return None
    if pid == os.getpid():
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return f"http://127.0.0.1:{port}/"
    except OSError:
        return None


def main(argv=None) -> int:
    global _auto_manager
    env = "Termux" if (os.environ.get("TERMUX_VERSION")
                       or os.path.isdir("/data/data/com.termux")) else "VPS/Linux"
    parser = argparse.ArgumentParser(description="ESHU CODEX web control panel")
    parser.add_argument("--host", default=os.environ.get("HOST") or "0.0.0.0")
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT") or 8765))
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="start even if another panel instance is running")
    args = parser.parse_args(argv)

    if not args.force:
        existing = _active_panel_url()
        if existing:
            print(f"[i] ESHU CODEX panel is already running at {existing}")
            print("    Use that panel, stop it first, or pass --force to start another instance.")
            return 0

    core.init_db()
    core.prepare_local_user()
    recover_stale_runs()

    panel_auth = panel_auth_enabled()
    on_railway = any(os.environ.get(key) for key in (
        "RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME",
        "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID"))
    if not panel_auth and on_railway:
        server_log("warn", "JNL_PANEL_PASSWORD is not set — this Railway "
                           "panel is accessible without a login")

    pool = proxy_mod.get_pool()
    server_log("info", f"ESHU CODEX control panel online · {len(pool)} proxies loaded")

    # Automatic proxy engine: panel toggle (settings.auto_proxy_enabled) wins,
    # else JNL_AUTO_PROXY env (default ON).  It never touches manual proxies
    # unless they are added by the engine itself (and then only when cooling).
    pref = get_setting("auto_proxy_enabled",
                       os.environ.get("JNL_AUTO_PROXY", "1"))
    auto_enabled = str(pref).strip().lower() not in (
        "0", "false", "no", "off", "disabled")
    _auto_manager = proxy_auto.get_manager(
        pool_getter=proxy_mod.get_pool,
        persist_cb=persist_proxies,
        log_cb=server_log,
        enabled=auto_enabled,
        start=True,
    )
    pool.set_failure_hook(_auto_manager.on_pool_failure)
    auto_cfg = _auto_manager.status()["config"]
    if auto_enabled:
        server_log(
            "info",
            "Auto proxy engine ON · refill when ready < "
            f"{auto_cfg['min_ready']} → target {auto_cfg['target']} · "
            f"test every {auto_cfg['interval']:.0f}s · "
            f"provider: {auto_cfg['provider']}")

    server = None
    port = args.port
    last_err = None
    for candidate in range(args.port, args.port + 10):
        try:
            server = PanelServer((args.host, candidate), Handler)
            port = candidate
            break
        except OSError as exc:
            last_err = exc
    if server is None:
        print(f"[!] Could not bind {args.host}:{args.port}-{args.port + 9}: {last_err}")
        return 1

    local_url = f"http://127.0.0.1:{port}/"
    lan_ip = _local_ip()
    with closing(core.dbconn()) as conn:
        account_count = int(conn.execute(
            "SELECT COUNT(*) FROM bot_accounts WHERE user_id = ?",
            (user_id(),)).fetchone()[0])
    _write_pid_file(port)

    print()
    print("  ╔══════════════════════════════════════════════════════════╗")
    print("  ║              E S H U   C O D E X   PANEL                ║")
    print("  ╚══════════════════════════════════════════════════════════╝")
    print(f"  Local URL : {local_url}")
    if args.host in ("0.0.0.0", "::", ""):
        print(f"  Network   : http://{lan_ip}:{port}/   (VPS: http://<server-ip>:{port}/)")
    else:
        print(f"  Bind      : http://{args.host}:{port}/")
    print(f"  Accounts  : {account_count}   Proxies: {len(pool)}   Env: {env}")
    print(f"  Panel auth: {'ON (Basic Auth)' if panel_auth else 'OFF'}   "
          f"Data dir: {core.DATA_DIR}")
    print(f"  Auto proxy: {'ON' if auto_enabled else 'OFF'}   "
          f"(min ready {auto_cfg['min_ready']} → target {auto_cfg['target']}, "
          f"provider: {auto_cfg['provider']})")
    if not panel_auth and on_railway:
        print("  [!] WARNING: JNL_PANEL_PASSWORD is not set — this Railway panel "
              "is publicly accessible without login!", flush=True)
    print("  Continuous runner starts only when you press START in the panel.")
    print("  Press Ctrl+C to stop the server.\n", flush=True)

    def _sigterm(_signum, _frame):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _sigterm)
    except Exception:
        pass

    if not args.no_browser:
        threading.Timer(0.8, _open_browser, args=(local_url,)).start()

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n[!] Shutting down ESHU CODEX panel...")
    finally:
        try:
            if core.manager.is_running(user_id()):
                core.manager.stop(user_id(), wait=6.0)
        except Exception:
            pass
        try:
            pool.set_failure_hook(None)
        except Exception:
            pass
        try:
            if _auto_manager is not None:
                _auto_manager.stop()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        try:
            (BASE_DIR / ".web_panel.pid").unlink(missing_ok=True)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
