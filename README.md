# discord-bots

Private monorepo hosting multiple independent Discord bots behind one shared Render Free (512 MiB) web service.

## Layout

- `bots/pak/` — PAK-Originals Clash of Clans clan bot (`python -m bot`)
- `bots/macrion-jr/` — Macrion Jr. member join/departure logger (`python -m macrion_jr`, GPL-3.0-or-later)
- `bots/pi/` — Isolated Pi Discord MCP bridge (`python -m pi_bridge`)
- `host/` — Lightweight `aiohttp` reverse proxy and bounded subprocess supervisor (`python -m host`)
- `tests/` — Host routing, env-isolation, and crash-isolation tests

## Architecture & Isolation

- **Separate Python processes:** `host` spawns each enabled bot in its own subprocess (`asyncio.create_subprocess_exec`) with a strictly filtered environment.
- **No Discord token cross-leakage:** `pak` only receives `PAK_*` (or legacy unprefixed PAK keys), `macrion-jr` only receives `MACRION_*` (or legacy `DISCORD_BOT_TOKEN`/`DISCORD_GUILD_ID`/`DISCORD_LOG_CHANNEL_ID`), and `pi` only receives `PI_*`—except on Render live (`RENDER=true`, non-PR), where `host` forwards the effective `PAK_DATABASE_URL` / `DATABASE_URL` to `pi` as `PI_DATABASE_URL` if no explicit `PI_DATABASE_URL` is set. Pi's tool interface provides no general DB or SQL access. Laptop `./dev` never shares PAK's database with Pi.
- **Crash isolation & bounded restarts:** Each bot has independent exponential backoff (`HOST_INITIAL_BACKOFF_SECONDS` to `HOST_MAX_BACKOFF_SECONDS`) and a bounded restart budget (`HOST_MAX_RESTARTS` within `HOST_RESTART_WINDOW_SECONDS`). A failing `pi` or `macrion-jr` process stops restarting after exhausting its budget and never takes down `pak` or the host.
- **Safe defaults & credential-based auto-enable:** PAK defaults to enabled. When `ENABLE_MACRION_JR` is unset, Macrion Jr auto-starts only if all three required settings (`MACRION_DISCORD_BOT_TOKEN` / `DISCORD_BOT_TOKEN`, `MACRION_DISCORD_GUILD_ID` / `DISCORD_GUILD_ID`, and `MACRION_DISCORD_LOG_CHANNEL_ID` / `DISCORD_LOG_CHANNEL_ID`) are nonblank; **keep the old standalone `macrion-bot` service suspended when the same token is used** so only one Gateway listener runs. When `ENABLE_PI` is unset, Pi auto-starts only if both `PI_DISCORD_TOKEN` and `PI_MCP_AUTH_TOKEN` are nonblank. `ENABLE_PAK=false`, `ENABLE_MACRION_JR=false`, and `ENABLE_PI=false` remain optional emergency opt-outs, and `true` with incomplete credentials fails closed.
- **Pi storage & Render persistence:** On laptop `./dev`, Pi uses local SQLite (`data/pi_bridge.sqlite3`) for MCP Events subscriptions, verification cache, inbound rules, debounce settings, and owner DM state (no Discord message bodies). On Render live (`RENDER=true`, non-PR), `host` passes PAK's effective Postgres DSN to `pi` as `PI_DATABASE_URL` (unless overridden), and `PostgresBridgeStore.connect()` idempotently creates and uses a single private `pi_bridge.state` table (never touching PAK's `public` tables). Without `PI_DATABASE_URL` (e.g., PR previews or ephemeral SQLite), dynamic rules and subscriptions are best-effort and reset on restart/redeploy, failing closed to the owner-only code default (`cursor: null`, no missed-event replay).
- **Pi permission & security boundary:** The bot can read only guild text channels its Discord role can see and read (`View Channel` + `Read Message History`), and send/reply where it has `Send Messages` (use Discord role/channel permissions to scope it). Private threads, DMs (unless explicitly enabled with an owner allowlist), and admin mutations are off by default, and mass mentions are blocked. Optional legacy `PI_ALLOWED_GUILD_IDS` / `PI_ALLOWED_CHANNEL_IDS` / `PI_WRITES_ENABLED=false` still narrow access if set.
- **512 MiB Free tier:** `host` uses only `aiohttp` (no `discord.py` in the supervisor process), keeping combined RSS comfortably under 512 MiB.

