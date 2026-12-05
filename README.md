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
- **No credential cross-leakage:** `pak` only receives `PAK_*` (or legacy unprefixed PAK keys), `macrion-jr` only receives `MACRION_*`, and `pi` only receives `PI_*`.
- **Crash isolation & bounded restarts:** Each bot has independent exponential backoff (`HOST_INITIAL_BACKOFF_SECONDS` to `HOST_MAX_BACKOFF_SECONDS`) and a bounded restart budget (`HOST_MAX_RESTARTS` within `HOST_RESTART_WINDOW_SECONDS`). A failing `pi` or `macrion-jr` process stops restarting after exhausting its budget and never takes down `pak` or the host.
- **Safe defaults:** `ENABLE_PAK=true`, `ENABLE_MACRION_JR=false`, `ENABLE_PI=false`. Keep `ENABLE_PI=false` until `PI_DISCORD_TOKEN` and `PI_MCP_AUTH_TOKEN` are verified.
- **512 MiB Free tier:** `host` uses only `aiohttp` (no `discord.py` in the supervisor process), keeping combined RSS comfortably under 512 MiB.

## Single-PORT Routing

| Public Route | Target | Notes |
| --- | --- | --- |
| `GET /` | `pak` `/` | Preserves `"PAK-Originals bot is awake."` |
| `GET /health` | `host` + `pak` `/health` | Render health check; preserves PAK health fields + adds `bots` status map |
| `GET /healthz`, `GET /macrion/healthz` | `macrion-jr` `/healthz` | Preserves Macrion Jr readiness (`200` ready / `503` starting or disabled) |
| `GET/POST /pi-mcp/mcp`, `GET /pi-mcp/health` | `pi` `/mcp`, `/health` | Preserves Pi Bearer auth (`Authorization: Bearer <PI_MCP_AUTH_TOKEN>`), `401` challenge, and SSE/JSON-RPC |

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

Launch the combined host locally (reads root `.env`):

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
| Macrion Jr. | `DISCORD_BOT_TOKEN` | `MACRION_DISCORD_BOT_TOKEN` | `DISCORD_BOT_TOKEN` |
| Macrion Jr. | `DISCORD_GUILD_ID` | `MACRION_DISCORD_GUILD_ID` | `DISCORD_GUILD_ID` |
| Macrion Jr. | `DISCORD_LOG_CHANNEL_ID` | `MACRION_DISCORD_LOG_CHANNEL_ID` | `DISCORD_LOG_CHANNEL_ID` |
| Pi Bridge | `PI_*` | `PI_*` | `PI_*` (`PI_BRIDGE_HOST=127.0.0.1`, `PI_BRIDGE_COHOST=false`) |

## Render Configuration (`render.yaml`)

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `python -m host`
- **Health check path:** `/health`
- **Plan:** `free` (single instance)

## Adding a Fourth Bot

1. Place the bot package and its tests under `bots/<new-bot>/` (and merge any new Python dependencies into root `requirements.txt`).
2. In `host/config.py`, add an `env_builder` function (e.g. `build_<new_bot>_env`) that maps only `<PREFIX>_*` keys and sets an isolated `PORT` and `PYTHONPATH`.
3. Add a `BotSpec` entry in `HostConfig.from_env()` with `enable_env` (`ENABLE_<NEW_BOT>`, defaulting to `false`) and a unique internal loopback port (`18004`, etc.).
4. If the bot exposes HTTP routes, add a proxy route in `host/app.py` under a distinct prefix (e.g. `/<new-bot>/...`) and add unit tests in `tests/test_host.py`.
