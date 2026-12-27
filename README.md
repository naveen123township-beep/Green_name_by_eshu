# ESHU CODEX — Web Control Panel & Continuous Match Runner

`main.py` starts the **ESHU CODEX** web control panel, prints a localhost URL
and serves a live dashboard for running accounts continuously. Every account
in the pool re-joins matchmaking automatically after a kick, disconnect, game
restart or failed round, and keeps repeating until you press **Stop**.

## Install and launch

```bash
python3 -m venv venv
. venv/bin/activate
pip install -r requirements.txt
python main.py
```

Example output:

```
  ╔══════════════════════════════════════════════════════════╗
  ║              E S H U   C O D E X   PANEL                ║
  ╚══════════════════════════════════════════════════════════╝
  Local URL : http://127.0.0.1:8765/
  Network   : http://<lan-ip>:8765/   (VPS: http://<server-ip>:8765/)
  Accounts  : 6177   Proxies: 30   Env: Termux
```

Options / environment variables:

- `python main.py --port 8080` (or `PORT=8080`) — listen port (auto-tries the next 9 ports if busy)
- `python main.py --host 127.0.0.1` (or `HOST=127.0.0.1`) — bind address (default `0.0.0.0`, works on LAN/VPS)
- `python main.py --no-browser` — do not try to open the dashboard automatically
- `JNL_PANEL_PASSWORD=...` (and optional `JNL_PANEL_USER`, default `admin`) — protect the panel with HTTP Basic Auth; recommended on any public URL
- `JNL_DATA_DIR=/data` — store SQLite DB, `proxies.txt`, `.proxy_auto_keys.json` and logs there (set automatically in the Docker image)
- Docker: `docker build -t eshu-codex . && docker run -p 8765:8765 -e JNL_PANEL_PASSWORD=change-me -v eshu-data:/data eshu-codex` then open `http://<server-ip>:8765/`

## Deploy on Railway

This repository is ready for Railway:

- `Dockerfile` + `docker-entrypoint.sh` — install `requirements.txt`, seed `/data`,
  bind `0.0.0.0:$PORT`, healthcheck `/healthz`, graceful SIGTERM shutdown.
- `Procfile` + `.python-version` — Nixpacks/Railpack fallback (Python 3.12).
- `railway.json` — pins the Dockerfile builder, one replica, healthcheck and
  restart policy on services that read Config-as-Code. Railway also
  auto-detects the root `Dockerfile` even without it.

### Steps

1. Create a Railway service from this folder (GitHub repo, `railway up`, or
   upload). Railway auto-detects `Dockerfile` and injects `PORT`.
2. Add a **Volume** mounted at **`/data`** (`+ New → Volume` on the service).
   This is required so SQLite accounts, proxies, proxy settings and logs
   survive redeploys/restarts.
3. Open **Variables** and set:
   - `JNL_PANEL_PASSWORD` — strong password for the panel login
     (**required for a public URL**; `JNL_PANEL_USER` defaults to `admin`).
   - `WEBSHARE_API_KEY` — optional, your own WebShare API key.
   - Optional overrides from `.env.example` (`JNL_AUTO_PROXY_*`, runner tuning).
   - Do **not** set `PORT`; Railway injects it automatically.
4. Under **Settings → Networking**, generate a public domain (target port is
   `PORT`). The healthcheck path is `/healthz`.
5. Deploy, open `https://<your-domain>/`, log in with the Basic Auth
   credentials and press **START**. Accounts, proxies and logs now live in
   `/data` on the volume.

CLI shortcut: `npm i -g @railway/cli`, `railway login`, `railway init`,
`railway up` — then add the `/data` volume, variables and public domain in
the Railway dashboard.

### What gets seeded on first boot

The container's `docker-entrypoint.sh` fills missing files in `/data` from the
image (it never overwrites an existing volume):

- `jnlnalso.db` → `/data/jnlnalso.db` (current local DB, 6,177 accounts;
  falls back to `webapp/instance/jnlnalso.db` if present)
- `proxies.txt` → `/data/proxies.txt`
- `.proxy_auto_keys.json` → `/data/.proxy_auto_keys.json`

If you deploy from GitHub without those data files, the app starts with an
empty account pool — import accounts and add proxies from the panel (or copy
a DB into the volume).

