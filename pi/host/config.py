from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import shutil
from typing import Callable, Mapping

from pi.env import REPO_ROOT, ROOT_DOTENV_PATH, load_root_dotenv

LOGGER = logging.getLogger(__name__)
DEFAULT_DOTENV_PATH = ROOT_DOTENV_PATH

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
    "RENDER",
    "IS_PULL_REQUEST",
)


def load_dotenv(path: Path = DEFAULT_DOTENV_PATH) -> None:
    """Load simple KEY=VALUE pairs from the single root .env without overriding existing env vars."""
    load_root_dotenv(path)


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
    scoped = base_subprocess_env(env, REPO_ROOT)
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


def resolve_pak_enabled(env: Mapping[str, str]) -> bool:
    return read_bool(env, "ENABLE_PAK", True)


MACRION_ENV_MAPPINGS = (
    ("MACRION_DISCORD_GUILD_ID", "DISCORD_GUILD_ID"),
    ("MACRION_DISCORD_LOG_CHANNEL_ID", "DISCORD_LOG_CHANNEL_ID"),
)


def is_test_mode(env: Mapping[str, str]) -> bool:
    return read_bool(env, "PI_TEST_MODE", False) and not is_render_live(env)


def _resolve_macrion_effective_env(env: Mapping[str, str]) -> dict[str, str]:
    if is_test_mode(env):
        resolved: dict[str, str] = {}
        g = env.get("MACRION_TEST_GUILD_ID", "").strip()
        c = env.get("MACRION_TEST_LOG_CHANNEL_ID", "").strip()
        if g:
            resolved["MACRION_TEST_GUILD_ID"] = g
        if c:
            resolved["MACRION_TEST_LOG_CHANNEL_ID"] = c
        return resolved
    resolved = {}
    for prefixed, legacy in MACRION_ENV_MAPPINGS:
        val = env.get(prefixed, "").strip() or env.get(legacy, "").strip()
        if val:
            resolved[legacy] = val
    return resolved


def has_macrion_credentials(env: Mapping[str, str]) -> bool:
    from pi.profiles import get_profile, resolve_macrion_targets

    test_mode = is_test_mode(env)
    targets = resolve_macrion_targets(get_profile(test_mode=test_mode), env, test_mode=test_mode)
    return any(t.log_channel_id is not None for t in targets)


def resolve_macrion_enabled(env: Mapping[str, str]) -> bool:
    has_creds = has_macrion_credentials(env)
    raw = env.get("ENABLE_MACRION_JR", "").strip()
    if not raw:
        return has_creds
    explicit = read_bool(env, "ENABLE_MACRION_JR", False)
    if not explicit:
        return False
    if not has_creds:
        LOGGER.error(
            "ENABLE_MACRION_JR is true, but DISCORD_GUILD_ID and DISCORD_LOG_CHANNEL_ID (or MACRION_* equivalents) are required; keeping Macrion Jr disabled."
        )
        return False
    return True


def build_macrion_env(env: Mapping[str, str], internal_port: int) -> dict[str, str]:
    scoped = base_subprocess_env(env, REPO_ROOT)
    scoped["PORT"] = str(internal_port)
    scoped.update(_resolve_macrion_effective_env(env))
    return scoped


def has_pi_credentials(env: Mapping[str, str]) -> bool:
    return bool(env.get("PI_MCP_AUTH_TOKEN", "").strip())


def resolve_pi_enabled(env: Mapping[str, str]) -> bool:
    has_creds = has_pi_credentials(env)
    raw = env.get("ENABLE_PI", "").strip()
    if not raw:
        return has_creds
    explicit = read_bool(env, "ENABLE_PI", False)
    if not explicit:
        return False
    if not has_creds:
        LOGGER.error(
            "ENABLE_PI is true, but PI_MCP_AUTH_TOKEN is required; keeping Pi disabled."
        )
        return False
    return True


def is_render_live(env: Mapping[str, str]) -> bool:
    is_render = env.get("RENDER", "").strip().lower() == "true"
    is_pr_preview = env.get("IS_PULL_REQUEST", "").strip().lower() == "true"
    return is_render and not is_pr_preview


