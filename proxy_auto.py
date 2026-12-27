"""ESHU CODEX — automatic proxy discovery, validation and live pool refill.

The engine keeps the shared :class:`proxy.ProxyPool` stocked without manual
copy-paste:

* Pulls free public HTTP proxy lists from several no-signup public feeds.
* Optionally pulls the proxies from **your own** WebShare account through the
  official API.  Create the free account yourself at https://webshare.io/ ,
  then paste the API key into ``WEBSHARE_API_KEY`` in ``.env``.
* Checks every candidate with a real HTTP CONNECT tunnel to the Garena login
  host (``100067.connect.garena.com:443``).  Only proxies that answer
  ``200`` are added to the live pool and persisted to ``proxies.txt``.
* Runs in a background thread and only refills when the number of ready
  proxies in the pool drops below ``JNL_AUTO_PROXY_MIN_READY``.

Auto-fetched public proxies are untrusted, shared and often slow: treat them
as disposable capacity, never as a secure route for sensitive credentials.
Your own provider proxies (WebShare API key) are preferred over public lists.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import proxy as proxy_mod

CONNECT_HOST = "100067.connect.garena.com"
CONNECT_PORT = 443
USER_AGENT = "ESHU-CODEX-AutoProxy/1.0"
MAX_FETCH_BYTES = 2 * 1024 * 1024
_DEFAULT_STATE_FILE = object()


def auto_keys_file() -> Path:
    """Path of the auto-added proxy index.

    ``JNL_AUTO_KEYS_FILE`` wins; otherwise stored inside ``JNL_DATA_DIR`` when
    set (Railway/Docker volume), else next to this file.
    """
    raw = (os.environ.get("JNL_AUTO_KEYS_FILE") or "").strip()
    if raw:
        return Path(raw).expanduser()
    data_dir = (os.environ.get("JNL_DATA_DIR") or "").strip()
    if data_dir:
        return Path(data_dir).expanduser() / ".proxy_auto_keys.json"
    return Path(__file__).resolve().parent / ".proxy_auto_keys.json"


# List/API fetches must NEVER go through HTTP_PROXY / HTTPS_PROXY from .env:
# those point at the bot proxy pool (which may be dead or out of bandwidth).
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# No-signup public lists (HTTP proxies only).  `limit` caps how many fresh
# candidates each source contributes to one validation batch.
PUBLIC_SOURCES = [
    {
        "name": "geonode",
        "url": (
            "https://proxylist.geonode.com/api/proxy-list?limit=100&page=1"
            "&sort_by=lastChecked&sort_type=desc&protocols=http"
        ),
        "kind": "geonode",
        "limit": 100,
    },
    {
        "name": "proxyscrape",
        "url": (
            "https://api.proxyscrape.com/v4/free-proxy-list/get"
            "?request=display_proxies&protocol=http&proxy_format=ipport"
            "&format=text&timeout=5000"
        ),
        "kind": "text",
        "limit": 150,
    },
    {
        "name": "monosans",
        "url": "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
        "kind": "text",
        "limit": 120,
    },
    {
        "name": "thespeedx",
        "url": "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
        "kind": "text",
        "limit": 120,
    },
    {
        "name": "proxifly",
        "url": "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
        "kind": "text",
        "limit": 120,
    },
]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _env_num(name: str, default, cast, lo, hi):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = cast(float(str(raw).strip()))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


# ═══════════════════════════════════════════════════════════════════════
#  Source fetching
# ═══════════════════════════════════════════════════════════════════════
def _fetch_url(url: str, headers: dict | None = None, timeout: float = 12.0) -> str:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    req_headers.update(headers or {})
    req = urllib.request.Request(url, headers=req_headers)
    # Bypass environment proxies so auto-discovery keeps working even when
    # every bot proxy is down / returning 402.
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read(MAX_FETCH_BYTES + 1)
    if len(raw) > MAX_FETCH_BYTES:
        raw = raw[:MAX_FETCH_BYTES]
    return raw.decode("utf-8", errors="replace")


def _parse_text(text: str) -> list:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("{"):
            continue
        if "," in line:
            continue
        px = proxy_mod.Proxy.parse(line)
        if px is not None and px.host:
            out.append(px)
    return out


def _parse_geonode(payload) -> list:
    out = []
    data = payload.get("data") if isinstance(payload, dict) else payload
    for item in data or []:
        if not isinstance(item, dict):
            continue
        host = str(item.get("ip") or "").strip()
        try:
            port = int(item.get("port") or 0)
        except (TypeError, ValueError):
            continue
        if host and 0 < port < 65536:
            out.append(proxy_mod.Proxy(host, port))
    return out


def _fetch_webshare(api_key: str, timeout: float = 15.0) -> list:
    """List proxies from the user's own WebShare account (official API v2)."""
    key = (api_key or "").strip()
    if not key:
        return []
    out = []
    url = (
        "https://proxy.webshare.io/api/v2/proxy/list/"
        "?mode=direct&page=1&page_size=100"
    )
    for _ in range(5):
        if not url:
            break
        body = _fetch_url(
            url,
            headers={"Authorization": f"Token {key}", "Accept": "application/json"},
            timeout=timeout,
        )
        data = json.loads(body)
        results = data.get("results") or []
        for item in results:
            if not isinstance(item, dict) or item.get("valid") is False:
                continue
            host = str(item.get("proxy_address") or "").strip()
            try:
                port = int(item.get("port") or 0)
            except (TypeError, ValueError):
                continue
            if not host or not (0 < port < 65536):
                continue
            out.append(proxy_mod.Proxy(
                host, port,
                str(item.get("username") or ""),
                str(item.get("password") or ""),
            ))
        nxt = data.get("next")
        if not nxt or not results or not isinstance(nxt, str):
            break
        if nxt.startswith("/"):
            nxt = "https://proxy.webshare.io" + nxt
        url = nxt
    return out


