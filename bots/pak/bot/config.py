from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os

from . import settings

REPO_ROOT = Path(__file__).resolve().parents[1]
DOTENV_PATH = REPO_ROOT / ".env"

# Re-exported for convenience
DEFAULT_CLAN_TAG = settings.DEFAULT_CLAN_TAG
DEFAULT_CLAN_NAME = settings.DEFAULT_CLAN_NAME
DEFAULT_PORT = settings.DEFAULT_PORT


def load_dotenv(path: Path = DOTENV_PATH) -> None:
    """Load simple KEY=VALUE pairs from .env without overriding existing env vars."""
    if not path.is_file():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


def _read_csv(name: str) -> tuple[str, ...]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _read_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a valid integer.") from exc
    if value <= 0:
        raise RuntimeError(f"{name} must be a positive integer.")
    return value


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Secrets from environment variables + bot-owned settings from bot/settings.py."""

    discord_token: str
    database_url: str | None = None
    coc_email: str | None = None
    coc_password: str | None = None
    coc_tokens: tuple[str, ...] = ()
    # Platform-injected at runtime by Render; falls back to settings.DEFAULT_PORT locally.
    port: int = settings.DEFAULT_PORT
    # Code-managed non-secret settings
    discord_guild_id: int | None = settings.DISCORD_GUILD_ID
    coc_key_count: int = settings.COC_KEY_COUNT
    coc_key_names: str = settings.COC_KEY_NAME
    coc_throttle_limit: int = settings.COC_THROTTLE_LIMIT
    roster_watch_interval_seconds: int = settings.ROSTER_WATCH_INTERVAL_SECONDS

    @classmethod
    def from_env(cls) -> "AppConfig":
        load_dotenv()

        discord_token = os.getenv("DISCORD_TOKEN", "").strip()
        if not discord_token:
            raise RuntimeError("DISCORD_TOKEN environment variable is required.")

        database_url = os.getenv("DATABASE_URL", "").strip() or None
        coc_email = os.getenv("COC_EMAIL", "").strip() or None
        coc_password = os.getenv("COC_PASSWORD", "").strip() or None
        coc_tokens = _read_csv("COC_TOKENS")
        port = _read_positive_int("PORT", settings.DEFAULT_PORT)

        return cls(
            discord_token=discord_token,
            database_url=database_url,
            coc_email=coc_email,
            coc_password=coc_password,
            coc_tokens=coc_tokens,
            port=port,
            discord_guild_id=settings.DISCORD_GUILD_ID,
            coc_key_count=settings.COC_KEY_COUNT,
            coc_key_names=settings.COC_KEY_NAME,
            coc_throttle_limit=settings.COC_THROTTLE_LIMIT,
            roster_watch_interval_seconds=settings.ROSTER_WATCH_INTERVAL_SECONDS,
        )
