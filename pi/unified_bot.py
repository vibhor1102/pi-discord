from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any

from urllib.parse import urlparse

from aiohttp import web
import discord
from discord.ext import commands

from pi.env import load_root_dotenv
from pi.profiles import (
    BotProfile,
    MacrionTarget,
    PakClanProfile,
    PakGuildProfile,
    get_profile,
    resolve_macrion_targets,
    resolve_pak_clans,
    resolve_pak_guilds,
    resolve_pak_management_guild_id,
)
from pi.pak import settings as pak_settings
from pi.pak.coc_service import CocService
from pi.pak.commands.average import build_average_command
from pi.pak.commands.giveaway import build_giveaway_command
from pi.pak.commands.roster import build_roster_command
from pi.pak.commands.weights import build_weights_command
from pi.pak.config import AppConfig as PakAppConfig
from pi.pak.database import Database
from pi.pak.fwastats import FwaStatsClient
from pi.pak.giveaway_service import GiveawayJoinButton, GiveawayLeaveButton, GiveawayService
from pi.pak.giveaway_store import GiveawayStore
from pi.pak.roster_watcher import RosterWatcherService
from pi.macrion.bot import REQUIRED_PERMISSIONS as MACRION_REQUIRED_PERMISSIONS, membership_embed
from pi.bridge.coc_tools import register_coc_tools
from pi.bridge.config import PiBridgeConfig
from pi.bridge.discord_client import PiBridgeController
from pi.bridge.mcp_server import PiMcpServer
from pi.bridge.runtime import build_store as build_pi_store
from pi.bridge.webhook import WebhookDeliveryClient

LOGGER = logging.getLogger("pi.unified_bot")
TEST_SUPABASE_PROJECT_REF = "qnrmtfjxblaqrttszuxt"
PAK_GLOBAL_RECONCILE_NAMES = frozenset({"average", "roster", "weights"})


