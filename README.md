# Pi

A Discord bot for Clash of Clans rosters, member logs, and server assistance.

## Layout

- `pi/` — Root unified application package (`python -m pi`, with `python -m host` compatibility shim)
  - `pi/host/` — `aiohttp` reverse proxy, bounded subprocess supervisor, and `./dev` runner
  - `pi/unified_bot.py` — Single unified Discord Gateway client (`UnifiedDiscordBot`)
  - `pi/pak/` — Clash of Clans / FWA / roster watcher feature module
  - `pi/macrion/` — Macrion Jr. member join/departure logger feature module (GPL-3.0-or-later)
  - `pi/bridge/` — Discord / MCP bridge feature module (`python -m pi --test` / `./dev --only pi` for isolated Pi Test)
  - `pi/env.py` — Single root `.env` loader (existing process env always takes precedence)
- `host/` — Thin compatibility shim preserving `python -m host` for Render dashboards
- `tests/` — Unified offline test suite (`tests/test_host.py`, `tests/test_dev.py`, `tests/test_pi_bridge.py`, `tests/pak/`, `tests/macrion/`)

## Architecture & Consolidation

- **Single unified Discord Gateway client:** `host` spawns one `unified` subprocess (`python -m host.unified_bot`) that logs into Discord once using canonical `DISCORD_TOKEN` (legacy alias `PAK_DISCORD_TOKEN`, failing closed if both are set with different values and never falling back to `PI_DISCORD_TOKEN` or `MACRION_DISCORD_BOT_TOKEN`). Pi Test remains a separate Discord app/token for standalone local testing (`python -m pi_bridge`).
- **Strict guild scoping:** PAK slash commands and roster alerts are scoped strictly to `PAK_GUILD_ID` (global command sync is disabled and PAK fails closed if `PAK_GUILD_ID` is missing). Macrion Jr logs join/leave embeds only for `MACRION_DISCORD_GUILD_ID` into `MACRION_DISCORD_LOG_CHANNEL_ID`.
- **Safe defaults & credential-based auto-enable:** PAK defaults to enabled (`ENABLE_PAK=true`, requires `PAK_GUILD_ID` and `DATABASE_URL`). When `ENABLE_MACRION_JR` is unset, Macrion Jr auto-enables when `MACRION_DISCORD_GUILD_ID` (or `DISCORD_GUILD_ID`) and `MACRION_DISCORD_LOG_CHANNEL_ID` (or `DISCORD_LOG_CHANNEL_ID`) are nonblank. When `ENABLE_PI` is unset, Pi auto-enables when `PI_MCP_AUTH_TOKEN` is nonblank. `ENABLE_*=false` remains an emergency opt-out, and `true` with incomplete credentials fails closed.
- **Pi storage & Render persistence:** On laptop `./dev`, Pi uses local SQLite (`data/pi_bridge.sqlite3`) for MCP Events subscriptions, verification cache, inbound rules, debounce settings, and owner DM state (no Discord message bodies). On Render live (`RENDER=true`, non-PR), `host` passes PAK's effective Postgres DSN to `pi` as `PI_DATABASE_URL` (unless overridden), and `PostgresBridgeStore.connect()` idempotently creates and uses a single private `pi_bridge.state` table (never touching PAK's `public` tables). Without `PI_DATABASE_URL` (e.g., PR previews or ephemeral SQLite), dynamic rules and subscriptions are best-effort and reset on restart/redeploy, failing closed to the owner-only code default (`cursor: null`, no missed-event replay).
- **Pi permission & security boundary:** The bot can read only guild text channels, forums, and verified-accessible threads its Discord role can see and read (`View Channel` + `Read Message History`), and send/reply where it has `Send Messages` / `Send Messages in Threads`. Private threads require explicit membership or `Manage Threads`, DMs require `allow_owner_dms` + owner allowlist (verified against the active `self.user.id`), and mass mentions are blocked. Optional `PI_ALLOWED_GUILD_IDS` / `PI_ALLOWED_CHANNEL_IDS` / `PI_WRITES_ENABLED=false` still narrow access if set.
- **512 MiB Free tier:** `host` uses only `aiohttp` (no `discord.py` in the supervisor process), and `host.unified_bot` runs one `discord.py` Gateway connection instead of three, keeping combined RSS comfortably under 512 MiB.

## Single-PORT Routing

| Public Route | Target | Notes |
| --- | --- | --- |
| `GET /` | `unified` `/` | Unified bot status JSON |
| `GET /health` | `host` + `unified` `/health` | Render health check; preserves health fields + adds `bots` status map |
| `GET /healthz`, `GET /macrion/healthz` | `unified` `/healthz` | Preserves Macrion Jr readiness (`200` ready / `503` starting or disabled) |
| `GET/POST /pi-mcp/mcp`, `GET /pi-mcp/health` | `unified` `/mcp`, `/pi-health` (or `404` when `pi-tunnel` active) | Preserves Pi Bearer auth locally; hidden (`404`) on Render live when `PI_TUNNEL_ID` + `PI_TUNNEL_API_KEY` are set |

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

## Environment Key Mapping (`current -> new`)