def _fetch_source(source: dict):
    """Return ``(name, proxies, error_or_None)`` for one source spec."""
    name = str(source.get("name") or "source")
    kind = str(source.get("kind") or "text")
    try:
        if kind == "webshare":
            proxies = _fetch_webshare(
                str(source.get("api_key") or ""),
                timeout=float(source.get("timeout") or 15.0),
            )
        else:
            timeout = float(source.get("timeout") or 12.0)
            text = _fetch_url(str(source["url"]), timeout=timeout)
            if kind == "geonode":
                proxies = _parse_geonode(json.loads(text))
            else:
                proxies = _parse_text(text)
        return name, proxies, None
    except Exception as exc:
        return name, [], f"{type(exc).__name__}: {exc}"


# ═══════════════════════════════════════════════════════════════════════
#  CONNECT validation
# ═══════════════════════════════════════════════════════════════════════
async def _probe_one(px, timeout: float, connect_host: str, connect_port: int):
    """Return ``(proxy, latency_ms)`` when CONNECT returns 200, else None."""
    started = time.perf_counter()
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(px.host, px.port), timeout=timeout)
        auth = ""
        if px.username:
            token = base64.b64encode(
                f"{px.username}:{px.password}".encode()).decode()
            auth = f"Proxy-Authorization: Basic {token}\r\n"
        request = (
            f"CONNECT {connect_host}:{connect_port} HTTP/1.1\r\n"
            f"Host: {connect_host}:{connect_port}\r\n"
            f"{auth}"
            "Proxy-Connection: close\r\n"
            f"User-Agent: {USER_AGENT}\r\n\r\n"
        )
        writer.write(request.encode("ascii", errors="ignore"))
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        parts = line.decode("latin-1", errors="replace").strip().split()
        if (len(parts) >= 2 and parts[0].upper().startswith("HTTP/")
                and parts[1] == "200"):
            latency = round((time.perf_counter() - started) * 1000.0, 1)
            return px, latency
        return None
    except Exception:
        return None
    finally:
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.4)
            except Exception:
                pass


async def _probe_batch(candidates: list, want: int, timeout: float,
                       concurrency: int, connect_host: str,
                       connect_port: int) -> list:
    queue = list(candidates)
    valid = []
    pos = 0

    async def worker():
        nonlocal pos
        while len(valid) < want and pos < len(queue):
            px = queue[pos]
            pos += 1
            result = await _probe_one(px, timeout, connect_host, connect_port)
            if result is not None and len(valid) < want:
                valid.append(result)

    workers = [
        asyncio.create_task(worker())
        for _ in range(max(1, min(int(concurrency), len(queue))))
    ]
    if workers:
        await asyncio.gather(*workers)
    valid.sort(key=lambda item: item[1])
    return valid


