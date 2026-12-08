# Pi

A unified Discord bot for Clash of Clans FWA rosters, membership logs, and MCP-backed server assistance.

## Layout

- `pi/` — Root unified application package (`python -m pi`, with `python -m host` compatibility shim)
  - `pi/host/` — `aiohttp` reverse proxy, bounded subprocess supervisor, and `./dev` runner
  - `pi/unified_bot.py` — Single unified Discord Gateway client (`UnifiedDiscordBot`)
  - `pi/profiles.py` — Checked-in guild/channel/clan profiles and local test profile loader (`pi/local_profile.py`)
  - `pi/pak/` — Clash of Clans / FWA / roster watcher feature module
  - `pi/macrion/` — Macrion Jr. member join/departure logger feature module (GPL-3.0-or-later)
  - `pi/bridge/` — Discord / MCP bridge feature module (`python -m pi --test` / `./dev --only pi` for isolated Pi Test)
  - `pi/env.py` — Single root `.env` loader (existing process env always takes precedence)
- `host/` — Thin compatibility shim preserving `python -m host` for Render dashboards
- `tests/` — Unified offline test suite (`tests/test_host.py`, `tests/test_dev.py`, `tests/test_pi_bridge.py`, `tests/pak/`, `tests/macrion/`)

## Architecture

- **Single unified Discord Gateway client:** `pi.host` spawns one `unified` subprocess (`python -m pi.unified_bot`) that logs into Discord once using canonical `DISCORD_TOKEN` (legacy alias `PAK_DISCORD_TOKEN`, failing closed if both are set with different values and never falling back to `PI_DISCORD_TOKEN` or `MACRION_DISCORD_BOT_TOKEN`). Local testing (`./dev` or `python -m pi --test`) runs `UnifiedDiscordBot` in `PI_TEST_MODE=true` with `PI_DISCORD_TOKEN` (rejecting any collision with `DISCORD_TOKEN` / `PAK_DISCORD_TOKEN`).
- **Guild & destination scoping:** PAK slash commands and roster alerts are scoped strictly per configured guild in `pi/profiles.py` (global command sync is disabled, and `UnifiedConfig` fails closed if no PAK guild is configured when PAK is enabled). Macrion Jr logs join/leave embeds only for configured `MacrionTarget` guild/channel pairs.
- **Safe defaults & credential-based auto-enable:** PAK defaults to enabled (`ENABLE_PAK=true`, requires a configured guild and `DATABASE_URL`). When `ENABLE_MACRION_JR` is unset, Macrion Jr auto-enables when at least one `MacrionTarget` has a `log_channel_id` configured. When `ENABLE_PI` is unset, Pi auto-enables when `PI_MCP_AUTH_TOKEN` is nonblank. `ENABLE_*=false` remains an emergency opt-out, and `true` with incomplete prerequisites fails closed.
- **Pi storage & persistence:** On laptop `./dev`, Pi uses local SQLite (`data/pi_bridge.sqlite3`) for MCP Events subscriptions, verification cache, inbound rules, debounce settings, and owner DM state (no Discord message bodies). On Render live (`RENDER=true`, non-PR), `pi.host` passes PAK's effective Postgres DSN to `unified` as `PI_DATABASE_URL` if unset, and `PostgresBridgeStore.connect()` idempotently creates and uses a single `pi_bridge.state` table (never touching PAK's `public` tables). Without `PI_DATABASE_URL`, dynamic rules and subscriptions are volatile/best-effort, failing closed to the owner-only code default (`cursor: null`, no missed-event replay).
- **Pi permission & security boundary:** The bot can read only guild text channels, forums, and verified-accessible threads its Discord role can see and read (`View Channel` + `Read Message History`), and send/reply where it has `Send Messages` / `Send Messages in Threads`. Private threads require explicit membership or `Manage Threads`, DMs require `PI_ALLOW_OWNER_DMS` + owner allowlist (verified against the active bot user ID), and mass mentions are blocked. Optional `PI_ALLOWED_GUILD_IDS` / `PI_ALLOWED_CHANNEL_IDS` / `PI_WRITES_ENABLED=false` further narrow access if set.
- **512 MiB Free tier:** `pi.host` uses only `aiohttp` (no `discord.py` in the supervisor process), and `pi.unified_bot` runs one `discord.py` Gateway connection instead of three.

## Single-PORT Routing

| Public Route | Target | Notes |
| --- | --- | --- |
| `GET /` | `unified` `/` | Unified bot status JSON |
| `GET /health` | `pi.host` + `unified` `/health` | Render health check; preserves health fields + adds `bots` status map |
| `GET /healthz`, `GET /macrion/healthz` | `unified` `/healthz` | Preserves Macrion Jr readiness (`200` ready / `503` starting or disabled) |
| `GET/POST /pi-mcp/mcp`, `GET /pi-mcp/health` | `unified` `/mcp`, `/pi-health` (or `404` when `pi-tunnel` active) | Preserves Pi Bearer auth locally; hidden (`404`) on Render live when `PI_TUNNEL_ID` + `PI_TUNNEL_API_KEY` are set |

## Local Setup & Testing

Install shared dependencies once:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Run the unified offline test suite:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Copy `.env.example` to `.env` (and optionally `pi/local_profile.example.py` to `pi/local_profile.py`) to configure local tokens and test server IDs. Never run local bots with production tokens while Render is live.

Launch the combined host locally in one foreground command (reads root `.env`, binds `127.0.0.1:3000`, and starts the `pi-test` tunnel only when Pi is enabled):

```bash
# One-time local tunnel setup (when testing Pi via MCP tunnel):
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

Alternatively, run the host directly:

```bash
.venv/bin/python -m pi
```

## Discord Intents & Permissions

- **Required Gateway Intents (Discord Developer Portal):**
  - `MESSAGE CONTENT INTENT` (required for Pi mention/reply/question detection)
  - `SERVER MEMBERS INTENT` (required for Macrion Jr join/departure logging)
- **Required Guild Permissions:**
  - PAK slash commands & roster alerts in configured PAK guilds
  - Macrion Jr `View Channel`, `Send Messages`, and `Embed Links` in configured log channels
  - Pi role/channel permissions scoped per server/channel

## Render Configuration (`render.yaml`)

- **Build command:** `./scripts/render_build.sh` (installs `requirements.txt` and downloads + SHA256-verifies official `openai/tunnel-client` v0.0.22 for Linux x86_64 into `.bin/tunnel-client`)
- **Start command:** `python -m pi` (`python -m host` also preserved as a compatibility shim)
- **Health check path:** `/health`
- **Plan:** `free` (single instance)
- **Production Pi tunnel:** On Render live (`RENDER=true`, non-PR) when `PI_TUNNEL_ID` and `PI_TUNNEL_API_KEY` are set alongside `PI_MCP_AUTH_TOKEN`, `pi.host` waits for `unified` `/pi-health` (`200`), supervises `tunnel-client` pointing at `http://127.0.0.1:18001/mcp` with static Bearer indirection, and hides raw public `/pi-mcp/*` routes (`404`).

## License

This repository is licensed under the GNU General Public License v3.0 or later (`GPL-3.0-or-later`). See [LICENSE](LICENSE).