| Capability | Current Env Key | Canonical Unified Env Key | Notes |
| --- | --- | --- | --- |
| Discord Identity | `PAK_DISCORD_TOKEN` | `DISCORD_TOKEN` | Legacy `PAK_DISCORD_TOKEN` still accepted if `DISCORD_TOKEN` is unset; conflicting values fail closed |
| PAK Guild Scope | `bot/settings.py` (`DISCORD_GUILD_ID`) | `PAK_GUILD_ID` | Required when PAK is enabled; global slash command registration is disabled |
| PAK Database | `PAK_DATABASE_URL` | `DATABASE_URL` | `PAK_DATABASE_URL` alias still accepted; forwarded to `PI_DATABASE_URL` on Render live |
| PAK CoC Auth | `PAK_COC_TOKENS` / `PAK_COC_EMAIL` / `PAK_COC_PASSWORD` | `COC_TOKENS` / `COC_EMAIL` / `COC_PASSWORD` | `PAK_COC_*` aliases still accepted |
| Macrion Jr. | `MACRION_DISCORD_BOT_TOKEN` | *(removed)* | Uses unified `DISCORD_TOKEN` |
| Macrion Jr. | `MACRION_DISCORD_GUILD_ID`, `MACRION_DISCORD_LOG_CHANNEL_ID` | `MACRION_DISCORD_GUILD_ID`, `MACRION_DISCORD_LOG_CHANNEL_ID` | Fallback `DISCORD_GUILD_ID` / `DISCORD_LOG_CHANNEL_ID` |
| Pi Bridge | `PI_DISCORD_TOKEN` | *(removed from unified host)* | Uses unified `DISCORD_TOKEN`; `PI_DISCORD_TOKEN` is only for standalone Pi Test (`python -m pi_bridge`) |
| Pi Bridge | `PI_MCP_AUTH_TOKEN`, `PI_*` | `PI_MCP_AUTH_TOKEN`, `PI_*` | Runs in-process inside `host.unified_bot` |
| Pi Tunnel (Render live) | `PI_TUNNEL_ID`, `PI_TUNNEL_API_KEY` | `PI_TUNNEL_ID`, `PI_TUNNEL_API_KEY` | `CONTROL_PLANE_TUNNEL_ID`, `CONTROL_PLANE_API_KEY`, `PI_MCP_AUTH_HEADER` |

On Render live (`RENDER=true`, non-PR), `host` automatically passes PAK's effective `PAK_DATABASE_URL` / `DATABASE_URL` to `unified` as `PI_DATABASE_URL` if no explicit `PI_DATABASE_URL` is configured, and `PostgresBridgeStore.connect()` idempotently creates `pi_bridge.state` on startup—no extra Render env keys or manual SQL steps are needed.

## Discord Intents, Permissions & Cutover Checklist

- **Required Gateway Intents (Discord Developer Portal for the unified Pi app):**
  - `MESSAGE CONTENT INTENT` (required for Pi mention/reply/question detection)
  - `SERVER MEMBERS INTENT` (required for Macrion Jr join/departure logging)
- **Required Guild Permissions:**
  - PAK slash commands & roster alerts in `PAK_GUILD_ID`
  - Macrion Jr `View Channel`, `Send Messages`, and `Embed Links` in `MACRION_DISCORD_LOG_CHANNEL_ID`
  - Pi role/channel permissions scoped per server/channel
- **Production Cutover Checklist:**
  1. Rename/brand the existing PAK Discord application as **Pi** in Discord Developer Portal and enable both `MESSAGE CONTENT INTENT` and `SERVER MEMBERS INTENT`.
  2. Ensure the bot is invited to both `PAK_GUILD_ID` and `MACRION_DISCORD_GUILD_ID` with the required permissions.
  3. Update Render environment variables to canonical `DISCORD_TOKEN`, `PAK_GUILD_ID`, `DATABASE_URL`, `COC_*`, `MACRION_DISCORD_GUILD_ID`, `MACRION_DISCORD_LOG_CHANNEL_ID`, `PI_MCP_AUTH_TOKEN`, `PI_TUNNEL_ID`, `PI_TUNNEL_API_KEY` (and remove `PI_DISCORD_TOKEN` and `MACRION_DISCORD_BOT_TOKEN`).
  4. Deploy the unified host and verify `/health` reports `bot_ready: true`, `pak_enabled: true`, `macrion_connected: true`, `pi_enabled: true`, and `pi-tunnel` connected.
  5. **Post-sync global command cleanup:** After guild-scoped slash commands are confirmed working in `PAK_GUILD_ID`, run a deliberate one-time clear of any legacy global slash commands on the retired global scope so duplicate commands do not appear in other servers.

## Render Configuration (`render.yaml`)

- **Build command:** `./scripts/render_build.sh` (installs `requirements.txt` and downloads + SHA256-verifies official `openai/tunnel-client` v0.0.22 for Linux x86_64 into `.bin/tunnel-client`)
- **Start command:** `python -m pi` (`python -m host` also preserved as a compatibility shim)
- **Health check path:** `/health`
- **Plan:** `free` (single instance)
- **Production Pi tunnel:** On Render live (`RENDER=true`, non-PR) when `PI_TUNNEL_ID` and `PI_TUNNEL_API_KEY` are set alongside `PI_MCP_AUTH_TOKEN`, `host` waits for `unified` `/pi-health` (`200`), supervises `tunnel-client` pointing at `http://127.0.0.1:18001/mcp` with static Bearer indirection, and hides raw public `/pi-mcp/*` routes (`404`).

## Adding a Fourth Bot

1. Place the bot package and its tests under `bots/<new-bot>/` (and merge any new Python dependencies into root `requirements.txt`).
2. In `host/config.py`, add an `env_builder` function (e.g. `build_<new_bot>_env`) that maps only `<PREFIX>_*` keys and sets an isolated `PORT` and `PYTHONPATH`.
3. Add a `BotSpec` entry in `HostConfig.from_env()` with `enable_env` (`ENABLE_<NEW_BOT>`, defaulting to `false`) and a unique internal loopback port (`18004`, etc.).
4. If the bot exposes HTTP routes, add a proxy route in `host/app.py` under a distinct prefix (e.g. `/<new-bot>/...`) and add unit tests in `tests/test_host.py`.