def is_safe_test_database_url(dsn: str) -> bool:
    """Return True only if DSN clearly targets localhost or the known testing Supabase ref."""
    text = (dsn or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    user = (parsed.username or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    return TEST_SUPABASE_PROJECT_REF in host or TEST_SUPABASE_PROJECT_REF in user


def resolve_test_discord_token(env: Mapping[str, str]) -> str:
    """Resolve PI_DISCORD_TOKEN for Pi Test mode; never fall back to or collide with prod tokens."""
    token = (env.get("PI_DISCORD_TOKEN") or "").strip()
    if not token:
        raise UnifiedConfigError("PI_DISCORD_TOKEN is required in Pi Test mode.")
    for prod_key in ("DISCORD_TOKEN", "PAK_DISCORD_TOKEN"):
        prod_val = (env.get(prod_key) or "").strip()
        if prod_val and prod_val == token:
            raise UnifiedConfigError(
                f"PI_DISCORD_TOKEN must not match production {prod_key} in Pi Test mode."
            )
    return token


class UnifiedConfigError(RuntimeError):
    """Raised when unified bot configuration is missing or ambiguous."""


def _is_truthy(raw: str | None, *, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    raise UnifiedConfigError(f"Invalid boolean value: {raw!r}")


def _parse_optional_int(raw: str | None, name: str) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    if not text.isdigit() or int(text) <= 0:
        raise UnifiedConfigError(f"{name} must be a positive integer.")
    return int(text)


def resolve_unified_discord_token(env: Mapping[str, str]) -> str:
    """Resolve canonical DISCORD_TOKEN (or legacy PAK_DISCORD_TOKEN); fail closed on conflict or fallback."""
    primary = (env.get("DISCORD_TOKEN") or "").strip()
    legacy_pak = (env.get("PAK_DISCORD_TOKEN") or "").strip()
    if primary and legacy_pak and primary != legacy_pak:
        raise UnifiedConfigError(
            "Both DISCORD_TOKEN and PAK_DISCORD_TOKEN are set with different values; resolve the conflict."
        )
    token = primary or legacy_pak
    if not token:
        raise UnifiedConfigError(
            "DISCORD_TOKEN (or PAK_DISCORD_TOKEN) is required; PI_DISCORD_TOKEN and MACRION_DISCORD_BOT_TOKEN are not used as fallback."
        )
    return token


def _resolve_pak_guild_id(env: Mapping[str, str], *, test_mode: bool = False) -> int | None:
    keys = ("PAK_TEST_GUILD_ID",) if test_mode else ("PAK_GUILD_ID", "PAK_DISCORD_GUILD_ID")
    for key in keys:
        raw = (env.get(key) or "").strip()
        if raw:
            return _parse_optional_int(raw, key)
    settings_gid = getattr(pak_settings, "DISCORD_GUILD_ID", None)
    if isinstance(settings_gid, int) and settings_gid > 0:
        return settings_gid
    return None


@dataclass(frozen=True, slots=True)
class UnifiedConfig:
    discord_token: str
    host: str
    port: int
    pak_enabled: bool
    pak_guilds: tuple[PakGuildProfile, ...]
    database_url: str | None
    coc_email: str | None
    coc_password: str | None
    coc_tokens: tuple[str, ...]
    macrion_enabled: bool
    macrion_targets: tuple[MacrionTarget, ...]
    pi_enabled: bool
    pak_management_guild_id: int | None = None
    pak_clans: tuple[PakClanProfile, ...] = ()
    owner_user_ids: frozenset[int] = frozenset({1230848174218940416})
    test_mode: bool = False
    coc_key_name: str = pak_settings.DEFAULT_COC_KEY_NAME

    @property
    def pak_guild_ids(self) -> frozenset[int]:
        return frozenset(g.guild_id for g in self.pak_guilds)

    @property
    def active_macrion_targets(self) -> tuple[MacrionTarget, ...]:
        return tuple(t for t in self.macrion_targets if t.log_channel_id is not None)

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        profile_override: BotProfile | None = None,
    ) -> "UnifiedConfig":
        source = os.environ if env is None else env
        test_mode = _is_truthy(source.get("PI_TEST_MODE"), default=False)
        if test_mode and (source.get("RENDER") or "").strip().lower() == "true":
            raise UnifiedConfigError("PI_TEST_MODE cannot be enabled on Render.")

        profile = profile_override if profile_override is not None else get_profile(test_mode=test_mode)

        discord_token = (
            resolve_test_discord_token(source)
            if test_mode
            else resolve_unified_discord_token(source)
        )

        pak_flag = source.get("ENABLE_PAK")
        pak_explicit = pak_flag is not None and bool(pak_flag.strip())
        pak_enabled = _is_truthy(pak_flag, default=True)
        try:
            pak_guilds = resolve_pak_guilds(profile, source, test_mode=test_mode)
            pak_management_guild_id = resolve_pak_management_guild_id(
                profile, source, pak_guilds=pak_guilds, test_mode=test_mode
            )
            pak_clans = resolve_pak_clans(profile, test_mode=test_mode)
        except RuntimeError as exc:
            raise UnifiedConfigError(str(exc)) from exc

        if test_mode:
            explicit_test_db = (source.get("PAK_TEST_DATABASE_URL") or "").strip()
            candidate_db = (source.get("DATABASE_URL") or "").strip()
            if explicit_test_db:
                database_url: str | None = explicit_test_db
            elif candidate_db and is_safe_test_database_url(candidate_db):
                database_url = candidate_db
            else:
                database_url = None
            if pak_enabled and (not pak_guilds or database_url is None):
                reason = (
                    "PAK_TEST_GUILD_ID (or pi/pak/local_settings.py DISCORD_GUILD_ID) and "
                    "PAK_TEST_DATABASE_URL (or a localhost / qnrmtfjxblaqrttszuxt test DATABASE_URL) "
                    "are required for PAK in Pi Test mode."
                )
                if pak_explicit:
                    raise UnifiedConfigError(reason)
                LOGGER.warning("Disabling PAK roster portion in Pi Test mode: %s", reason)
                pak_enabled = False
                database_url = None
        else:
            if pak_enabled and not pak_guilds:
                raise UnifiedConfigError(
                    "At least one PAK guild must be configured in pi/profiles.py (or PAK_GUILD_ID); global command registration is disabled."
                )
            database_url = (source.get("DATABASE_URL") or source.get("PAK_DATABASE_URL") or "").strip() or None
            if pak_enabled and not database_url:
                raise UnifiedConfigError("DATABASE_URL (or PAK_DATABASE_URL) is required when PAK is enabled.")

        coc_email = (source.get("COC_EMAIL") or "").strip() or None
        coc_password = (source.get("COC_PASSWORD") or "").strip() or None
        coc_tokens = tuple(
            t.strip() for t in (source.get("COC_TOKENS") or "").split(",") if t.strip()
        )
        coc_key_name = (
            pak_settings.COC_KEY_NAME
            if getattr(pak_settings, "_LOCAL_OVERRIDES_ACTIVE", False)
            else profile.coc_key_name
        )

        try:
            macrion_targets = resolve_macrion_targets(profile, source, test_mode=test_mode)
        except RuntimeError as exc:
            raise UnifiedConfigError(str(exc)) from exc
        active_macrion = tuple(t for t in macrion_targets if t.log_channel_id is not None)
        macrion_flag = source.get("ENABLE_MACRION_JR")
        if macrion_flag is not None and macrion_flag.strip():
            macrion_enabled = _is_truthy(macrion_flag)
        else:
            macrion_enabled = bool(active_macrion)

        if macrion_enabled and not active_macrion:
            req_msg = (
                "MACRION_TEST_GUILD_ID and MACRION_TEST_LOG_CHANNEL_ID are required when Macrion Jr is enabled in Pi Test mode."
                if test_mode
                else "At least one MacrionTarget with a non-None log_channel_id is required when Macrion Jr is enabled."
            )
            raise UnifiedConfigError(req_msg)

        pi_flag = source.get("ENABLE_PI")
        pi_has_creds = bool((source.get("PI_MCP_AUTH_TOKEN") or "").strip())
        if pi_flag is not None and pi_flag.strip():
            pi_enabled = _is_truthy(pi_flag)
        else:
            pi_enabled = pi_has_creds

        if not (pak_enabled or macrion_enabled or pi_enabled):
            raise UnifiedConfigError("At least one capability (PAK, Macrion Jr, or Pi) must be enabled.")

        host = (source.get("HOST") or "127.0.0.1").strip() or "127.0.0.1"
        port = _parse_optional_int(source.get("PORT"), "PORT") or 8080

        return cls(
            discord_token=discord_token,
            host=host,
            port=port,
            pak_enabled=pak_enabled,
            pak_guilds=pak_guilds,
            pak_management_guild_id=pak_management_guild_id,
            pak_clans=pak_clans,
            database_url=database_url,
            coc_email=coc_email,
            coc_password=coc_password,
            coc_tokens=coc_tokens,
            macrion_enabled=macrion_enabled,
            macrion_targets=macrion_targets,
            pi_enabled=pi_enabled,
            owner_user_ids=profile.pi.owner_user_ids,
            test_mode=test_mode,
            coc_key_name=coc_key_name,
        )


class _ScopedRosterStore:
    """Wrap PAK Database so roster_watcher only polls the authoritative PAK management guild."""

    def __init__(
        self,
        db: Database,
        allowed_guild_ids: frozenset[int],
        management_guild_id: int | None = None,
    ) -> None:
        self._db = db
        self._allowed_guild_ids = allowed_guild_ids
        self._management_guild_id = management_guild_id

    async def list_enabled_configs(self) -> list[Any]:
        configs = await self._db.list_enabled_configs()
        if self._management_guild_id is not None:
            return [cfg for cfg in configs if cfg.guild_id == self._management_guild_id]
        return [cfg for cfg in configs if cfg.guild_id in self._allowed_guild_ids]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)


def build_unified_intents(config: UnifiedConfig) -> discord.Intents:
    intents = discord.Intents.default()
    if config.pi_enabled:
        intents.message_content = True
    if config.macrion_enabled:
        intents.guilds = True
        intents.members = True
    return intents


class UnifiedDiscordBot(commands.Bot):
    """Single Discord Gateway bot hosting PAK, Macrion Jr, and Pi capabilities."""

    def __init__(self, config: UnifiedConfig) -> None:
        super().__init__(
            command_prefix="!",
            intents=build_unified_intents(config),
            allowed_mentions=discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=True,
                replied_user=True,
            ),
        )
        self.config = config
        self.start_monotonic = time.monotonic()
        self.bot_ready = False

        # PAK state
        self.pak_config: PakAppConfig | None = None
        self.db: Database | None = None
        self.fwastats: FwaStatsClient | None = None
        self.coc_service: CocService | None = None
        self.roster_watcher: RosterWatcherService | None = None
        self.roster_watcher_task: asyncio.Task[None] | None = None
        self.giveaway_store: GiveawayStore | None = None
        self.giveaway_service: GiveawayService | None = None
        self.giveaway_task: asyncio.Task[None] | None = None
        if config.pak_enabled:
            assert config.database_url is not None
            assert config.pak_guilds
            self._pak_guilds_by_id = {g.guild_id: g for g in config.pak_guilds}
            watch_interval = min(g.roster_watch_interval_seconds for g in config.pak_guilds)
            self.pak_config = PakAppConfig(
                discord_token=config.discord_token,
                database_url=config.database_url,
                coc_email=config.coc_email,
                coc_password=config.coc_password,
                coc_tokens=config.coc_tokens,
                port=config.port,
                discord_guild_id=config.pak_guilds[0].guild_id,
                coc_key_names=config.coc_key_name,
                roster_watch_interval_seconds=watch_interval,
            )
            self.db = Database(config.database_url)
            self.fwastats = FwaStatsClient()
            self.coc_service = CocService(self.pak_config)
            self.roster_watcher = RosterWatcherService(
                store=_ScopedRosterStore(
                    self.db,
                    config.pak_guild_ids,
                    management_guild_id=config.pak_management_guild_id,
                ),
                coc_service=self.coc_service,
                send_alert=self._send_roster_alert,
                interval_seconds=watch_interval,
            )
            self.giveaway_store = GiveawayStore(self.db)
            self.giveaway_service = GiveawayService(self, self.giveaway_store)
        else:
            self._pak_guilds_by_id = {}

        # Macrion Jr state
        self.macrion_destinations: dict[int, discord.TextChannel] = {}
        self.macrion_connected = False

        # Pi state
        self.pi_config: PiBridgeConfig | None = None
        self.pi_store: Any = None
        self.pi_webhook_client: WebhookDeliveryClient | None = None
        self.pi_mcp_server: PiMcpServer | None = None
        self.pi_controller: PiBridgeController | None = None
        if config.pi_enabled:
            pi_config = PiBridgeConfig.from_env(
                load_dotenv=False,
                discord_token_override=config.discord_token,
            )
            pi_store = build_pi_store(pi_config)
            pi_webhook = WebhookDeliveryClient(
                allow_insecure_local=pi_config.allow_insecure_local_callbacks,
            )
            self.pi_config = pi_config
            self.pi_store = pi_store
            self.pi_webhook_client = pi_webhook
            self.pi_mcp_server = PiMcpServer(
                pi_config,
                pi_store,
                pi_webhook,
                discord_ready_fn=lambda: self.bot_ready,
            )
            self.pi_controller = PiBridgeController(self, pi_config, self.pi_mcp_server)
            if self.coc_service is None and (
                (config.coc_email and config.coc_password) or config.coc_tokens
            ):
                self.coc_service = CocService(
                    PakAppConfig(
                        discord_token=config.discord_token,
                        coc_email=config.coc_email,
                        coc_password=config.coc_password,
                        coc_tokens=config.coc_tokens,
                        port=config.port,
                        coc_key_names=config.coc_key_name,
                    )
                )
            register_coc_tools(
                self.pi_mcp_server,
                coc_service=self.coc_service,
                get_default_clans=self.get_pak_clans,
            )

    def get_pak_guild_profile(self, guild_id: int) -> PakGuildProfile | None:
        return self._pak_guilds_by_id.get(guild_id)

    def get_pak_management_guild_id(self) -> int | None:
        if self.config.pak_management_guild_id is not None:
            return self.config.pak_management_guild_id
        return self.config.pak_guilds[0].guild_id if self.config.pak_guilds else None

    def get_pak_clans(self) -> tuple[PakClanProfile, ...]:
        return self.config.pak_clans

    def get_owner_user_ids(self) -> frozenset[int]:
        if self.pi_config is not None and self.pi_config.owner_user_ids:
            return self.config.owner_user_ids | self.pi_config.owner_user_ids
        return self.config.owner_user_ids

    async def _send_roster_alert(self, channel_id: int, content: str) -> None:
        channel = self.get_channel(channel_id)
        if channel is None:
            channel = await self.fetch_channel(channel_id)
        guild = getattr(channel, "guild", None)
        if guild is None or guild.id not in self.config.pak_guild_ids:
            LOGGER.warning("Blocked roster alert outside configured PAK guilds.")
            return
        if isinstance(channel, discord.abc.Messageable):
            await channel.send(content)

    async def _reconcile_stale_global_pak_commands(self, verified_names: set[str]) -> None:
        """Delete only stale global PAK slash commands verified registered per-guild."""
        try:
            global_commands = await self.tree.fetch_commands()
        except discord.DiscordException as exc:
            LOGGER.warning(
                "Global slash command reconciliation skipped: failed to fetch global commands (%s).",
                exc,
            )
            return

        matches = [
            cmd
            for cmd in global_commands
            if getattr(cmd, "guild_id", None) is None
            and getattr(cmd, "type", discord.AppCommandType.chat_input) == discord.AppCommandType.chat_input
            and cmd.name in verified_names
        ]
        if not matches:
            LOGGER.info(
                "Global slash command reconciliation: checked %d global command(s), no matches for %s.",
                len(global_commands),
                sorted(verified_names),
            )
            return

        deleted = 0
        for cmd in matches:
            try:
                await cmd.delete()
                deleted += 1
            except discord.DiscordException as exc:
                LOGGER.warning(
                    "Failed to delete stale global slash command %r (id=%s): %s",
                    cmd.name,
                    getattr(cmd, "id", None),
                    exc,
                )

        remaining = len(matches) - deleted
        LOGGER.info(
            "Global slash command reconciliation: matched=%d deleted=%d remaining=%d.",
            len(matches),
            deleted,
            remaining,
        )

    async def setup_hook(self) -> None:
        if self.config.pak_enabled:
            assert self.db is not None
            assert self.config.pak_guilds
            await self.db.connect()
            mgmt_gid = self.get_pak_management_guild_id()
            if mgmt_gid is not None and self.db.connected:
                report = await self.db.migrate_legacy_roster_data(
                    mgmt_gid,
                    [c.clan_tag for c in self.config.pak_clans],
                )
                if report.has_conflicts:
                    for conflict in report.conflicts:
                        LOGGER.error("Roster migration conflict: %s", conflict.reason)
            self.add_dynamic_items(GiveawayJoinButton, GiveawayLeaveButton)
            self.tree.add_command(build_weights_command())
            self.tree.add_command(build_average_command())
            self.tree.add_command(build_roster_command())
            giveaway_guild_id = self.get_pak_management_guild_id()
            verified_per_guild: list[set[str]] = []
            for pak_guild in self.config.pak_guilds:
                guild_obj = discord.Object(id=pak_guild.guild_id)
                self.tree.copy_global_to(guild=guild_obj)
                if giveaway_guild_id is not None and pak_guild.guild_id == giveaway_guild_id:
                    self.tree.add_command(build_giveaway_command(), guild=guild_obj, override=True)
                synced = await self.tree.sync(guild=guild_obj)
                synced_names = {
                    cmd.name
                    for cmd in synced
                    if getattr(cmd, "type", discord.AppCommandType.chat_input)
                    == discord.AppCommandType.chat_input
                }
                verified_per_guild.append(synced_names)
                LOGGER.info("Synced %s slash commands to PAK guild %s.", len(synced), pak_guild.guild_id)

            if not self.config.test_mode and verified_per_guild:
                verified_names = set.intersection(*verified_per_guild) & PAK_GLOBAL_RECONCILE_NAMES
                if verified_names:
                    await self._reconcile_stale_global_pak_commands(verified_names)
                else:
                    LOGGER.info(
                        "Global slash command reconciliation skipped: no verified per-guild PAK commands."
                    )

        if self.pi_store is not None:
            await self.pi_store.connect()

    async def on_ready(self) -> None:
        self.bot_ready = True
        LOGGER.info("Unified bot connected as %s (%s).", self.user, getattr(self.user, "id", None))

        if self.config.pak_enabled and self.roster_watcher is not None and self.roster_watcher_task is None:
            self.roster_watcher_task = asyncio.create_task(
                self.roster_watcher.run_forever(),
                name="pak-roster-watcher",
            )
        if self.config.pak_enabled and self.giveaway_service is not None and (
            self.giveaway_task is None or self.giveaway_task.done()
        ):
            self.giveaway_task = asyncio.create_task(
                self.giveaway_service.run_forever(),
                name="pak-giveaways",
            )

        if self.config.macrion_enabled:
            self.macrion_destinations.clear()
            self.macrion_connected = False
            for target in self.config.macrion_targets:
                if target.log_channel_id is None:
                    LOGGER.info(
                        "Macrion Jr logger for guild %s is safely inactive (log_channel_id not configured).",
                        target.guild_id,
                    )
                    continue
                guild = self.get_guild(target.guild_id)
                channel = guild.get_channel(target.log_channel_id) if guild is not None else None
                member = guild.me if guild is not None else None
                if not isinstance(channel, discord.TextChannel) or member is None:
                    LOGGER.error("Macrion Jr configured guild/channel (%s/%s) is unavailable.", target.guild_id, target.log_channel_id)
                    continue
                perms = channel.permissions_for(member)
                if not all(getattr(perms, name, False) for name in MACRION_REQUIRED_PERMISSIONS):
                    LOGGER.error("Macrion Jr log channel %s requires View Channel, Send Messages, and Embed Links.", target.log_channel_id)
                    continue
                self.macrion_destinations[target.guild_id] = channel
            self.macrion_connected = bool(self.macrion_destinations)
            if self.macrion_connected:
                LOGGER.info("Macrion Jr membership logger connected for %d guild(s).", len(self.macrion_destinations))

    async def on_disconnect(self) -> None:
        self.bot_ready = False
        self.macrion_connected = False

    async def on_resumed(self) -> None:
        self.bot_ready = True
        if self.config.macrion_enabled and self.macrion_destinations:
            self.macrion_connected = True

    async def on_member_join(self, member: discord.Member) -> None:
        if self.config.macrion_enabled and member.guild.id in self.macrion_destinations:
            await self._record_membership(member.guild.id, member, joined=True)

    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        if self.config.macrion_enabled and payload.guild_id in self.macrion_destinations:
            await self._record_membership(payload.guild_id, payload.user, joined=False)

    async def _record_membership(self, guild_id: int, user: Any, *, joined: bool) -> None:
        destination = self.macrion_destinations.get(guild_id)
        if destination is None:
            LOGGER.error("Macrion Jr membership event could not be delivered: destination unavailable for guild %s.", guild_id)
            return
        try:
            await destination.send(
                embed=membership_embed(user, joined=joined, observed_at=datetime.now(timezone.utc)),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            LOGGER.exception("Failed to send Macrion Jr membership log embed.")

    async def on_message(self, message: discord.Message) -> None:
        if self.pi_controller is not None:
            await self.pi_controller.handle_on_message(message)
        await self.process_commands(message)

    async def close(self) -> None:
        self.bot_ready = False
        self.macrion_connected = False
        if self.roster_watcher_task is not None:
            self.roster_watcher_task.cancel()
            try:
                await self.roster_watcher_task
            except asyncio.CancelledError:
                pass
            self.roster_watcher_task = None
        if self.giveaway_task is not None:
            self.giveaway_task.cancel()
            try:
                await self.giveaway_task
            except asyncio.CancelledError:
                pass
            self.giveaway_task = None
        if self.pi_webhook_client is not None:
            await self.pi_webhook_client.close()
        if self.pi_store is not None:
            await self.pi_store.close()
        if self.fwastats is not None:
            close_fwastats = getattr(self.fwastats, "close", None)
            if callable(close_fwastats):
                await close_fwastats()
        if self.coc_service is not None:
            await self.coc_service.close()
        if self.db is not None:
            await self.db.close()
        await super().close()


def create_unified_web_app(bot: UnifiedDiscordBot) -> web.Application:
    app = web.Application()

    async def handle_health(_request: web.Request) -> web.Response:
        import math

        latency = getattr(bot, "latency", None)
        latency_ms = round(latency * 1000) if isinstance(latency, (int, float)) and math.isfinite(latency) else None
        return web.json_response(
            {
                "status": "ok",
                "bot_ready": bot.bot_ready,
                "discord_ready": bot.bot_ready,
                "bot_user_id": str(bot.user.id) if bot.user is not None else None,
                "database_connected": bool(bot.db is not None and bot.db.connected),
                "coc_configured": bool(bot.coc_service is not None and bot.coc_service.configured),
                "latency_ms": latency_ms,
                "pak_enabled": bot.config.pak_enabled,
                "macrion_enabled": bot.config.macrion_enabled,
                "macrion_connected": bot.macrion_connected,
                "pi_enabled": bot.config.pi_enabled,
                "pi_store_connected": bot.pi_store is not None,
                "uptime_seconds": round(time.monotonic() - bot.start_monotonic, 2),
            }
        )

    async def handle_macrion_healthz(_request: web.Request) -> web.Response:
        if not bot.config.macrion_enabled:
            return web.json_response({"status": "disabled", "connected": False}, status=503)
        status = 200 if bot.macrion_connected else 503
        return web.json_response({"status": "ok" if bot.macrion_connected else "starting", "connected": bot.macrion_connected}, status=status)

    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/healthz", handle_macrion_healthz)

    if bot.pi_mcp_server is not None:
        app.router.add_get("/pi-health", bot.pi_mcp_server.handle_health)
        app.router.add_get("/mcp", bot.pi_mcp_server.handle_mcp_get)
        app.router.add_post("/mcp", bot.pi_mcp_server.handle_mcp_post)

    return app


async def run_unified_bot(config: UnifiedConfig) -> None:
    bot = UnifiedDiscordBot(config)
    app = create_unified_web_app(bot)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, config.host, config.port)
    await site.start()
    LOGGER.info("Unified bot HTTP server listening on http://%s:%s", config.host, config.port)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: asyncio.create_task(bot.close()))
        except NotImplementedError:
            pass

    try:
        await bot.start(config.discord_token)
    finally:
        await bot.close()
        await runner.cleanup()


def main() -> int:
    load_root_dotenv()
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        config = UnifiedConfig.from_env()
    except UnifiedConfigError as exc:
        LOGGER.error("Unified bot configuration error: %s", exc)
        return 1
    try:
        asyncio.run(run_unified_bot(config))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