def build_pi_env(env: Mapping[str, str], internal_port: int) -> dict[str, str]:
    scoped = base_subprocess_env(env, REPO_ROOT)
    pi_tok = env.get("PI_DISCORD_TOKEN", "").strip()
    if pi_tok:
        for prod_key in ("DISCORD_TOKEN", "PAK_DISCORD_TOKEN"):
            prod_val = env.get(prod_key, "").strip()
            if prod_val and pi_tok == prod_val:
                raise RuntimeError(f"PI_DISCORD_TOKEN must not match production {prod_key}.")
    for key, val in env.items():
        if key.startswith("PI_") and val.strip():
            scoped[key] = val
    scoped["PI_BRIDGE_HOST"] = "127.0.0.1"
    scoped["PI_BRIDGE_PORT"] = str(internal_port)
    scoped["PI_BRIDGE_COHOST"] = "false"
    if "PI_DATABASE_URL" not in scoped and is_render_live(env):
        pak_db = env.get("PAK_DATABASE_URL", "").strip() or env.get("DATABASE_URL", "").strip()
        if pak_db:
            scoped["PI_DATABASE_URL"] = pak_db
    if "PI_DATABASE_URL" not in scoped:
        scoped["PI_HOSTED_VOLATILE_STORAGE"] = "1"
    else:
        scoped.pop("PI_HOSTED_VOLATILE_STORAGE", None)
    if "PI_STATE_PATH" not in scoped:
        scoped["PI_STATE_PATH"] = str(REPO_ROOT / "data" / "pi_bridge.sqlite3")
    else:
        state_path = Path(scoped["PI_STATE_PATH"])
        if not state_path.is_absolute():
            scoped["PI_STATE_PATH"] = str(REPO_ROOT / state_path)
    return scoped


def has_pi_tunnel_credentials(env: Mapping[str, str]) -> bool:
    return all(
        bool(env.get(key, "").strip())
        for key in ("PI_TUNNEL_ID", "PI_TUNNEL_API_KEY")
    )


def resolve_tunnel_client_bin(env: Mapping[str, str] | None = None) -> str | None:
    local_bin = REPO_ROOT / ".bin" / "tunnel-client"
    if local_bin.is_file():
        return str(local_bin)
    path_arg = env.get("PATH") if env is not None else None
    return shutil.which("tunnel-client", path=path_arg) if path_arg is not None else shutil.which("tunnel-client")


def resolve_pi_tunnel_enabled(env: Mapping[str, str]) -> bool:
    if not is_render_live(env):
        return False
    if not resolve_pi_enabled(env):
        return False
    return has_pi_tunnel_credentials(env)


def build_pi_tunnel_env(env: Mapping[str, str], _internal_port: int) -> dict[str, str]:
    scoped: dict[str, str] = {}
    for key in SAFE_BASE_ENV_KEYS:
        val = env.get(key)
        if val is not None:
            scoped[key] = val

    scoped["CONTROL_PLANE_TUNNEL_ID"] = env.get("PI_TUNNEL_ID", "").strip()
    scoped["CONTROL_PLANE_API_KEY"] = env.get("PI_TUNNEL_API_KEY", "").strip()
    scoped["PI_MCP_AUTH_HEADER"] = f"Bearer {env.get('PI_MCP_AUTH_TOKEN', '').strip()}"
    scoped["MCP_EXTRA_HEADERS"] = "Authorization: env:PI_MCP_AUTH_HEADER"
    scoped["MCP_OAUTH_DISCOVERY"] = "disabled"
    scoped["HEALTH_LISTEN_ADDR"] = "127.0.0.1:0"
    scoped["OPEN_WEB_UI"] = "false"
    scoped["ALLOW_REMOTE_UI"] = "false"
    return scoped