> **Secrets notice:** `.env`, logs, `.web_panel.pid` and `*.bak` files are
> excluded from the Docker image by `.dockerignore`. The account database and
> `proxies.txt` are bundled as seed data when present, so keep the Railway
> service and any Git repo **private**. If you enable the panel password, it
> is read from Railway Variables and never baked into the image.

## Control panel features

- **System status** — total accounts, active bots in match, total points, completed sessions, proxy pool state and current session details (map, joined, points, likes, elapsed).
- **Run Control** — map code (6-char BR code or 36-char Craftland ID, with or without `#FREEFIRE`), match duration, delay between rounds and parallel accounts (`0` = all accounts A–Z). **Start Continuous Run** launches the loop; **Stop** ends it.
- **Continuous runner** — all accounts run concurrently (bounded by the parallel limit). Accounts are never dropped for the session: login/round/join failures back off with a cap and retry forever; after each match ends or gets interrupted the account starts a new round after the configured delay until Stop.
- **Proxy Pool (live)** — **ADD PROXY WHILE RUNNING**: paste `host:port:user:pass` (or a proxy URL) and press *Add Proxy Live*. The shared round-robin `ProxyPool` is updated immediately for every running bot's HTTP logins, TCP match handshake and UDP join, and changes persist to `proxies.txt`. Individual proxies can be removed live; failed proxies enter automatic cooldowns.
- **Auto Proxy Engine** — background refill thread (ON/OFF + *Fetch Now* in the panel). When ready proxies drop below the minimum it pulls free public HTTP proxy lists (and your own WebShare proxies when `WEBSHARE_API_KEY` is set), validates each candidate with a real HTTP CONNECT tunnel to `100067.connect.garena.com:443`, and adds only the ones that answer `200 OK` to the live pool + `proxies.txt`. Auto-added proxies that later fail are pruned/replaced automatically; manually added proxies are never auto-removed.
- **Account Pool A–Z** — upload/paste `accounts.json` or TXT (`uid:password` per line). *Merge* adds new accounts (attaching them live to a running session) and updates changed passwords; *Replace* resets the pool when no session is running.
- **Live Logs** — live DB-backed log tail with level filter and follow mode.
- **Recent Sessions** — run history with joined/points/likes and timings.
- On boot, stale `running` rows from a previous dead process are closed and account statuses reset to `idle`.

## HTTP API (JSON)

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/` | Control panel (`index.html`) |
| GET | `/api/status` | Live status, stats, config and latest run |
| GET | `/api/logs?since=ID&limit=250` | New log entries (polling) |
| GET | `/api/accounts?q=&status=&offset=0&limit=50` | Account pool page/search |
| GET | `/api/proxies` | Live proxy pool with cooldown/failure info |
| GET | `/api/runs?limit=20` | Session history |
| POST | `/api/start` | `{map_code, match_time, delay, concurrency}` → start continuous run |
| POST | `/api/stop` | Stop active session |
| POST | `/api/accounts/import` | `{raw, mode: "merge"\|"replace"}` → import accounts |
| POST | `/api/proxies/add` | `{raw}` → add proxy line(s) live |
| POST | `/api/proxies/remove` | `{proxy}` → remove by `host:port:username` or line |
| POST | `/api/proxies/auto` | `{enabled: true\|false}` → toggle automatic refill engine |
| POST | `/api/proxies/auto/run` | Trigger a fetch/validation cycle now (when engine is ON) |

## Account file formats

JSON list (also accepts `{"accounts": [...]}` wrappers):

```json
[
  {"uid": "8617375698", "password": "ESHU...", "region": "IND", "nickname": "ESHU_..."}
]
```

Or plain text, one per line:

```
8617375698:ESHU...
8617378491 ESHU...
```

The database lives at `jnlnalso.db` next to `main.py` (a `webapp/instance/`
copy is also supported; override the folder with `JNL_DATA_DIR`). When
`JNL_DATA_DIR` is set, `proxies.txt`, `.proxy_auto_keys.json` and `logs/`
also default to that directory; individual paths can be overridden with
`JNL_PROXIES_FILE`, `JNL_AUTO_KEYS_FILE` and `JNL_LOG_DIR`.

## Proxy configuration

Proxies are merged from all configured sources (duplicates on `host:port:user` removed):

1. `proxies.txt` next to `main.py` — `host:port:username:password` or `socks5://user:pass@host:port`, one per line (editable live from the panel)
2. `JNL_PROXY_LIST=host:port:user:pass,...` environment variable
3. Standard `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` environment variables

