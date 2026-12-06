from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os

from pi.env import REPO_ROOT, ROOT_DOTENV_PATH, load_root_dotenv

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_DOTENV_PATH = ROOT_DOTENV_PATH
DEFAULT_EVENT_CONFIG_PATH = PACKAGE_DIR / "events_config.json"
DEFAULT_STATE_PATH = REPO_ROOT / "data" / "pi_bridge.sqlite3"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
HOSTED_VOLATILE_MAX_SUBSCRIPTION_TTL_MS = 15 * 60 * 1000
DEFAULT_OWNER_USER_IDS = frozenset({1230848174218940416})


def load_dotenv_if_present(path: Path | None = None) -> None:
    """Load KEY=VALUE pairs from the single root .env without overriding existing environment variables."""
    load_root_dotenv(path)


def _read_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(f"{name} must be a boolean (true/false/1/0).")


def _read_int(name: str, default: int, *, minimum: int = 1, maximum: int = 65535) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a valid integer.") from exc
    if value < minimum or value > maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}.")
    return value


def _read_int_set(name: str) -> frozenset[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return frozenset()
    values: set[int] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            values.add(int(item))
        except ValueError as exc:
            raise RuntimeError(f"{name} must contain comma-separated integer IDs.") from exc
    return frozenset(values)


@dataclass(frozen=True, slots=True)
class PiBridgeConfig:
    """Isolated configuration for the Pi Discord MCP bridge.

    Intentionally never reads PAK's DISCORD_TOKEN or DATABASE_URL.
    """

    discord_token: str
    mcp_auth_token: str
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    cohost_enabled: bool = False
    cohost_prefix: str = "/pi-mcp"
    allowed_guild_ids: frozenset[int] = field(default_factory=frozenset)
    allowed_channel_ids: frozenset[int] = field(default_factory=frozenset)
    owner_user_ids: frozenset[int] = DEFAULT_OWNER_USER_IDS
    allow_owner_dms: bool = True
    writes_enabled: bool = True
    admin_enabled: bool = False
    manageable_role_ids: frozenset[int] = field(default_factory=frozenset)
    editable_channel_ids: frozenset[int] = field(default_factory=frozenset)
    state_path: Path = DEFAULT_STATE_PATH
    database_url: str | None = None
    event_config_path: Path = DEFAULT_EVENT_CONFIG_PATH
    default_subscription_ttl_ms: int = 24 * 60 * 60 * 1000
    max_subscription_ttl_ms: int = 7 * 24 * 60 * 60 * 1000
    min_subscription_ttl_ms: int = 60 * 1000
    verification_cache_ttl_seconds: int = 3600
    secret_rotation_grace_seconds: int = 300
    allow_insecure_local_callbacks: bool = False
    volatile_max_subscription_ttl_ms: int | None = None

    def __repr__(self) -> str:
        return (
            "PiBridgeConfig("
            f"host={self.host!r}, port={self.port}, cohost_enabled={self.cohost_enabled}, "
            f"allowed_guilds={len(self.allowed_guild_ids)}, allowed_channels={len(self.allowed_channel_ids)}, "
            f"writes_enabled={self.writes_enabled}, admin_enabled={self.admin_enabled}, "
            "discord_token='***', mcp_auth_token='***')"
        )

    @classmethod
    def from_env(
        cls,
        *,
        load_dotenv: bool = True,
        discord_token_override: str | None = None,
    ) -> "PiBridgeConfig":
        if load_dotenv:
            load_dotenv_if_present()

        discord_token = (discord_token_override or os.getenv("PI_DISCORD_TOKEN", "")).strip()
        if not discord_token:
            raise RuntimeError("PI_DISCORD_TOKEN environment variable is required.")
        if discord_token_override is None:
            for prod_key in ("DISCORD_TOKEN", "PAK_DISCORD_TOKEN"):
                prod_val = os.getenv(prod_key, "").strip()
                if prod_val and prod_val == discord_token:
                    raise RuntimeError(
                        f"PI_DISCORD_TOKEN must not match production {prod_key} in standalone Pi Test mode."
                    )

        mcp_auth_token = os.getenv("PI_MCP_AUTH_TOKEN", "").strip()
        if not mcp_auth_token:
            raise RuntimeError("PI_MCP_AUTH_TOKEN environment variable is required.")

        host = os.getenv("PI_BRIDGE_HOST", DEFAULT_HOST).strip() or DEFAULT_HOST
        port = _read_int("PI_BRIDGE_PORT", DEFAULT_PORT)
        cohost_enabled = _read_bool("PI_BRIDGE_COHOST", False)
        cohost_prefix = os.getenv("PI_BRIDGE_COHOST_PREFIX", "/pi-mcp").strip() or "/pi-mcp"
        if not cohost_prefix.startswith("/"):
            cohost_prefix = f"/{cohost_prefix}"
        cohost_prefix = cohost_prefix.rstrip("/") or "/pi-mcp"

        state_raw = os.getenv("PI_STATE_PATH", "").strip()
        state_path = Path(state_raw) if state_raw else DEFAULT_STATE_PATH

        event_cfg_raw = os.getenv("PI_EVENT_CONFIG_PATH", "").strip()
        event_config_path = Path(event_cfg_raw) if event_cfg_raw else DEFAULT_EVENT_CONFIG_PATH

        database_url = os.getenv("PI_DATABASE_URL", "").strip() or None
        hosted_volatile = _read_bool("PI_HOSTED_VOLATILE_STORAGE", False) and database_url is None
        volatile_max_ttl_ms = HOSTED_VOLATILE_MAX_SUBSCRIPTION_TTL_MS if hosted_volatile else None

        owner_ids = _read_int_set("PI_OWNER_USER_IDS") or DEFAULT_OWNER_USER_IDS

        return cls(
            discord_token=discord_token,
            mcp_auth_token=mcp_auth_token,
            host=host,
            port=port,
            cohost_enabled=cohost_enabled,
            cohost_prefix=cohost_prefix,
            allowed_guild_ids=_read_int_set("PI_ALLOWED_GUILD_IDS"),
            allowed_channel_ids=_read_int_set("PI_ALLOWED_CHANNEL_IDS"),
            owner_user_ids=owner_ids,
            allow_owner_dms=_read_bool("PI_ALLOW_OWNER_DMS", True),
            writes_enabled=_read_bool("PI_WRITES_ENABLED", True),
            admin_enabled=_read_bool("PI_ADMIN_ENABLED", False),
            manageable_role_ids=_read_int_set("PI_MANAGEABLE_ROLE_IDS"),
            editable_channel_ids=_read_int_set("PI_EDITABLE_CHANNEL_IDS"),
            state_path=state_path,
            database_url=database_url,
            event_config_path=event_config_path,
            default_subscription_ttl_ms=_read_int(
                "PI_DEFAULT_SUBSCRIPTION_TTL_MS", 24 * 60 * 60 * 1000, minimum=60_000, maximum=30 * 24 * 60 * 60 * 1000
            ),
            max_subscription_ttl_ms=_read_int(
                "PI_MAX_SUBSCRIPTION_TTL_MS", 7 * 24 * 60 * 60 * 1000, minimum=60_000, maximum=90 * 24 * 60 * 60 * 1000
            ),
            min_subscription_ttl_ms=_read_int(
                "PI_MIN_SUBSCRIPTION_TTL_MS", 60 * 1000, minimum=1000, maximum=24 * 60 * 60 * 1000
            ),
            verification_cache_ttl_seconds=_read_int(
                "PI_VERIFICATION_CACHE_TTL_SECONDS", 3600, minimum=1, maximum=86400
            ),
            secret_rotation_grace_seconds=_read_int(
                "PI_SECRET_ROTATION_GRACE_SECONDS", 300, minimum=0, maximum=3600
            ),
            allow_insecure_local_callbacks=False,
            volatile_max_subscription_ttl_ms=volatile_max_ttl_ms,
        )
