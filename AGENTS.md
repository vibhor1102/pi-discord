# discord-bots

Private Python monorepo running multiple independent Discord bots behind one `aiohttp` host process (`python -m host`) on a single Render Free (512 MiB) web service.

## Layout

- `host/` — Process supervisor and single-`PORT` HTTP reverse proxy (`python -m host`), plus `./dev` (`host/dev.py`) for local foreground runs.
- `bots/pak/` — PAK-Originals Clash of Clans bot (`python -m bot`).
- `bots/macrion-jr/` — Macrion Jr. member join/departure logger (`python -m macrion_jr`, GPL-3.0-or-later; see `bots/macrion-jr/AGENTS.md`).
- `bots/pi/` — Isolated Pi Discord MCP bridge (`python -m pi_bridge`).
- `tests/` — Host and `./dev` offline tests.

## Key Invariants

- **Credential-scoped subprocesses:** `host` spawns each enabled bot in its own subprocess with a filtered env (`PAK_*`/legacy PAK keys -> `pak`; `MACRION_*`/legacy `DISCORD_BOT_TOKEN`, `DISCORD_GUILD_ID`, `DISCORD_LOG_CHANNEL_ID` -> `macrion-jr`; `PI_*` -> `pi`). Never share `DISCORD_TOKEN` across bots. On Render live (`RENDER=true`, non-PR), `host` forwards the effective `PAK_DATABASE_URL`/`DATABASE_URL` to `pi` as `PI_DATABASE_URL` if no explicit `PI_DATABASE_URL` is set, scoped to `pi_bridge.state` (never shared on local `./dev` or PR previews).
- **Credential-based auto-enable:** PAK defaults on; Macrion Jr and Pi auto-enable only when all of their required credentials are nonblank (`ENABLE_*=false` is an emergency opt-out; `ENABLE_*=true` with incomplete credentials fails closed).
- **Single Gateway listener:** Never run local bots with production tokens while Render is live, and keep the standalone `macrion-bot` Render service suspended when running Macrion Jr in this host.
- **Secrets:** Never commit, print, or pass `.env` values in command arguments or logs.

## Commands

```bash
# Offline test suites (shared .venv)
.venv/bin/python -m unittest discover -s tests -v
PYTHONPATH=bots/pak .venv/bin/python -m unittest discover -s bots/pak/tests -q
PYTHONPATH=bots/macrion-jr .venv/bin/python -m unittest discover -s bots/macrion-jr/tests -q
PYTHONPATH=bots/pi .venv/bin/python -m unittest bots/pi/tests/test_pi_bridge.py -q

# Local foreground run (binds 127.0.0.1:3000; starts pi-test tunnel only when Pi is enabled)
./dev --help
```