All outbound paths use the pool: HTTP(S) login chain (OAuth, MajorLogin,
GetLoginData, workshop likes), match-server TCP (auth, preload, MATCH-START)
and match UDP join (SOCKS5 UDP ASSOCIATE relay). Proxies are used round-robin
with failure cooldowns; direct connection is the final fallback. Set
`JNL_PROXY=0` to force direct connections.

### Automatic proxy refill (no more manual copy-paste)

The **Auto Proxy Engine** runs in a background thread and keeps the pool
stocked. It is ON by default (`JNL_AUTO_PROXY=1`, also toggled + persisted
from the panel):

1. Every `JNL_AUTO_PROXY_INTERVAL` seconds (default 180) it counts ready
   proxies. If at least `JNL_AUTO_PROXY_MIN_READY` (default 6) are ready, it
   does nothing. While ready proxies stay below the minimum it retries every
   `JNL_AUTO_PROXY_RETRY` seconds (default 30), and pool failures wake it
   immediately instead of waiting for the interval.
2. Otherwise it fetches fresh candidates from no-signup public HTTP lists
   (ProxyScrape, ProxyNova-style lists via Geonode, Proxifly, Monosans,
   TheSpeedX) and, when `WEBSHARE_API_KEY` is present, from your own WebShare
   account through the official API.
3. Each candidate is tested with a real `CONNECT 100067.connect.garena.com:443`
   handshake (up to `JNL_AUTO_PROXY_MAX_TEST` candidates, default 400, with
   `JNL_AUTO_PROXY_CONCURRENCY` parallel checks and `JNL_AUTO_PROXY_TIMEOUT`
   seconds per candidate).
4. Proxies that answer `200 OK` are added live to the pool, persisted to
   `proxies.txt`, and tracked in `.proxy_auto_keys.json`. Tracked auto-added
   proxies that later fail/cool down are pruned and replaced on the next
   refill; proxies you added manually are never auto-removed.
5. The engine refills up to `JNL_AUTO_PROXY_TARGET` (default 20) proxies,
   adding at most `JNL_AUTO_PROXY_MAX_ADD` (default 12) per cycle. Press
   **Fetch Now** in the panel or `POST /api/proxies/auto/run` to force a cycle.

Free proxy provider by login (manual, safe route): **WebShare**
(<https://www.webshare.io/>) offers a free plan with 10 datacenter proxies
and 1 GB/month. Create the account yourself, copy the API key from the
dashboard and set `WEBSHARE_API_KEY=...` in `.env`. ESHU CODEX never
automates third-party account registration or temporary-email signups.

> **Security note:** public free proxies are shared, untrusted and often
> slow or short-lived. They are only a disposable fallback; use your own
> WebShare (or paid) proxies for anything sensitive. The engine's CONNECT
> test proves reachability, not trustworthiness or game-server acceptance.

## Optional terminal CLI

`python cli.py` launches the Rich interactive terminal edition (import
accounts, start/stop a session, status/logs/history). It shares the same
database and runner as the web panel. The CLI access gate verifies
`JNL_ACCESS_KEY_SHA256` from the environment or the built-in digest; skip the
animated intro with `JNL_SKIP_INTRO=1`.

## Project layout

- `main.py` — launcher: starts the web panel + continuous runner server
- `ui_server.py` — zero-dependency threaded HTTP server + `/api/*` handlers + optional Basic Auth
- `index.html` — ESHU CODEX control panel UI
- `runner.py` — async continuous match runner (per-account loops)
- `schema.py` — SQLite schema/migrations
- `resilience.py` — retry helpers and structured logging
- `jnlnalso.db` — seed account database (also copied under `webapp/instance/` for the local layout)
- `proxy.py` — live-editable proxy pool + TCP/UDP proxy transports
- `proxy_auto.py` — automatic proxy fetch/validation/refill engine + WebShare API client
- `protocol.py`, `constants.py` — game protocol and constants
- `cli.py` — optional terminal control center
- `proxies.txt` — persisted proxy list (live editable)
- `Dockerfile`, `docker-entrypoint.sh`, `.dockerignore` — Railway/Docker image + data seeding
- `Procfile`, `.python-version`, `railway.json` — Railway/Nixpacks configuration
- `requirements.txt` — Python dependencies installed by Railway/Docker

Keep account files, `.env`, and the database private.
