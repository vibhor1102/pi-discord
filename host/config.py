from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Callable, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DOTENV_PATH = REPO_ROOT / ".env"

SAFE_BASE_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "WINDIR",
)


def load_dotenv(path: Path = DEFAULT_DOTENV_PATH) -> None:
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


def read_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(f"{name} must be a boolean (true/false/1/0).")


def read_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int = 1,
    maximum: int = 65535,
) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a valid integer.") from exc
    if value < minimum or value > maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}.")
    return value


def read_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    *,
    minimum: float = 0.0,
) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a valid number.") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be >= {minimum}.")
    return value


def base_subprocess_env(env: Mapping[str, str], pythonpath: Path) -> dict[str, str]:
    scoped: dict[str, str] = {"PYTHONUNBUFFERED": "1", "PYTHONPATH": str(pythonpath)}
    for key in SAFE_BASE_ENV_KEYS:
        val = env.get(key)
        if val is not None:
            scoped[key] = val
    return scoped


def build_pak_env(env: Mapping[str, str], internal_port: int) -> dict[str, str]:
    scoped = base_subprocess_env(env, REPO_ROOT / "bots" / "pak")
    scoped["PORT"] = str(internal_port)
    mappings = (
        ("PAK_DISCORD_TOKEN", "DISCORD_TOKEN"),
        ("PAK_DATABASE_URL", "DATABASE_URL"),
        ("PAK_COC_TOKENS", "COC_TOKENS"),
        ("PAK_COC_EMAIL", "COC_EMAIL"),
        ("PAK_COC_PASSWORD", "COC_PASSWORD"),
    )
    for prefixed, target in mappings:
        val = env.get(prefixed, "").strip() or env.get(target, "").strip()
        if val:
            scoped[target] = val
    return scoped


def build_macrion_env(env: Mapping[str, str], internal_port: int) -> dict[str, str]:
    scoped = base_subprocess_env(env, REPO_ROOT / "bots" / "macrion-jr")
    scoped["PORT"] = str(internal_port)
    mappings = (
        ("MACRION_DISCORD_BOT_TOKEN", "DISCORD_BOT_TOKEN"),
        ("MACRION_DISCORD_GUILD_ID", "DISCORD_GUILD_ID"),
        ("MACRION_DISCORD_LOG_CHANNEL_ID", "DISCORD_LOG_CHANNEL_ID"),
    )
    for prefixed, target in mappings:
        val = env.get(prefixed, "").strip()
        if val:
            scoped[target] = val
    return scoped


def build_pi_env(env: Mapping[str, str], internal_port: int) -> dict[str, str]:
    scoped = base_subprocess_env(env, REPO_ROOT / "bots" / "pi")
    for key, val in env.items():
        if key.startswith("PI_") and val.strip():
            scoped[key] = val
    scoped["PI_BRIDGE_HOST"] = "127.0.0.1"
    scoped["PI_BRIDGE_PORT"] = str(internal_port)
    scoped["PI_BRIDGE_COHOST"] = "false"
    if "PI_STATE_PATH" not in scoped:
        scoped["PI_STATE_PATH"] = str(REPO_ROOT / "data" / "pi_bridge.sqlite3")
    else:
        state_path = Path(scoped["PI_STATE_PATH"])
        if not state_path.is_absolute():
            scoped["PI_STATE_PATH"] = str(REPO_ROOT / state_path)
    return scoped


EnvBuilder = Callable[[Mapping[str, str], int], dict[str, str]]


@dataclass(frozen=True, slots=True)
class BotSpec:
    name: str
    module: str
    working_dir: Path
    internal_port: int
    enabled: bool
    env_builder: EnvBuilder = field(repr=False)


@dataclass(frozen=True, slots=True)
class HostConfig:
    bind_host: str = "0.0.0.0"
    port: int = 3000
    max_restarts: int = 5
    restart_window_seconds: float = 300.0
    initial_backoff_seconds: float = 2.0
    max_backoff_seconds: float = 60.0
    shutdown_timeout_seconds: float = 10.0
    bots: tuple[BotSpec, ...] = ()

    def get_bot(self, name: str) -> BotSpec | None:
        for bot in self.bots:
            if bot.name == name:
                return bot
        return None

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        load_env_file: bool = True,
    ) -> "HostConfig":
        if env is None:
            if load_env_file:
                load_dotenv()
            env = os.environ

        pak_port = read_int(env, "HOST_PAK_PORT", 18001)
        macrion_port = read_int(env, "HOST_MACRION_PORT", 18002)
        pi_port = read_int(env, "HOST_PI_PORT", 18003)

        bots = (
            BotSpec(
                name="pak",
                module="bot",
                working_dir=REPO_ROOT / "bots" / "pak",
                internal_port=pak_port,
                enabled=read_bool(env, "ENABLE_PAK", True),
                env_builder=build_pak_env,
            ),
            BotSpec(
                name="macrion-jr",
                module="macrion_jr",
                working_dir=REPO_ROOT / "bots" / "macrion-jr",
                internal_port=macrion_port,
                enabled=read_bool(env, "ENABLE_MACRION_JR", False),
                env_builder=build_macrion_env,
            ),
            BotSpec(
                name="pi",
                module="pi_bridge",
                working_dir=REPO_ROOT / "bots" / "pi",
                internal_port=pi_port,
                enabled=read_bool(env, "ENABLE_PI", False),
                env_builder=build_pi_env,
            ),
        )

        return cls(
            bind_host=env.get("HOST_BIND", "0.0.0.0").strip() or "0.0.0.0",
            port=read_int(env, "PORT", 3000),
            max_restarts=read_int(env, "HOST_MAX_RESTARTS", 5, minimum=0, maximum=100),
            restart_window_seconds=read_float(env, "HOST_RESTART_WINDOW_SECONDS", 300.0, minimum=1.0),
            initial_backoff_seconds=read_float(env, "HOST_INITIAL_BACKOFF_SECONDS", 2.0, minimum=0.05),
            max_backoff_seconds=read_float(env, "HOST_MAX_BACKOFF_SECONDS", 60.0, minimum=0.1),
            shutdown_timeout_seconds=read_float(env, "HOST_SHUTDOWN_TIMEOUT_SECONDS", 10.0, minimum=0.5),
            bots=bots,
        )
