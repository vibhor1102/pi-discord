# pi-discord

Private Python monorepo running unified Pi (Clash of Clans roster/PAK, Macrion Jr. membership logs, and Pi Discord MCP bridge) behind one `aiohttp` host process (`python -m pi`, with `python -m host` compatibility shim) on a single Render Free (512 MiB) web service.

## Layout

- `pi/` — Root application package (`python -m pi`):
  - `pi/host/` — Process supervisor, single-`PORT` HTTP reverse proxy, and `./dev` (`pi/host/dev.py`) for local foreground runs.
  - `pi/unified_bot.py` — Unified Discord Gateway client (`UnifiedDiscordBot`).
  - `pi/pak/` — Clash of Clans / FWA / roster watcher feature module.
  - `pi/macrion/` — Macrion Jr. member join/departure logger feature module (GPL-3.0-or-later).
  - `pi/bridge/` — Discord / MCP bridge feature module (`python -m pi.bridge` / `python -m pi --test` for isolated Pi Test).
  - `pi/env.py` — Single root `.env` loader (process environment always takes precedence; no per-feature `.env` files).
- `host/` — Thin compatibility shim preserving `python -m host` for Render dashboards.
- `tests/` — Unified offline test suite (`tests/test_host.py`, `tests/test_dev.py`, `tests/test_pi_bridge.py`, `tests/pak/`, `tests/macrion/`).

## Key Invariants

- **Single unified Gateway identity:** Production `pi.host` spawns one `unified` subprocess (`python -m pi.unified_bot`) that logs into Discord once using canonical `DISCORD_TOKEN` (legacy alias `PAK_DISCORD_TOKEN`, failing closed if both are set with different values, never falling back to `PI_DISCORD_TOKEN` or `MACRION_DISCORD_BOT_TOKEN`). PAK and Macrion Jr guild/channel IDs live in checked-in `pi/profiles.py` (`PRODUCTION_PROFILE`, global slash command registration disabled; legacy `PAK_GUILD_ID` and `MACRION_DISCORD_*` env keys are not required after cutover). On Render live (`RENDER=true`, non-PR), `pi.host` forwards `PAK_DATABASE_URL`/`DATABASE_URL` to `PI_DATABASE_URL` if unset, scoped to `pi_bridge.state` (never shared on local `./dev` or PR previews).
- **Credential-based auto-enable:** PAK defaults on (`DATABASE_URL` required); Macrion Jr auto-enables from `pi/profiles.py` (`PRODUCTION_PROFILE.macrion_targets`); Pi auto-enables when `PI_MCP_AUTH_TOKEN` is nonblank (`ENABLE_*=false` is an emergency opt-out; `ENABLE_*=true` with incomplete credentials fails closed).
- **Single Gateway listener & unified Pi Test:** Never run local bots with production tokens while Render is live, and keep any standalone `macrion-bot` or retired Pi bot service suspended. `./dev` (and `./dev --only ...`, `python -m pi --test`) runs the exact same `UnifiedDiscordBot` in `PI_TEST_MODE=true` using `PI_DISCORD_TOKEN` (rejecting any `PI_DISCORD_TOKEN` matching `DISCORD_TOKEN`/`PAK_DISCORD_TOKEN`), `pi/pak/local_settings.py` / `PAK_TEST_GUILD_ID`, verified test DB (`PAK_TEST_DATABASE_URL` or `qnrmtfjxblaqrttszuxt` / localhost), `MACRION_TEST_*` (blocking production Macrion channels), and local SQLite for Pi.
- **Secrets:** Never commit, print, or pass `.env` values in command arguments or logs.

## Commands

```bash
# Full offline test suite (shared .venv)
.venv/bin/python -m unittest discover -s tests -q

# Local foreground run (binds 127.0.0.1:3000; starts pi-test tunnel only when Pi is enabled)
./dev --help
```