## Single-PORT Routing

| Public Route | Target | Notes |
| --- | --- | --- |
| `GET /` | `pak` `/` | Preserves `"PAK-Originals bot is awake."` |
| `GET /health` | `host` + `pak` `/health` | Render health check; preserves PAK health fields + adds `bots` status map |
| `GET /healthz`, `GET /macrion/healthz` | `macrion-jr` `/healthz` | Preserves Macrion Jr readiness (`200` ready / `503` starting or disabled) |
| `GET/POST /pi-mcp/mcp`, `GET /pi-mcp/health` | `pi` `/mcp`, `/health` (or `404` when `pi-tunnel` active) | Preserves Pi Bearer auth locally; hidden (`404`) on Render live when `PI_TUNNEL_ID` + `PI_TUNNEL_API_KEY` are set |

## Local Setup & Isolated Launch

Install shared dependencies once:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Run offline test suites:

```bash
# Host isolation & routing tests
.venv/bin/python -m unittest discover -s tests -v

# Individual bot offline tests
PYTHONPATH=bots/pak .venv/bin/python -m unittest discover -s bots/pak/tests -v
PYTHONPATH=bots/macrion-jr .venv/bin/python -m unittest discover -s bots/macrion-jr/tests -v
PYTHONPATH=bots/pi .venv/bin/python -m unittest bots/pi/tests/test_pi_bridge.py -v
```