def build_unified_env(env: Mapping[str, str], internal_port: int) -> dict[str, str]:
    from pi.unified_bot import is_safe_test_database_url, resolve_test_discord_token

    test_mode = is_test_mode(env)
    scoped = base_subprocess_env(env, REPO_ROOT)
    scoped["HOST"] = "127.0.0.1"
    scoped["PORT"] = str(internal_port)
    scoped["ENABLE_PAK"] = "true" if resolve_pak_enabled(env) else "false"
    scoped["ENABLE_MACRION_JR"] = "true" if resolve_macrion_enabled(env) else "false"
    scoped["ENABLE_PI"] = "true" if resolve_pi_enabled(env) else "false"

    if test_mode:
        scoped["PI_TEST_MODE"] = "true"
        pi_test_token = resolve_test_discord_token(env)
        scoped["PI_DISCORD_TOKEN"] = pi_test_token
        if env.get("PAK_TEST_GUILD_ID", "").strip():
            scoped["PAK_TEST_GUILD_ID"] = env["PAK_TEST_GUILD_ID"].strip()
        if env.get("PAK_TEST_DATABASE_URL", "").strip():
            scoped["PAK_TEST_DATABASE_URL"] = env["PAK_TEST_DATABASE_URL"].strip()
        db_val = env.get("DATABASE_URL", "").strip()
        if db_val and is_safe_test_database_url(db_val):
            scoped["DATABASE_URL"] = db_val
    else:
        # Canonical Discord identity (never fall back to PI_DISCORD_TOKEN or MACRION_DISCORD_BOT_TOKEN).
        for key in ("DISCORD_TOKEN", "PAK_DISCORD_TOKEN"):
            val = env.get(key, "").strip()
            if val:
                scoped[key] = val
        for key in (
            "PAK_GUILD_ID",
            "PAK_DISCORD_GUILD_ID",
            "DATABASE_URL",
            "PAK_DATABASE_URL",
        ):
            val = env.get(key, "").strip()
            if val:
                scoped[key] = val

    for key in (
        "COC_EMAIL",
        "PAK_COC_EMAIL",
        "COC_PASSWORD",
        "PAK_COC_PASSWORD",
        "COC_TOKENS",
        "PAK_COC_TOKENS",
    ):
        val = env.get(key, "").strip()
        if val:
            scoped[key] = val
    if "PAK_COC_EMAIL" in scoped and "COC_EMAIL" not in scoped:
        scoped["COC_EMAIL"] = scoped["PAK_COC_EMAIL"]
    if "PAK_COC_PASSWORD" in scoped and "COC_PASSWORD" not in scoped:
        scoped["COC_PASSWORD"] = scoped["PAK_COC_PASSWORD"]
    if "PAK_COC_TOKENS" in scoped and "COC_TOKENS" not in scoped:
        scoped["COC_TOKENS"] = scoped["PAK_COC_TOKENS"]

    scoped.update(_resolve_macrion_effective_env(env))

    pi_env = build_pi_env(env, internal_port)
    if not test_mode:
        pi_env.pop("PI_DISCORD_TOKEN", None)
    for key, val in pi_env.items():
        if key not in {"PYTHONUNBUFFERED", "PYTHONPATH", *SAFE_BASE_ENV_KEYS}:
            scoped[key] = val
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
    command: tuple[str, ...] | None = None
    ready_url: str | None = None


@dataclass(frozen=True, slots=True)
class HostConfig:
    bind_host: str = "0.0.0.0"
    port: int = 3000
    max_restarts: int = 5
    restart_window_seconds: float = 300.0
    initial_backoff_seconds: float = 2.0
    max_backoff_seconds: float = 60.0
    shutdown_timeout_seconds: float = 10.0
    pak_enabled: bool = True
    macrion_enabled: bool = False
    pi_enabled: bool = False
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

        unified_port = read_int(env, "HOST_UNIFIED_PORT", 18001)

        pak_enabled = resolve_pak_enabled(env)
        macrion_enabled = resolve_macrion_enabled(env)
        pi_enabled = resolve_pi_enabled(env)
        unified_enabled = pak_enabled or macrion_enabled or pi_enabled
        pi_tunnel_enabled = resolve_pi_tunnel_enabled(env)
        tunnel_bin = resolve_tunnel_client_bin(env) or "tunnel-client"

        bots = (
            BotSpec(
                name="unified",
                module="pi.unified_bot",
                working_dir=REPO_ROOT,
                internal_port=unified_port,
                enabled=unified_enabled,
                env_builder=build_unified_env,
            ),
            BotSpec(
                name="pi-tunnel",
                module="tunnel-client",
                working_dir=REPO_ROOT,
                internal_port=unified_port,
                enabled=pi_tunnel_enabled,
                env_builder=build_pi_tunnel_env,
                command=(
                    tunnel_bin,
                    "run",
                    "--mcp.server-url",
                    f"url=http://127.0.0.1:{unified_port}/mcp,channel=main",
                ),
                ready_url=f"http://127.0.0.1:{unified_port}/pi-health",
            ),
        )

        return cls(
            bind_host=env.get("HOST_BIND", "0.0.0.0").strip() or "0.0.0.0",
            port=read_int(env, "PORT", 3000),
            max_restarts=read_int(env, "HOST_MAX_RESTARTS", 5, minimum=0, maximum=100),
            pak_enabled=pak_enabled,
            macrion_enabled=macrion_enabled,
            pi_enabled=pi_enabled,
            restart_window_seconds=read_float(env, "HOST_RESTART_WINDOW_SECONDS", 300.0, minimum=1.0),
            initial_backoff_seconds=read_float(env, "HOST_INITIAL_BACKOFF_SECONDS", 2.0, minimum=0.05),
            max_backoff_seconds=read_float(env, "HOST_MAX_BACKOFF_SECONDS", 60.0, minimum=0.1),
            shutdown_timeout_seconds=read_float(env, "HOST_SHUTDOWN_TIMEOUT_SECONDS", 10.0, minimum=0.5),
            bots=bots,
        )
