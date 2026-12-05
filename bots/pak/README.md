# PAK-Originals Bot

Discord bot for **The Originals** (`#2LCUU9YYU`).

## Setup

1. Create a virtual environment and install dependencies:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. In the repo root, copy `.env.example` to `.env` and fill in your secrets:
   ```bash
   cp .env.example .env
   ```
   - **Required for core startup (`/weights`, `/average`, `/health`):** `DISCORD_TOKEN`
   - **Required for `/roster` watcher:** `DATABASE_URL` and **one** Clash auth option (`COC_TOKENS` preferred for local smoke testing with an existing IP-valid key, or `COC_EMAIL` + `COC_PASSWORD`)
3. *(Optional, local testing)* To override test-only settings locally without committing them or adding Render env vars, create `bot/local_settings.py` (gitignored). Supported local overrides:
   ```python
   DISCORD_GUILD_ID = 123456789012345678               # keeps slash-command sync scoped to your test server
   ROSTER_WATCH_INTERVAL_SECONDS = 15                  # optional faster poll interval for local testing
   COC_KEY_NAME = "PAK FWA Bot Local - Testing Time"   # distinct key name when using COC_EMAIL/COC_PASSWORD locally
   ```
4. Run the bot:
   ```bash
   python -m bot
   ```

## Configuration

- **Secrets only in `.env` / Render:** `DISCORD_TOKEN`, `DATABASE_URL`, and `COC_EMAIL` + `COC_PASSWORD` (or `COC_TOKENS`).
- **Platform `PORT` exception:** Render injects `PORT` dynamically at runtime so the HTTP health server binds the expected port; locally it defaults to `3000` in [bot/settings.py](bot/settings.py) with no need to set `PORT` in `.env`.
- **Non-secret settings in code:** Edit [bot/settings.py](bot/settings.py) directly for `DEFAULT_CLAN_TAG`, `DEFAULT_CLAN_NAME`, `DEFAULT_PORT`, `DISCORD_GUILD_ID`, `COC_KEY_NAME`, `COC_KEY_COUNT`, `COC_THROTTLE_LIMIT`, and `ROSTER_WATCH_INTERVAL_SECONDS`.
- **Old Render env vars you can remove** once running this branch: `BOT_RUNTIME`, `COC_KEY_NAME`, `COC_KEY_NAMES`, `COC_KEY_COUNT`, `COC_KEY_SCOPES`, `COC_THROTTLE_LIMIT`, `ROSTER_WATCH_INTERVAL_SECONDS`, and `DISCORD_GUILD_ID` *(caveat: if any of these were customized to non-default values in Render, copy those values into [bot/settings.py](bot/settings.py) before deleting them from Render)*.

## Commands

- `/weights` — Fetches current member war weights for **The Originals** (`#2LCUU9YYU`) from `fwastats.com` and categorizes players by 10k TH weight bands (`(170k, 180k]` = TH18, `(180k, 190k]` = TH19, etc.).
- `/average` — Shows FWA-wide median clan weight and TH composition (clans updated in the last 7 days) from `fwastats.com/Clans.json` alongside **The Originals**.
- `/roster` — Public read-only clan report showing **Not on the roster** and **Away** players (or `"All approved players are in the clan."`).
  - `/roster settings:True` — *(Officers only)* Private settings panel (alert channel selector, **Change clan**, **Choose players** before first setup completes, and **Turn alerts on/off**).
  - `/roster add:<player>` — *(Officers only)* Approves a player by tag (with or without `#`) or fuzzy name/tag autocomplete.
  - `/roster remove:<player>` — *(Officers only)* Removes an approved player (including away players) by tag or fuzzy name/tag autocomplete.

## Roster Watcher Setup

1. Ensure `DATABASE_URL` and official Clash of Clans API credentials (`COC_TOKENS` or `COC_EMAIL` + `COC_PASSWORD`) are set in `.env` / Render.
2. Apply [migrations/001_roster_watcher.sql](migrations/001_roster_watcher.sql) (also applied automatically on startup when `DATABASE_URL` is set).
3. Run `/roster settings:True` to pick the alert channel, set the clan tag, and click **Choose players** → **Save** to activate alerts.
4. Use `/roster` anytime to check **Not on the roster** / **Away**, and `/roster add` or `/roster remove` to update approvals.

## War Weight Crawler (`scripts/collect_weights.py`)

Local-only script (excluded from Render deployment) that automates reading all 50 war weights from a connected Android device over ADB using OpenCV template matching (`scripts/templates/gs_*.png`) and Tesseract OCR. Uses globally installed Python packages:

```bash
python3 -m pip install --user -r scripts/requirements.txt
python3 scripts/collect_weights.py --device 192.168.1.170:5555 --start 1 --end 50
```