Launch a single bot standalone (uses that bot's own `.env` if present):

```bash
PYTHONPATH=bots/pak .venv/bin/python -m bot
PYTHONPATH=bots/macrion-jr .venv/bin/python -m macrion_jr
PYTHONPATH=bots/pi .venv/bin/python -m pi_bridge
```

Launch the combined host locally in one foreground command (reads root `.env`, binds `127.0.0.1:3000`, and starts the `pi-test` tunnel only when Pi is enabled):

```bash
# One-time local tunnel setup (when testing Pi via ChatGPT):
# 1. Install tunnel-client: brew install openai/tools/tunnel-client
# 2. Initialize the pi-test profile pointing at the host's Pi MCP route:
#    tunnel-client init --sample sample_mcp_remote_no_auth --profile pi-test \
#      --tunnel-id <TUNNEL_ID> --mcp-server-url http://127.0.0.1:3000/pi-mcp/mcp
# 3. Set CONTROL_PLANE_API_KEY in root .env (or export it in your shell).

# Recurring foreground launch:
./dev                   # uses .env / shell defaults
./dev --only pi         # run only Pi + pi-test tunnel
./dev --only pi,pak     # run Pi (+ tunnel) and PAK
./dev --no-pi           # run default bots without Pi or tunnel
./dev --pi --no-pak     # force Pi on and PAK off for this run
```

CLI flags override inherited shell env and `.env` for that invocation only (never editing `.env`), reject ambiguous combinations (`--only` with `--<bot>`/`--no-<bot>`, or `--pi` with `--no-pi`), and still enforce credential prerequisites. `Ctrl+C` or `SIGTERM` cleanly shuts down all owned processes.

Alternatively, run the host alone without tunnel supervision:

```bash
.venv/bin/python -m host
```

## Environment Key Prefix Mapping

| Source Service | Source Env Key | Monorepo Host Env Key | Subprocess Env Key |
| --- | --- | --- | --- |
| PAK-Originals | `DISCORD_TOKEN` | `PAK_DISCORD_TOKEN` (fallback `DISCORD_TOKEN`) | `DISCORD_TOKEN` |
| PAK-Originals | `DATABASE_URL` | `PAK_DATABASE_URL` (fallback `DATABASE_URL`) | `DATABASE_URL` |
| PAK-Originals | `COC_TOKENS` | `PAK_COC_TOKENS` (fallback `COC_TOKENS`) | `COC_TOKENS` |
| PAK-Originals | `COC_EMAIL` | `PAK_COC_EMAIL` (fallback `COC_EMAIL`) | `COC_EMAIL` |
| PAK-Originals | `COC_PASSWORD` | `PAK_COC_PASSWORD` (fallback `COC_PASSWORD`) | `COC_PASSWORD` |
| Macrion Jr. | `DISCORD_BOT_TOKEN` | `MACRION_DISCORD_BOT_TOKEN` (fallback `DISCORD_BOT_TOKEN`) | `DISCORD_BOT_TOKEN` |
| Macrion Jr. | `DISCORD_GUILD_ID` | `MACRION_DISCORD_GUILD_ID` (fallback `DISCORD_GUILD_ID`) | `DISCORD_GUILD_ID` |
| Macrion Jr. | `DISCORD_LOG_CHANNEL_ID` | `MACRION_DISCORD_LOG_CHANNEL_ID` (fallback `DISCORD_LOG_CHANNEL_ID`) | `DISCORD_LOG_CHANNEL_ID` |
| Pi Bridge | `PI_DISCORD_TOKEN`, `PI_MCP_AUTH_TOKEN` | `PI_DISCORD_TOKEN`, `PI_MCP_AUTH_TOKEN` | `PI_*` (`PI_BRIDGE_HOST=127.0.0.1`, `PI_BRIDGE_COHOST=false`) |
| Pi Tunnel (Render live) | `PI_TUNNEL_ID`, `PI_TUNNEL_API_KEY` | `PI_TUNNEL_ID`, `PI_TUNNEL_API_KEY` | `CONTROL_PLANE_TUNNEL_ID`, `CONTROL_PLANE_API_KEY`, `PI_MCP_AUTH_HEADER` |

On Render live (`RENDER=true`, non-PR), `host` automatically passes PAK's effective `PAK_DATABASE_URL` / `DATABASE_URL` to `pi` as `PI_DATABASE_URL` if no explicit `PI_DATABASE_URL` is configured, and `PostgresBridgeStore.connect()` idempotently creates `pi_bridge.state` on startup—no extra Render env keys or manual SQL steps are needed.

## Render Configuration (`render.yaml`)

- **Build command:** `./scripts/render_build.sh` (installs `requirements.txt` and downloads + SHA256-verifies official `openai/tunnel-client` v0.0.22 for Linux x86_64 into `.bin/tunnel-client`)
- **Start command:** `python -m host`
- **Health check path:** `/health`
- **Plan:** `free` (single instance)
- **Production Pi tunnel:** On Render live (`RENDER=true`, non-PR) when `PI_TUNNEL_ID` and `PI_TUNNEL_API_KEY` are set alongside `PI_DISCORD_TOKEN` and `PI_MCP_AUTH_TOKEN`, `host` waits for `pi` `/health` (`200`), supervises `tunnel-client` pointing at `http://127.0.0.1:18003/mcp` with static Bearer indirection, and hides raw public `/pi-mcp/*` routes (`404`).

## Adding a Fourth Bot

1. Place the bot package and its tests under `bots/<new-bot>/` (and merge any new Python dependencies into root `requirements.txt`).
2. In `host/config.py`, add an `env_builder` function (e.g. `build_<new_bot>_env`) that maps only `<PREFIX>_*` keys and sets an isolated `PORT` and `PYTHONPATH`.
3. Add a `BotSpec` entry in `HostConfig.from_env()` with `enable_env` (`ENABLE_<NEW_BOT>`, defaulting to `false`) and a unique internal loopback port (`18004`, etc.).
4. If the bot exposes HTTP routes, add a proxy route in `host/app.py` under a distinct prefix (e.g. `/<new-bot>/...`) and add unit tests in `tests/test_host.py`.