def validate_candidates(candidates: list, want: int, timeout: float = 6.0,
                        concurrency: int = 120,
                        connect_host: str = CONNECT_HOST,
                        connect_port: int = CONNECT_PORT) -> list:
    """Validate candidates concurrently; stop early once ``want`` pass."""
    if not candidates or want <= 0:
        return []
    return asyncio.run(_probe_batch(
        candidates, int(want), float(timeout), int(concurrency),
        connect_host or CONNECT_HOST, int(connect_port or CONNECT_PORT)))


# ═══════════════════════════════════════════════════════════════════════
#  Background auto-refill manager
# ═══════════════════════════════════════════════════════════════════════
class AutoProxyManager(threading.Thread):
    """Daemon thread that refills the live ProxyPool when ready count is low."""

    def __init__(self, pool_getter, persist_cb=None, log_cb=None,
                 enabled: bool = True, sources: list | None = None,
                 min_ready: int | None = None, target: int | None = None,
                 max_add: int | None = None, interval: float | None = None,
                 retry_interval: float | None = None,
                 timeout: float | None = None, concurrency: int | None = None,
                 max_test: int | None = None, webshare_api_key: str | None = None,
                 connect_host: str | None = None, connect_port: int | None = None,
                 state_file=_DEFAULT_STATE_FILE):
        super().__init__(name="eshu-auto-proxy", daemon=True)
        self.pool_getter = pool_getter
        self.persist_cb = persist_cb
        self.log_cb = log_cb
        self.sources = list(sources) if sources is not None else list(PUBLIC_SOURCES)
        self.min_ready = int(
            min_ready if min_ready is not None
            else _env_num("JNL_AUTO_PROXY_MIN_READY", 6, int, 1, 200))
        self.target = max(self.min_ready, int(
            target if target is not None
            else _env_num("JNL_AUTO_PROXY_TARGET", 20, int, 1, 500)))
        self.max_add = int(
            max_add if max_add is not None
            else _env_num("JNL_AUTO_PROXY_MAX_ADD", 12, int, 1, 200))
        self.interval = float(
            interval if interval is not None
            else _env_num("JNL_AUTO_PROXY_INTERVAL", 180.0, float, 20.0, 86400.0))
        self.retry_interval = float(
            retry_interval if retry_interval is not None
            else _env_num("JNL_AUTO_PROXY_RETRY", 30.0, float, 10.0, 600.0))
        self.timeout = float(
            timeout if timeout is not None
            else _env_num("JNL_AUTO_PROXY_TIMEOUT", 6.0, float, 1.0, 60.0))
        self.concurrency = int(
            concurrency if concurrency is not None
            else _env_num("JNL_AUTO_PROXY_CONCURRENCY", 120, int, 5, 500))
        self.max_test = int(
            max_test if max_test is not None
            else _env_num("JNL_AUTO_PROXY_MAX_TEST", 400, int, 10, 2000))
        self.webshare_api_key = (
            webshare_api_key if webshare_api_key is not None
            else os.environ.get("WEBSHARE_API_KEY", "")
        ).strip()
        self.connect_host = connect_host or CONNECT_HOST
        self.connect_port = int(connect_port or CONNECT_PORT)

        self._enabled = threading.Event()
        if enabled:
            self._enabled.set()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._run_soon = bool(enabled)
        self._lock = threading.Lock()
        self._busy = False
        if state_file is _DEFAULT_STATE_FILE:
            self.state_file = auto_keys_file()
        else:
            self.state_file = Path(state_file) if state_file else None
        self._auto_keys: set[str] = self._load_auto_keys()
        self._next_run_at = 0.0
        self._last_failure_nudge = 0.0
        self._initial_logged = False
        self._source_err_seen: set[tuple] = set()
        self._state = {
            "phase": "idle",
            "last_run_at": None,
            "last_result": None,
            "last_added": 0,
            "last_tested": 0,
            "last_valid": 0,
            "last_ready": 0,
            "last_total": 0,
            "last_sources": [],
            "last_error": None,
        }

    # ── helpers ─────────────────────────────────────────────────
    @property
    def enabled(self) -> bool:
        return self._enabled.is_set()

    def _log(self, level: str, message: str) -> None:
        if self.log_cb:
            try:
                self.log_cb(level, message)
            except Exception:
                pass

    def _persist(self, pool) -> None:
        if self.persist_cb:
            try:
                self.persist_cb(pool)
            except Exception as exc:
                self._log("warn", f"Auto proxy: could not persist proxies.txt: {exc}")

    def _load_auto_keys(self) -> set:
        if not self.state_file:
            return set()
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return set()
        keys = data.get("keys", []) if isinstance(data, dict) else data
        if not isinstance(keys, list):
            return set()
        return {str(k) for k in keys if isinstance(k, str) and k}

    def _save_auto_keys(self) -> None:
        if not self.state_file:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_name(self.state_file.name + ".tmp")
            tmp.write_text(
                json.dumps({"keys": sorted(self._auto_keys)}, indent=0),
                encoding="utf-8")
            os.replace(tmp, self.state_file)
        except Exception as exc:
            self._log("warn", f"Auto proxy: could not save auto-proxy index: {exc}")

    def _set_phase(self, phase: str) -> None:
        with self._lock:
            self._state["phase"] = phase

    def _active_sources(self) -> list:
        sources = [dict(s) for s in self.sources]
        if self.webshare_api_key:
            sources.insert(0, {
                "name": "webshare",
                "kind": "webshare",
                "api_key": self.webshare_api_key,
                "limit": 100,
                "timeout": 15.0,
            })
        return sources

    def _gather_candidates(self, pool, sources: list):
        existing = {proxy_mod.proxy_key(px) for px in pool.snapshot()}
        fetched = []
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(sources)))) as ex:
            futures = [ex.submit(_fetch_source, src) for src in sources]
            for src, fut in zip(sources, futures):
                try:
                    name, proxies, err = fut.result()
                except Exception as exc:
                    name, proxies, err = (
                        str(src.get("name") or "source"), [],
                        f"{type(exc).__name__}: {exc}")
                fetched.append((src, name, proxies, err))

        per_source = []
        stats = []
        queued = set(existing)
        for src, name, proxies, err in fetched:
            limit = int(src.get("limit") or 120)
            fresh = []
            for px in proxies:
                key = proxy_mod.proxy_key(px)
                if not key or key in queued:
                    continue
                queued.add(key)
                fresh.append(px)
                if len(fresh) >= limit:
                    break
            per_source.append(fresh)
            stats.append({
                "name": name,
                "fetched": len(proxies),
                "fresh": len(fresh),
                "error": err,
            })

        candidates = []
        while len(candidates) < self.max_test and any(per_source):
            for bucket in per_source:
                if bucket and len(candidates) < self.max_test:
                    candidates.append(bucket.pop(0))
        return candidates, stats

    def _log_source_errors(self, stats: list) -> None:
        current = set()
        for st in stats:
            err = st.get("error")
            if not err:
                continue
            signature = (st.get("name"), err)
            current.add(signature)
            if signature not in self._source_err_seen:
                self._log(
                    "warn",
                    f"Auto proxy source '{st.get('name')}' failed: {err}")
        self._source_err_seen = current

    # ── lifecycle / control ─────────────────────────────────────
    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled:
            self._enabled.set()
            with self._lock:
                self._run_soon = True
            self._wake.set()
        else:
            self._enabled.clear()
            self._wake.set()

    def trigger(self) -> bool:
        """Request a fetch cycle as soon as possible (ignored while OFF)."""
        if not self._enabled.is_set():
            return False
        with self._lock:
            self._run_soon = True
        self._wake.set()
        return True

    def on_pool_failure(self) -> None:
        """Called by ProxyPool whenever a bot request fails through a proxy.

        Wakes the refill thread immediately when ready proxies drop below the
        minimum, so a dead proxy account doesn't stall the bots for a full
        interval.  Throttled so bursts of failures are cheap.
        """
        if not self._enabled.is_set() or self._stop.is_set():
            return
        now = time.monotonic()
        with self._lock:
            if (self._busy or now - self._last_failure_nudge < 5.0
                    or not self._enabled.is_set()):
                return
            self._last_failure_nudge = now
        try:
            rows = self.pool_getter().status()
            ready = sum(1 for r in rows if r["cooling_s"] <= 0)
        except Exception:
            return
        if ready >= self.min_ready:
            return
        with self._lock:
            if self._busy or self._stop.is_set() or not self._enabled.is_set():
                return
            self._run_soon = True
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout=3.0)

    def _next_wait(self) -> float:
        """Normal interval when healthy; short retry while the pool is low."""
        try:
            rows = self.pool_getter().status()
            ready = sum(1 for r in rows if r["cooling_s"] <= 0)
        except Exception:
            return self.retry_interval
        if ready < self.min_ready:
            return min(self.interval, self.retry_interval)
        return self.interval

    def _wait_next(self) -> bool:
        with self._lock:
            run_soon = self._run_soon
            self._run_soon = False
        if run_soon:
            with self._lock:
                self._next_run_at = time.monotonic()
            return True
        deadline = time.monotonic() + self._next_wait()
        with self._lock:
            self._next_run_at = deadline
        while not self._stop.is_set() and self._enabled.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            if self._wake.wait(min(remaining, 1.0)):
                self._wake.clear()
                if self._stop.is_set() or not self._enabled.is_set():
                    return False
                with self._lock:
                    # Consume the trigger/hook that woke us so the cycle runs once.
                    self._run_soon = False
                    self._next_run_at = time.monotonic()
                return True
        return False

    def run(self) -> None:
        while not self._stop.is_set():
            if not self._enabled.is_set():
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            if not self._wait_next():
                continue
            if self._stop.is_set() or not self._enabled.is_set():
                continue
            try:
                self.run_cycle()
            except Exception as exc:
                with self._lock:
                    self._state["last_result"] = "error"
                    self._state["last_error"] = f"{type(exc).__name__}: {exc}"
                self._log("error",
                          f"Auto proxy cycle failed: {type(exc).__name__}: {exc}")

    # ── status ──────────────────────────────────────────────────
    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            state = dict(self._state)
            state["last_sources"] = [dict(s) for s in self._state.get("last_sources", [])]
            busy = self._busy
            enabled = self.enabled
            if busy:
                next_in = 0
            elif not enabled:
                next_in = 0
            else:
                next_in = max(0, int(round(self._next_run_at - now)))
            state.update({
                "enabled": enabled,
                "busy": busy,
                "phase": state.get("phase", "idle") if busy else ("disabled" if not enabled else "idle"),
                "alive": self.is_alive(),
                "next_run_in": next_in,
                "auto_tracked": len(self._auto_keys),
                "webshare_configured": bool(self.webshare_api_key),
                "config": {
                    "min_ready": self.min_ready,
                    "target": self.target,
                    "max_add": self.max_add,
                    "interval": self.interval,
                    "retry_interval": self.retry_interval,
                    "timeout": self.timeout,
                    "concurrency": self.concurrency,
                    "max_test": self.max_test,
                    "sources": len(self.sources) + (1 if self.webshare_api_key else 0),
                    "provider": "webshare+public" if self.webshare_api_key else "public",
                },
            })
            return state

    # ── one refill cycle ────────────────────────────────────────
    def run_cycle(self, manual: bool = False) -> None:
        with self._lock:
            if self._busy:
                return
            self._busy = True
            self._state.update({
                "phase": "checking",
                "last_run_at": _now(),
                "last_error": None,
                "last_tested": 0,
                "last_valid": 0,
                "last_added": 0,
            })
        try:
            self._cycle_body(manual)
        finally:
            with self._lock:
                self._busy = False
                self._state["phase"] = "idle" if self.enabled else "disabled"

    def _cycle_body(self, manual: bool) -> None:
        pool = self.pool_getter()
        auto_keys = self._auto_keys

        # 0. Forget tracked keys that are no longer in the pool.
        live = {row["key"] for row in pool.status()}
        stale = auto_keys - live
        if stale:
            auto_keys.difference_update(stale)
            self._save_auto_keys()

        # 1. Drop auto-added proxies that are cooling down after failures.
        pruned = []
        for row in pool.status():
            if row["key"] in auto_keys and row["cooling_s"] > 0:
                if pool.remove(row["key"]):
                    pruned.append(row["key"])
        for key in pruned:
            auto_keys.discard(key)
        if pruned:
            self._persist(pool)
            self._save_auto_keys()
            self._log("info",
                      f"Auto proxy: pruned {len(pruned)} cooling auto-proxy(ies)")

        rows = pool.status()
        total = len(rows)
        ready = sum(1 for r in rows if r["cooling_s"] <= 0)
        with self._lock:
            self._state["last_ready"] = ready
            self._state["last_total"] = total

        # 2. Healthy pool: nothing to do.
        if ready >= self.min_ready:
            with self._lock:
                self._state.update({
                    "last_result": "skipped",
                    "last_added": 0,
                    "last_tested": 0,
                    "last_valid": 0,
                })
            if manual or not self._initial_logged:
                self._initial_logged = True
                self._log(
                    "info",
                    f"Auto proxy: pool healthy ({ready} ready / {total} total, "
                    f"min {self.min_ready}) — no fetch needed")
            return

        # 3. Make room when the pool is at its soft cap.
        max_pool = self.target + self.max_add
        if total >= max_pool:
            removed = 0
            for px in pool.snapshot():
                if total - removed <= self.target:
                    break
                key = proxy_mod.proxy_key(px)
                if key in auto_keys and pool.remove(key):
                    auto_keys.discard(key)
                    removed += 1
            if removed:
                self._persist(pool)
                self._save_auto_keys()
                self._log("info",
                          f"Auto proxy: rotated out {removed} old auto-proxy(ies)")
                rows = pool.status()
                total = len(rows)
                ready = sum(1 for r in rows if r["cooling_s"] <= 0)
                with self._lock:
                    self._state["last_ready"] = ready
                    self._state["last_total"] = total

        space = max(0, max_pool - total)
        want = min(self.max_add, max(1, self.target - ready), space)
        if want <= 0:
            message = (
                f"Auto proxy: {ready} ready of {total} proxies but the pool is at "
                f"capacity ({max_pool}) with manually added proxies — remove some "
                f"to free room for auto refill")
            with self._lock:
                self._state.update({"last_result": "capacity", "last_error": message})
            self._log("warn", message)
            return

        self._log(
            "info",
            f"Auto proxy: only {ready} ready of {total} proxies "
            f"(min {self.min_ready}) — fetching {want} replacement(s)…")

        # 4. Fetch candidate lists.
        self._set_phase("fetching")
        sources = self._active_sources()
        candidates, stats = self._gather_candidates(pool, sources)
        self._log_source_errors(stats)
        with self._lock:
            self._state["last_sources"] = stats
        if not candidates:
            message = "Auto proxy: no fresh candidates from any source"
            with self._lock:
                self._state.update({"last_result": "no_candidates", "last_error": message})
            self._log("warn", message)
            return

        # 5. Validate via HTTP CONNECT to the Garena login host.
        self._set_phase("validating")
        with self._lock:
            self._state["last_tested"] = len(candidates)
        self._log(
            "info",
            f"Auto proxy: testing {len(candidates)} candidate(s) via CONNECT "
            f"{self.connect_host}:{self.connect_port} …")
        valid = validate_candidates(
            candidates, want=want, timeout=self.timeout,
            concurrency=self.concurrency, connect_host=self.connect_host,
            connect_port=self.connect_port)

        # 6. Add validated proxies live + persist (never exceed the cycle budget).
        self._set_phase("adding")
        added = 0
        for px, _latency in valid[:want]:
            if pool.add(px):
                auto_keys.add(proxy_mod.proxy_key(px))
                added += 1
        if added:
            self._persist(pool)
            self._save_auto_keys()
        rows = pool.status()
        total = len(rows)
        ready = sum(1 for r in rows if r["cooling_s"] <= 0)
        with self._lock:
            self._state.update({
                "last_added": added,
                "last_valid": len(valid),
                "last_ready": ready,
                "last_total": total,
                "last_result": "added" if added else "no_valid",
            })
        if added:
            self._initial_logged = True
            avg_ms = sum(lat for _, lat in valid) / max(1, len(valid))
            self._log(
                "ok",
                f"Auto proxy: tested {len(candidates)} candidate(s), "
                f"{len(valid)} passed CONNECT, +{added} added "
                f"(~{avg_ms:.0f} ms) · pool now {ready} ready / {total}")
        else:
            message = (
                f"Auto proxy: tested {len(candidates)} candidate(s) — none "
                f"passed the CONNECT check; keeping current pool")
            with self._lock:
                self._state["last_error"] = message
            self._log("warn", message)


# ═══════════════════════════════════════════════════════════════════════
#  Process singleton (created/started by ui_server.main)
# ═══════════════════════════════════════════════════════════════════════
_manager = None
_manager_lock = threading.Lock()


def get_manager(pool_getter=None, persist_cb=None, log_cb=None,
                enabled: bool | None = None, start: bool = False):
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = AutoProxyManager(
                pool_getter or proxy_mod.get_pool,
                persist_cb=persist_cb,
                log_cb=log_cb,
                enabled=True if enabled is None else bool(enabled),
            )
        if start and not _manager.is_alive():
            _manager.start()
        return _manager
