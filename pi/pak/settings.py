from __future__ import annotations

import os

"""Bot-owned non-secret settings.

Edit values here directly rather than maintaining non-secret environment variables.
For local-only test overrides that stay out of git, create `bot/local_settings.py`
(gitignored) with any of:
    DISCORD_GUILD_ID = 123456789012345678
    ROSTER_WATCH_INTERVAL_SECONDS = 15
    COC_KEY_NAME = "PAK FWA Bot Local - Testing Time"
"""

# Target clan for /weights and /average
DEFAULT_CLAN_TAG = "#2LCUU9YYU"
DEFAULT_CLAN_NAME = "The Originals"

# Local HTTP health-server fallback port (Render injects PORT automatically at runtime)
DEFAULT_PORT = 3000

# Discord slash-command sync scope:
# None = global sync (production); set to a test guild ID in bot/local_settings.py for local testing.
DISCORD_GUILD_ID: int | None = None

# Clash of Clans official API client settings
DEFAULT_COC_KEY_NAME = "PAK FWA Bot"
COC_KEY_NAME = DEFAULT_COC_KEY_NAME
COC_KEY_COUNT = 1
COC_THROTTLE_LIMIT = 30

# Roster watcher polling interval in seconds
ROSTER_WATCH_INTERVAL_SECONDS = 60

_LOCAL_OVERRIDES_ACTIVE = False


def _apply_local_overrides() -> None:
    global DISCORD_GUILD_ID, ROSTER_WATCH_INTERVAL_SECONDS, COC_KEY_NAME, _LOCAL_OVERRIDES_ACTIVE
    if os.getenv("RENDER", "").strip().lower() == "true":
        _LOCAL_OVERRIDES_ACTIVE = False
        return
    try:
        from . import local_settings  # type: ignore[import-not-found]
    except ImportError:
        _LOCAL_OVERRIDES_ACTIVE = False
        return

    _LOCAL_OVERRIDES_ACTIVE = True

    if hasattr(local_settings, "DISCORD_GUILD_ID"):
        guild_id = local_settings.DISCORD_GUILD_ID
        if guild_id is not None and not isinstance(guild_id, int):
            raise RuntimeError("local_settings.DISCORD_GUILD_ID must be an integer or None.")
        DISCORD_GUILD_ID = guild_id

    if hasattr(local_settings, "ROSTER_WATCH_INTERVAL_SECONDS"):
        interval = local_settings.ROSTER_WATCH_INTERVAL_SECONDS
        if not isinstance(interval, int) or interval <= 0:
            raise RuntimeError("local_settings.ROSTER_WATCH_INTERVAL_SECONDS must be a positive integer.")
        ROSTER_WATCH_INTERVAL_SECONDS = interval

    if hasattr(local_settings, "COC_KEY_NAME"):
        key_name = local_settings.COC_KEY_NAME
        if not isinstance(key_name, str) or not key_name.strip():
            raise RuntimeError("local_settings.COC_KEY_NAME must be a non-empty string.")
        COC_KEY_NAME = key_name.strip()


_apply_local_overrides()
