from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any

import discord
from discord.http import Route

from .attachments import (
    MAX_ATTACHMENTS_PER_MESSAGE,
    McpToolResult,
    open_attachment_content,
    serialize_attachment,
    serialize_attachment_dict,
)
from .config import PiBridgeConfig
from .mcp_server import PiMcpServer, ToolDefinition, ToolPermissionError
from .storage import (
    DebounceConfig,
    InboundEventRule,
    MAX_CHANNEL_MAX_PER_MINUTE,
    MAX_SENDER_COOLDOWN_SECONDS,
    VALID_RULE_EVENT_TYPES,
    VALID_RULE_MODES,
    compute_rule_id,
    utc_now,
)

LOGGER = logging.getLogger(__name__)

MAX_HISTORY_LIMIT = 50
MAX_CONTENT_LENGTH = 2000
ALLOWED_MENTIONS_SAFE = discord.AllowedMentions(
    everyone=False,
    roles=False,
    users=True,
    replied_user=True,
)


def _parse_color(raw: Any) -> discord.Color:
    if isinstance(raw, int) and not isinstance(raw, bool):
        if 0 <= raw <= 0xFFFFFF:
            return discord.Color(raw)
        raise ValueError("color integer must be between 0 and 0xFFFFFF.")
    if isinstance(raw, str):
        cleaned = raw.strip().lstrip("#")
        if len(cleaned) == 6:
            try:
                return discord.Color(int(cleaned, 16))
            except ValueError:
                pass
    raise ValueError("color must be a 6-digit hex string (e.g. '#3498db') or integer 0..16777215.")


def _validate_permission_flags(
    raw: Any,
    *,
    allow_none: bool = False,
) -> dict[str, bool | None]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError("permissions must be a non-empty object of Discord permission flags.")
    valid_flags = discord.Permissions.VALID_FLAGS
    validated: dict[str, bool | None] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or key not in valid_flags:
            raise ValueError(f"Unknown Discord permission flag: {key!r}.")
        if val is None and allow_none:
            validated[key] = None
        elif isinstance(val, bool):
            validated[key] = val
        else:
            expected = "boolean or null" if allow_none else "boolean"
            raise ValueError(f"Permission {key!r} must be a {expected}.")
    return validated


_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_QUESTION_PREFIX_RE = re.compile(
    r"^(who|what|when|where|why|how|is|are|can|could|would|should|do|does|did|will|anybody|anyone)\b",
    re.IGNORECASE,
)


def _is_obvious_question(content: str) -> bool:
    text = (content or "").strip()
    if not text:
        return False
    without_urls = _URL_RE.sub("", text).strip()
    if "?" in without_urls:
        return True
    if len(without_urls.split()) >= 2 and _QUESTION_PREFIX_RE.match(without_urls):
        return True
    return False


def _translate_discord_error(exc: discord.DiscordException, action: str) -> Exception:
    if isinstance(exc, discord.Forbidden):
        return ToolPermissionError(f"Discord denied permission (403) to {action}: {exc}")
    if isinstance(exc, discord.NotFound):
        return ValueError(f"Discord resource not found (404) while trying to {action}: {exc}")
    if isinstance(exc, discord.HTTPException):
        return ValueError(f"Discord API error ({exc.status}) while trying to {action}: {exc.text}")
    return ValueError(f"Discord error while trying to {action}: {exc}")


def build_pi_intents() -> discord.Intents:
    """Build minimal Discord intents required for mention/reply/DM bridge."""
    intents = discord.Intents.default()
    # Required by Discord API v10 to read message.content in guild channels.
    intents.message_content = True
    return intents


def _parse_snowflake(raw: Any, field_name: str) -> int:
    if isinstance(raw, int) and raw > 0:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
        if val > 0:
            return val
    raise ValueError(f"{field_name} must be a valid Discord snowflake ID.")


_MESSAGE_LINK_RE = re.compile(
    r"^https://(?:ptb\.|canary\.)?discord\.com/channels/(@me|\d+)/(\d+)/(\d+)/?$",
    re.IGNORECASE,
)
VALID_SEARCH_HAS = frozenset({"link", "embed", "file", "video", "image", "sound", "sticker", "poll"})
MAX_SEARCH_LIMIT = 25
MAX_SEARCH_OFFSET = 9975
MAX_TIMEOUT_MINUTES = 28 * 24 * 60  # 40320 minutes (28 days)


def _parse_message_link(raw: Any) -> tuple[int | None, int, int]:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("message_link must be a non-empty Discord message URL.")
    match = _MESSAGE_LINK_RE.match(raw.strip())
    if match is None:
        raise ValueError("message_link must match https://discord.com/channels/<guild_id|@me>/<channel_id>/<message_id>.")
    guild_raw, chan_raw, msg_raw = match.groups()
    guild_id = None if guild_raw == "@me" else int(guild_raw)
    return guild_id, int(chan_raw), int(msg_raw)


def _serialize_message(msg: discord.Message) -> dict[str, Any]:
    guild_id = str(msg.guild.id) if msg.guild is not None else None
    reply_id = str(msg.reference.message_id) if msg.reference and msg.reference.message_id else None
    raw_atts = list(getattr(msg, "attachments", None) or [])
    atts = [serialize_attachment(att) for att in raw_atts[:MAX_ATTACHMENTS_PER_MESSAGE]]
    return {
        "message_id": str(msg.id),
        "channel_id": str(msg.channel.id),
        "guild_id": guild_id,
        "author_id": str(msg.author.id),
        "author_name": str(msg.author),
        "author_is_bot": bool(msg.author.bot),
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
        "reply_to_message_id": reply_id,
        "content_untrusted": msg.content or "",
        "attachment_count": len(raw_atts),
        "attachments": atts,
        "jump_url": msg.jump_url,
    }


class PiBridgeController:
    """Controller attaching Pi MCP bridge tools and event handling to a discord.py client."""

    def __init__(self, client: discord.Client, config: PiBridgeConfig, mcp_server: PiMcpServer) -> None:
        self.client = client
        self.config = config
        self.mcp_server = mcp_server
        self._dm_channels_by_user: dict[int, int] = {}
        self._register_tools()

    @property
    def user(self) -> discord.ClientUser | None:
        return self.client.user

    @property
    def guilds(self) -> Any:
        return self.client.guilds

    @property
    def http(self) -> Any:
        return self.client.http

    @property
    def private_channels(self) -> Any:
        return getattr(self.client, "private_channels", ())

    def get_guild(self, guild_id: int) -> discord.Guild | None:
        return self.client.get_guild(guild_id)

    def get_channel(self, channel_id: int) -> Any:
        return self.client.get_channel(channel_id)

    async def fetch_channel(self, channel_id: int) -> Any:
        return await self.client.fetch_channel(channel_id)

    def get_user(self, user_id: int) -> discord.User | None:
        return self.client.get_user(user_id)

    async def fetch_user(self, user_id: int) -> discord.User:
        return await self.client.fetch_user(user_id)

    def _is_guild_allowed(self, guild_id: int) -> bool:
        if not self.config.allowed_guild_ids:
            return True
        return guild_id in self.config.allowed_guild_ids

    def _is_channel_allowed(self, channel: Any) -> bool:
        guild = getattr(channel, "guild", None)
        if guild is None or not self._is_guild_allowed(guild.id):
            return False
        if self.config.allowed_channel_ids:
            parent_id = getattr(channel, "parent_id", None)
            if channel.id not in self.config.allowed_channel_ids and parent_id not in self.config.allowed_channel_ids:
                return False
        return True

    def _resolve_bot_permissions(
        self,
        channel: Any,
        *,
        allow_category: bool = False,
        allow_forum: bool = False,
        allow_thread: bool = False,
    ) -> discord.Permissions | None:
        allowed: list[type[Any]] = [discord.TextChannel]
        if allow_category:
            allowed.append(discord.CategoryChannel)
        if allow_forum:
            allowed.append(discord.ForumChannel)
        if allow_thread:
            allowed.append(discord.Thread)
        if not isinstance(channel, tuple(allowed)):
            return None
        guild = getattr(channel, "guild", None)
        if guild is None:
            return None
        me = getattr(guild, "me", None)
        if me is None:
            return None
        perms_fn = getattr(channel, "permissions_for", None)
        if not callable(perms_fn):
            return None
        perms = perms_fn(me)
        if not isinstance(perms, discord.Permissions):
            return None
        return perms

    @staticmethod
    def _is_private_thread(channel: Any) -> bool:
        if not isinstance(channel, discord.Thread):
            return False
        ch_type = getattr(channel, "type", None)
        if ch_type in (discord.ChannelType.private_thread, discord.ChannelType.public_thread, discord.ChannelType.news_thread):
            return ch_type == discord.ChannelType.private_thread
        is_priv_fn = getattr(channel, "is_private", None)
        if callable(is_priv_fn):
            res = is_priv_fn()
            if isinstance(res, bool):
                return res
        return True

    @staticmethod
    def _has_thread_member_me(channel: discord.Thread) -> bool:
        thread_me = getattr(channel, "me", None)
        return thread_me is not None and isinstance(getattr(thread_me, "id", None), int)

    def _has_thread_sync_access(self, channel: discord.Thread, perms: discord.Permissions) -> bool:
        if not self._is_private_thread(channel):
            return True
        if getattr(perms, "administrator", False) or getattr(perms, "manage_threads", False):
            return True
        return self._has_thread_member_me(channel)

    def _can_view_channel(
        self,
        channel: Any,
        *,
        allow_category: bool = False,
        allow_forum: bool = False,
        allow_thread: bool = False,
    ) -> bool:
        if not self._is_channel_allowed(channel):
            return False
        perms = self._resolve_bot_permissions(
            channel,
            allow_category=allow_category,
            allow_forum=allow_forum,
            allow_thread=allow_thread,
        )
        if perms is None or not getattr(perms, "view_channel", False):
            return False
        if isinstance(channel, discord.Thread) and not self._has_thread_sync_access(channel, perms):
            return False
        return True

    def _can_read_channel(self, channel: Any, *, allow_thread: bool = True) -> bool:
        if not self._is_channel_allowed(channel):
            return False
        perms = self._resolve_bot_permissions(channel, allow_category=False, allow_thread=allow_thread)
        if perms is None or not (
            getattr(perms, "view_channel", False) and getattr(perms, "read_message_history", False)
        ):
            return False
        if isinstance(channel, discord.Thread) and not self._has_thread_sync_access(channel, perms):
            return False
        return True

    def _can_send_channel(self, channel: Any, *, allow_thread: bool = True) -> bool:
        if not self._is_channel_allowed(channel):
            return False
        perms = self._resolve_bot_permissions(channel, allow_category=False, allow_thread=allow_thread)
        if perms is None or not getattr(perms, "view_channel", False):
            return False
        if isinstance(channel, discord.Thread):
            if not self._has_thread_sync_access(channel, perms):
                return False
            return bool(getattr(perms, "administrator", False) or getattr(perms, "send_messages_in_threads", False))
        return bool(getattr(perms, "administrator", False) or getattr(perms, "send_messages", False))

    def _get_allowed_guild(self, guild_id: int) -> discord.Guild:
        if not self._is_guild_allowed(guild_id):
            raise ToolPermissionError(f"Guild {guild_id} is not in PI_ALLOWED_GUILD_IDS.")
        guild = self.get_guild(guild_id)
        if guild is None:
            raise ValueError(f"Guild {guild_id} not found in bot cache.")
        if getattr(guild, "me", None) is None:
            raise ToolPermissionError(f"Bot is not an active member of guild {guild_id}.")
        return guild

    async def _get_allowed_channel(
        self,
        channel_id: int,
        *,
        require_read: bool = False,
        require_send: bool = False,
        allow_category: bool = False,
        allow_forum: bool = False,
        allow_thread: bool = False,
    ) -> discord.TextChannel | discord.CategoryChannel | discord.ForumChannel | discord.Thread:
        channel = self.get_channel(channel_id)
        if channel is None:
            if self.config.allowed_channel_ids and channel_id not in self.config.allowed_channel_ids and not allow_thread:
                raise ToolPermissionError(f"Channel {channel_id} is not in PI_ALLOWED_CHANNEL_IDS.")
            if self.config.allowed_channel_ids and channel_id not in self.config.allowed_channel_ids and getattr(getattr(self.client, "http", None), "token", None) is None:
                raise ToolPermissionError(f"Channel {channel_id} is not in PI_ALLOWED_CHANNEL_IDS.")
            try:
                channel = await self.fetch_channel(channel_id)
            except discord.DiscordException as exc:
                raise _translate_discord_error(exc, f"resolve channel {channel_id}") from exc
        if isinstance(channel, (discord.DMChannel, discord.GroupChannel)) or getattr(channel, "guild", None) is None:
            raise ToolPermissionError("Direct message channels are not accessible via guild channel tools.")
        allowed_types: list[type[Any]] = [discord.TextChannel]
        if allow_category:
            allowed_types.append(discord.CategoryChannel)
        if allow_forum:
            allowed_types.append(discord.ForumChannel)
        if allow_thread:
            allowed_types.append(discord.Thread)
        if not isinstance(channel, tuple(allowed_types)):
            kind_desc = "guild text channel or category" if allow_category else "guild text channel"
            if allow_thread:
                kind_desc += " or thread"
            raise ToolPermissionError(f"Channel {channel_id} is not a {kind_desc}.")
        if not self._is_channel_allowed(channel):
            raise ToolPermissionError(f"Channel {channel_id} is outside allowed scope.")
        perms = self._resolve_bot_permissions(
            channel,
            allow_category=allow_category,
            allow_forum=allow_forum,
            allow_thread=allow_thread,
        )
        if perms is None or not getattr(perms, "view_channel", False):
            raise ToolPermissionError(f"Missing Discord View Channel permission in channel {channel_id}.")
        if isinstance(channel, discord.Thread) and self._is_private_thread(channel):
            if not (getattr(perms, "administrator", False) or getattr(perms, "manage_threads", False)):
                if not self._has_thread_member_me(channel):
                    me = getattr(channel.guild, "me", None)
                    if me is None:
                        raise ToolPermissionError(f"Not a member of private thread {channel_id}.")
                    try:
                        await channel.fetch_member(me.id)
                    except discord.DiscordException as exc:
                        raise ToolPermissionError(
                            f"Bot is not a member of private thread {channel_id}."
                        ) from exc
        if require_read and not getattr(perms, "read_message_history", False):
            raise ToolPermissionError(f"Missing Discord Read Message History permission in channel {channel_id}.")
        if require_send:
            can_send = (
                getattr(perms, "administrator", False) or getattr(perms, "send_messages_in_threads", False)
                if isinstance(channel, discord.Thread)
                else getattr(perms, "administrator", False) or getattr(perms, "send_messages", False)
            )
            if not can_send:
                raise ToolPermissionError(f"Missing Discord Send Messages permission in channel {channel_id}.")
        return channel

    def _register_tools(self) -> None:
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_list_guilds",
                description="List Discord servers (guilds) within the bridge allowlist.",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                read_only=True,
            ),
            self.tool_list_guilds,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_list_channels",
                description="List visible guild text channels, forums, and categories in a Discord server.",
                input_schema={
                    "type": "object",
                    "properties": {"guild_id": {"type": "string"}},
                    "required": ["guild_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_list_channels,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_messages",
                description="Read bounded message history from an allowed channel (or around a message_link) with cursor pagination.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "message_link": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_HISTORY_LIMIT},
                        "before": {"type": "string"},
                        "after": {"type": "string"},
                        "around": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_messages,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_message",
                description="Fetch a single message by channel_id+message_id or message_link.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "message_id": {"type": "string"},
                        "message_link": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_message,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_dm_messages",
                description="Read bounded 1:1 DM history for a chat Pi Bot participates in (by dm_channel_id, message_link, or previously observed user_id; no group DMs).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "dm_channel_id": {"type": "string"},
                        "user_id": {"type": "string"},
                        "message_link": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_HISTORY_LIMIT},
                        "before": {"type": "string"},
                        "after": {"type": "string"},
                        "around": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_dm_messages,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_open_attachment",
                description="Fetch and inspect an explicit message attachment on demand from Discord CDN (images as MCP image content, bounded text and text PDFs, metadata only for video/scanned PDF/oversized).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "message_id": {"type": "string"},
                        "message_link": {"type": "string"},
                        "attachment_id": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_open_attachment,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_search_messages",
                description="Search indexed messages in a Discord server using Discord's native Guild Message Search API (filtered by bot permissions, non-NSFW, max 25 per page).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "content": {"type": "string"},
                        "author_id": {"type": ["string", "array"], "items": {"type": "string"}},
                        "channel_id": {"type": ["string", "array"], "items": {"type": "string"}},
                        "has": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": ["link", "embed", "file", "video", "image", "sound", "sticker", "poll"],
                            },
                        },
                        "min_date": {"type": "string"},
                        "max_date": {"type": "string"},
                        "sort_by": {"type": "string", "enum": ["timestamp", "relevance"]},
                        "sort_order": {"type": "string", "enum": ["desc", "asc"]},
                        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_LIMIT},
                        "offset": {"type": "integer", "minimum": 0, "maximum": MAX_SEARCH_OFFSET},
                    },
                    "required": ["guild_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_search_messages,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_find_member",
                description="Search guild members by username/nickname prefix via Discord REST API (max 10 results).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                    },
                    "required": ["guild_id", "query"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_find_member,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_guild_settings",
                description="Read non-secret settings for an allowed Discord server.",
                input_schema={
                    "type": "object",
                    "properties": {"guild_id": {"type": "string"}},
                    "required": ["guild_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_guild_settings,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_channel_settings",
                description="Read settings/metadata for a visible guild text channel or category.",
                input_schema={
                    "type": "object",
                    "properties": {"channel_id": {"type": "string"}},
                    "required": ["channel_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_channel_settings,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_list_roles",
                description="List roles and their permissions/hierarchy details in a Discord server.",
                input_schema={
                    "type": "object",
                    "properties": {"guild_id": {"type": "string"}},
                    "required": ["guild_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_list_roles,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_send_message",
                description="Send or reply to a message in a viewable guild text channel where the bot has Send Messages (mass mentions disabled).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "content": {"type": "string"},
                        "reply_to_message_id": {"type": "string"},
                    },
                    "required": ["channel_id", "content"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_send_message,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_edit_message",
                description="Edit a bot-authored message by channel_id and message_id (mass mentions disabled).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "message_id": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["channel_id", "message_id", "content"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_edit_message,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_delete_message",
                description="Delete a single message by channel_id and message_id (requires Manage Messages for other users' messages).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "message_id": {"type": "string"},
                    },
                    "required": ["channel_id", "message_id"],
                    "additionalProperties": False,
                },
                read_only=False,
                destructive=True,
            ),
            self.tool_delete_message,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_create_role",
                description="Create a role in a Discord server (requires Discord Manage Roles permission).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "name": {"type": "string"},
                        "color": {"type": ["string", "integer"]},
                        "hoist": {"type": "boolean"},
                        "mentionable": {"type": "boolean"},
                        "permissions": {
                            "type": "object",
                            "additionalProperties": {"type": "boolean"},
                        },
                    },
                    "required": ["guild_id", "name"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_create_role,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_edit_role",
                description="Edit a role's properties or named permission booleans (requires Discord Manage Roles and role hierarchy).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "role_id": {"type": "string"},
                        "name": {"type": "string"},
                        "color": {"type": ["string", "integer"]},
                        "hoist": {"type": "boolean"},
                        "mentionable": {"type": "boolean"},
                        "permissions": {
                            "type": "object",
                            "additionalProperties": {"type": "boolean"},
                        },
                    },
                    "required": ["guild_id", "role_id"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_edit_role,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_manage_member_role",
                description="Assign or remove a role on a guild member (requires Discord Manage Roles and role hierarchy).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "user_id": {"type": "string"},
                        "role_id": {"type": "string"},
                        "action": {"type": "string", "enum": ["add", "remove"]},
                    },
                    "required": ["guild_id", "user_id", "role_id", "action"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_manage_member_role,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_create_channel",
                description="Create a guild text channel or category (requires Discord Manage Channels permission).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "name": {"type": "string"},
                        "kind": {"type": "string", "enum": ["text", "category"]},
                        "category_id": {"type": "string"},
                        "topic": {"type": "string"},
                        "slowmode_delay": {"type": "integer", "minimum": 0, "maximum": 21600},
                        "nsfw": {"type": "boolean"},
                    },
                    "required": ["guild_id", "name"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_create_channel,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_edit_channel_metadata",
                description="Edit name, topic, slowmode, nsfw, or category on a guild text channel or category (requires Manage Channels).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "name": {"type": "string"},
                        "topic": {"type": "string"},
                        "slowmode_delay": {"type": "integer", "minimum": 0, "maximum": 21600},
                        "nsfw": {"type": "boolean"},
                        "category_id": {"type": ["string", "null"]},
                    },
                    "required": ["channel_id"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_edit_channel_metadata,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_set_channel_permissions",
                description="Set or clear explicit channel/category permission overwrites for a role or member while preserving unrelated flags (requires Manage Roles).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "target_type": {"type": "string", "enum": ["role", "member"]},
                        "target_id": {"type": "string"},
                        "clear": {"type": "boolean"},
                        "permissions": {
                            "type": "object",
                            "additionalProperties": {"type": ["boolean", "null"]},
                        },
                    },
                    "required": ["channel_id", "target_type", "target_id"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_set_channel_permissions,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_reply_owner_dm",
                description="Reply to a verified incoming 1:1 owner DM (no generic DM targeting or group DMs; mass mentions disabled).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "user_id": {"type": "string"},
                        "content": {"type": "string"},
                        "reply_to_message_id": {"type": "string"},
                    },
                    "required": ["content"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_reply_owner_dm,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_list_event_rules",
                description="List active inbound event allow/mute override rules and current debounce settings.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "include_expired": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_list_event_rules,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_set_event_rule",
                description="Create or update a channel-scoped or sender-scoped inbound event allow/mute rule (at least one of channel_id or author_id required).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": ["allow", "mute"]},
                        "channel_id": {"type": "string"},
                        "author_id": {"type": "string"},
                        "event_type": {"type": "string", "enum": ["mention", "reply", "question", "*"]},
                        "ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 31536000},
                        "expires_at": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_set_event_rule,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_remove_event_rule",
                description="Remove an inbound event override rule by rule_id.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "rule_id": {"type": "string"},
                    },
                    "required": ["rule_id"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_remove_event_rule,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_debounce_config",
                description="Get current inbound event sender cooldown and per-channel wake cap settings.",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                read_only=True,
            ),
            self.tool_get_debounce_config,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_set_debounce_config",
                description="Configure inbound event sender cooldown (0..3600s) and per-channel max wakes per minute (1..60).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "sender_cooldown_seconds": {"type": "integer", "minimum": 0, "maximum": 3600},
                        "channel_max_per_minute": {"type": "integer", "minimum": 1, "maximum": 60},
                    },
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_set_debounce_config,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_moderate_member",
                description="Moderate a single guild member (kick, ban with 0 message deletion, unban, timeout, or remove_timeout) using native Discord permissions and hierarchy.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "user_id": {"type": "string"},
                        "action": {"type": "string", "enum": ["kick", "ban", "unban", "timeout", "remove_timeout"]},
                        "duration_minutes": {"type": "integer", "minimum": 1, "maximum": MAX_TIMEOUT_MINUTES},
                        "reason": {"type": "string"},
                    },
                    "required": ["guild_id", "user_id", "action"],
                    "additionalProperties": False,
                },
                read_only=False,
                destructive=True,
            ),
            self.tool_moderate_member,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_member",
                description="Get rich guild member details (roles, nickname, public avatar URL, joined_at, timeout status; never private About Me).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "user_id": {"type": "string"},
                    },
                    "required": ["guild_id", "user_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_member,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_set_nickname",
                description="Set or reset a guild member's server nickname (requires Manage Nicknames or Change Nickname for self).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "user_id": {"type": "string"},
                        "nickname": {"type": ["string", "null"]},
                        "reason": {"type": "string"},
                    },
                    "required": ["guild_id", "user_id"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_set_nickname,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_ban_status",
                description="Check whether a user is currently banned in a guild and return the ban reason (requires Ban Members).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "user_id": {"type": "string"},
                    },
                    "required": ["guild_id", "user_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_ban_status,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_explain_permissions",
                description="Explain effective guild or channel permissions (and channel overwrites) for the bot or a specified member.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "channel_id": {"type": "string"},
                        "user_id": {"type": "string"},
                    },
                    "required": ["guild_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_explain_permissions,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_audit_log",
                description="Read bounded guild audit log entries (requires View Audit Log).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "action": {"type": "string"},
                        "user_id": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                    "required": ["guild_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_audit_log,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_list_threads",
                description="List accessible active (and optionally archived) threads in a guild or parent channel.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "guild_id": {"type": "string"},
                        "channel_id": {"type": "string"},
                        "include_archived": {"type": "boolean"},
                    },
                    "required": ["guild_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_list_threads,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_list_pins",
                description="List pinned messages in a visible guild text channel or accessible thread.",
                input_schema={
                    "type": "object",
                    "properties": {"channel_id": {"type": "string"}},
                    "required": ["channel_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_list_pins,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_manage_pin",
                description="Pin or unpin a message in a guild text channel or accessible thread (requires Manage Messages).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "message_id": {"type": "string"},
                        "action": {"type": "string", "enum": ["pin", "unpin"]},
                        "reason": {"type": "string"},
                    },
                    "required": ["channel_id", "message_id", "action"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_manage_pin,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_list_reactions",
                description="List reaction summaries on a message and optionally bounded users for a specific emoji.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "message_id": {"type": "string"},
                        "emoji": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                    "required": ["channel_id", "message_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_list_reactions,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_manage_reaction",
                description="Add or remove only the bot's own reaction on a message (add / remove_own).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "message_id": {"type": "string"},
                        "emoji": {"type": "string"},
                        "action": {"type": "string", "enum": ["add", "remove_own"]},
                    },
                    "required": ["channel_id", "message_id", "emoji", "action"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_manage_reaction,
        )

    async def tool_list_guilds(self, _args: dict[str, Any]) -> dict[str, Any]:
        guilds = [
            {
                "guild_id": str(g.id),
                "name": g.name,
                "member_count": g.member_count,
            }
            for g in self.guilds
            if self._is_guild_allowed(g.id) and getattr(g, "me", None) is not None
        ]
        return {"guilds": guilds}

    async def tool_list_channels(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)
        channels = [
            {
                "channel_id": str(ch.id),
                "name": ch.name,
                "type": str(ch.type),
                "topic": getattr(ch, "topic", None),
                "position": getattr(ch, "position", None),
                "category_id": str(ch.category_id) if getattr(ch, "category_id", None) else None,
            }
            for ch in guild.channels
            if self._can_view_channel(ch, allow_category=True, allow_forum=True)
        ]
        return {"guild_id": str(guild.id), "channels": channels}

    async def _read_history_page(
        self,
        channel: discord.abc.Messageable,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        raw_limit = args.get("limit", 20)
        if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or not (1 <= raw_limit <= MAX_HISTORY_LIMIT):
            raise ValueError(f"limit must be an integer between 1 and {MAX_HISTORY_LIMIT}.")

        before_obj = (
            discord.Object(id=_parse_snowflake(args["before"], "before"))
            if "before" in args and args["before"] is not None
            else None
        )
        after_obj = (
            discord.Object(id=_parse_snowflake(args["after"], "after"))
            if "after" in args and args["after"] is not None
            else None
        )
        around_obj = (
            discord.Object(id=_parse_snowflake(args["around"], "around"))
            if "around" in args and args["around"] is not None
            else None
        )
        if sum(obj is not None for obj in (before_obj, after_obj, around_obj)) > 1:
            raise ValueError("Specify at most one of 'before', 'after', or 'around'.")

        messages: list[dict[str, Any]] = []
        async for msg in channel.history(
            limit=raw_limit,
            before=before_obj,
            after=after_obj,
            around=around_obj,
        ):
            messages.append(_serialize_message(msg))

        return {
            "channel_id": str(getattr(channel, "id", "")),
            "messages": messages,
            "next_before": messages[-1]["message_id"] if messages else None,
            "next_after": messages[0]["message_id"] if messages else None,
        }

    async def tool_get_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        history_args = dict(args)
        if "message_link" in args and args["message_link"] is not None:
            link_gid, link_cid, link_mid = _parse_message_link(args["message_link"])
            if link_gid is None:
                raise ToolPermissionError("Use discord_get_dm_messages for DM message links.")
            channel_id = link_cid
            if not any(history_args.get(k) is not None for k in ("before", "after", "around")):
                history_args["around"] = str(link_mid)
        else:
            channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")

        channel = await self._get_allowed_channel(channel_id, require_read=True, allow_thread=True)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError(f"Channel {channel_id} is not messageable.")
        return await self._read_history_page(channel, history_args)

    async def tool_get_message(self, args: dict[str, Any]) -> dict[str, Any]:
        if "message_link" in args and args["message_link"] is not None:
            link_gid, channel_id, message_id = _parse_message_link(args["message_link"])
            if link_gid is None:
                raise ToolPermissionError("Use discord_get_dm_messages for DM message links.")
        else:
            channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
            message_id = _parse_snowflake(args.get("message_id"), "message_id")
        channel = await self._get_allowed_channel(channel_id, require_read=True, allow_thread=True)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError(f"Channel {channel_id} is not messageable.")
        try:
            msg = await channel.fetch_message(message_id)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"fetch message {message_id}") from exc
        return {"message": _serialize_message(msg)}

    async def _resolve_participating_dm_channel(
        self,
        *,
        dm_channel_id: int | None = None,
        user_id: int | None = None,
    ) -> discord.DMChannel:
        resolved_cid = dm_channel_id
        if resolved_cid is None and user_id is not None:
            resolved_cid = self._dm_channels_by_user.get(user_id)
            if resolved_cid is None:
                for ch in getattr(self, "private_channels", ()) or ():
                    if isinstance(ch, discord.DMChannel) and getattr(ch, "recipient", None) is not None:
                        if ch.recipient.id == user_id:
                            resolved_cid = ch.id
                            break
            if resolved_cid is None:
                verified = await self.mcp_server.store.get_verified_owner_dm(str(user_id))
                current_bot_id = str(self.user.id) if self.user is not None else None
                if verified is not None and (current_bot_id is None or verified.bot_user_id == current_bot_id):
                    resolved_cid = int(verified.dm_channel_id)
            if resolved_cid is None:
                raise ToolPermissionError(
                    f"No existing 1:1 DM channel observed for user {user_id}; unsolicited DM creation is disabled."
                )

        if resolved_cid is None:
            raise ValueError("Provide dm_channel_id, message_link, or a previously observed user_id.")

        channel = self.get_channel(resolved_cid)
        if channel is None:
            try:
                channel = await self.fetch_channel(resolved_cid)
            except discord.DiscordException as exc:
                raise _translate_discord_error(exc, f"resolve DM channel {resolved_cid}") from exc

        if isinstance(channel, discord.GroupChannel) or getattr(channel, "guild", None) is not None:
            raise ToolPermissionError("Only bot-participating 1:1 DM channels are accessible (no group DMs or guild channels).")
        if not isinstance(channel, discord.DMChannel):
            raise ToolPermissionError(f"Channel {resolved_cid} is not a 1:1 DM channel.")

        recipient = getattr(channel, "recipient", None)
        if user_id is not None and recipient is not None and recipient.id != user_id:
            raise ToolPermissionError(f"DM channel {resolved_cid} does not belong to requested participant {user_id}.")
        return channel

    async def tool_get_dm_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        history_args = dict(args)
        dm_channel_id: int | None = None
        user_id: int | None = None

        if "message_link" in args and args["message_link"] is not None:
            link_gid, link_cid, link_mid = _parse_message_link(args["message_link"])
            if link_gid is not None:
                raise ToolPermissionError("message_link must be a DM link (/channels/@me/...) for discord_get_dm_messages.")
            dm_channel_id = link_cid
            if not any(history_args.get(k) is not None for k in ("before", "after", "around")):
                history_args["around"] = str(link_mid)
        if "dm_channel_id" in args and args["dm_channel_id"] is not None:
            dm_channel_id = _parse_snowflake(args["dm_channel_id"], "dm_channel_id")
        if "user_id" in args and args["user_id"] is not None:
            user_id = _parse_snowflake(args["user_id"], "user_id")

        channel = await self._resolve_participating_dm_channel(dm_channel_id=dm_channel_id, user_id=user_id)
        page = await self._read_history_page(channel, history_args)
        recipient = getattr(channel, "recipient", None)
        if recipient is not None:
            page["participant_user_id"] = str(recipient.id)
        return page

    async def tool_open_attachment(self, args: dict[str, Any]) -> dict[str, Any] | McpToolResult:
        is_dm_link = False
        if "message_link" in args and args["message_link"] is not None:
            link_gid, channel_id, message_id = _parse_message_link(args["message_link"])
            is_dm_link = link_gid is None
        else:
            channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
            message_id = _parse_snowflake(args.get("message_id"), "message_id")

        channel: Any
        if is_dm_link:
            channel = await self._resolve_participating_dm_channel(dm_channel_id=channel_id)
        else:
            maybe_ch = self.get_channel(channel_id)
            if isinstance(maybe_ch, discord.DMChannel):
                channel = await self._resolve_participating_dm_channel(dm_channel_id=channel_id)
            else:
                channel = await self._get_allowed_channel(channel_id, require_read=True, allow_thread=True)

        try:
            msg = await channel.fetch_message(message_id)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"fetch message {message_id}") from exc

        attachments = list(getattr(msg, "attachments", None) or [])
        if not attachments:
            raise ValueError(f"Message {message_id} has no attachments.")

        raw_att_id = args.get("attachment_id")
        if raw_att_id is not None:
            target_att_id = _parse_snowflake(raw_att_id, "attachment_id")
            selected = next((att for att in attachments if int(att.id) == target_att_id), None)
            if selected is None:
                raise ValueError(f"Attachment {target_att_id} not found on message {message_id}.")
        elif len(attachments) == 1:
            selected = attachments[0]
        else:
            raise ValueError("attachment_id is required when a message has multiple attachments.")

        return await open_attachment_content(selected, session=getattr(self, "_cdn_session", None))

    @staticmethod
    def _parse_iso_utc(raw: str, field_name: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field_name} must be a valid ISO-8601 UTC timestamp.") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _serialize_search_hit(raw_msg: dict[str, Any], guild_id: int) -> dict[str, Any]:
        cid = str(raw_msg.get("channel_id", ""))
        mid = str(raw_msg.get("id", ""))
        author = raw_msg.get("author") or {}
        uname = author.get("username") or "unknown"
        disc = author.get("discriminator")
        author_name = f"{uname}#{disc}" if disc and disc != "0" else uname
        ref = raw_msg.get("message_reference") or {}
        raw_atts = list(raw_msg.get("attachments") or [])
        return {
            "message_id": mid,
            "channel_id": cid,
            "guild_id": str(guild_id),
            "author_id": str(author.get("id", "")),
            "author_name": author_name,
            "author_is_bot": bool(author.get("bot", False)),
            "created_at": raw_msg.get("timestamp"),
            "reply_to_message_id": str(ref["message_id"]) if ref.get("message_id") else None,
            "content_untrusted": raw_msg.get("content") or "",
            "attachment_count": len(raw_atts),
            "attachments": [serialize_attachment_dict(a) for a in raw_atts[:MAX_ATTACHMENTS_PER_MESSAGE]],
            "jump_url": f"https://discord.com/channels/{guild_id}/{cid}/{mid}",
        }

    async def tool_search_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)

        params: list[tuple[str, str]] = []
        if "content" in args and args["content"] is not None:
            content = args["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("content must be a non-empty string.")
            params.append(("content", content.strip()[:200]))

        if "author_id" in args and args["author_id"] is not None:
            raw_authors = args["author_id"]
            author_list = [raw_authors] if isinstance(raw_authors, str) else list(raw_authors)
            for item in author_list[:25]:
                params.append(("author_id", str(_parse_snowflake(item, "author_id"))))

        channel_scoped = False
        if "channel_id" in args and args["channel_id"] is not None:
            raw_channels = args["channel_id"]
            chan_list = [raw_channels] if isinstance(raw_channels, str) else list(raw_channels)
            for item in chan_list[:25]:
                cid = _parse_snowflake(item, "channel_id")
                ch = await self._get_allowed_channel(cid, require_read=True)
                if getattr(ch, "nsfw", False):
                    raise ToolPermissionError(f"NSFW channel {cid} is excluded from search.")
                params.append(("channel_id", str(cid)))
                channel_scoped = True

        if "has" in args and args["has"] is not None:
            for tag in args["has"]:
                if tag not in VALID_SEARCH_HAS:
                    raise ValueError(f"Unsupported 'has' filter: {tag!r}.")
                params.append(("has", tag))

        if "min_date" in args and args["min_date"] is not None:
            dt = self._parse_iso_utc(args["min_date"], "min_date")
            params.append(("min_id", str(discord.utils.time_snowflake(dt, high=False))))
        if "max_date" in args and args["max_date"] is not None:
            dt = self._parse_iso_utc(args["max_date"], "max_date")
            params.append(("max_id", str(discord.utils.time_snowflake(dt, high=True))))

        sort_by = args.get("sort_by", "timestamp")
        sort_order = args.get("sort_order", "desc")
        limit = args.get("limit", MAX_SEARCH_LIMIT)
        offset = args.get("offset", 0)
        if sort_by not in {"timestamp", "relevance"}:
            raise ValueError("sort_by must be 'timestamp' or 'relevance'.")
        if sort_order not in {"desc", "asc"}:
            raise ValueError("sort_order must be 'desc' or 'asc'.")
        if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= MAX_SEARCH_LIMIT):
            raise ValueError(f"limit must be an integer between 1 and {MAX_SEARCH_LIMIT}.")
        if not isinstance(offset, int) or isinstance(offset, bool) or not (0 <= offset <= MAX_SEARCH_OFFSET):
            raise ValueError(f"offset must be an integer between 0 and {MAX_SEARCH_OFFSET}.")

        params.extend(
            [
                ("sort_by", sort_by),
                ("sort_order", sort_order),
                ("limit", str(limit)),
                ("offset", str(offset)),
            ]
        )

        route = Route("GET", "/guilds/{guild_id}/messages/search", guild_id=guild_id)
        try:
            data = await self.http.request(route, params=params)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"search messages in guild {guild_id}") from exc

        # Handle HTTP 202 indexing response (code 110000) with one bounded retry.
        if isinstance(data, dict) and "messages" not in data and (data.get("code") == 110000 or "retry_after" in data):
            retry_after = float(data.get("retry_after") or 1.0)
            if retry_after <= 2.0:
                await asyncio.sleep(max(0.05, retry_after))
                try:
                    data = await self.http.request(route, params=params)
                except discord.DiscordException as exc:
                    raise _translate_discord_error(exc, f"search messages in guild {guild_id}") from exc
            if isinstance(data, dict) and "messages" not in data:
                return {
                    "guild_id": str(guild_id),
                    "indexing": True,
                    "retry_after": retry_after,
                    "messages": [],
                    "partial": True,
                }

        raw_groups = list((data or {}).get("messages") or [])
        filtered_hits: list[dict[str, Any]] = []
        omitted = 0
        for group in raw_groups:
            if not isinstance(group, list) or not group:
                continue
            hit = next((m for m in group if isinstance(m, dict) and m.get("hit")), group[0])
            if not isinstance(hit, dict) or not hit.get("channel_id"):
                continue
            cid = int(hit["channel_id"])
            ch = guild.get_channel(cid)
            if ch is None or not self._can_read_channel(ch) or getattr(ch, "nsfw", False):
                omitted += 1
                continue
            filtered_hits.append(self._serialize_search_hit(hit, guild_id))

        has_more = len(raw_groups) >= limit and (offset + limit) <= MAX_SEARCH_OFFSET
        result: dict[str, Any] = {
            "guild_id": str(guild_id),
            "messages": filtered_hits,
            "returned_count": len(filtered_hits),
            "next_offset": offset + limit if has_more else None,
            "partial": omitted > 0 or has_more,
        }
        # Only expose total_results when the query itself was explicitly scoped to verified readable channels and no hits were withheld.
        if channel_scoped and omitted == 0 and isinstance(data, dict) and "total_results" in data:
            result["total_results"] = int(data["total_results"])
        return result

    async def tool_find_member(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        self._get_allowed_guild(guild_id)
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(query.strip()) > 100:
            raise ValueError("query must be a non-empty string up to 100 characters.")
        limit = args.get("limit", 5)
        if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 10):
            raise ValueError("limit must be an integer between 1 and 10.")

        route = Route("GET", "/guilds/{guild_id}/members/search", guild_id=guild_id)
        try:
            raw_members = await self.http.request(route, params={"query": query.strip(), "limit": str(limit)})
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"search members in guild {guild_id}") from exc

        members: list[dict[str, Any]] = []
        for entry in raw_members or []:
            user = entry.get("user") or {}
            members.append(
                {
                    "user_id": str(user.get("id", "")),
                    "username": user.get("username"),
                    "display_name": entry.get("nick") or user.get("global_name") or user.get("username"),
                    "bot": bool(user.get("bot", False)),
                }
            )
        return {"guild_id": str(guild_id), "members": members}

    async def tool_get_guild_settings(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)
        system_ch = guild.system_channel if guild.system_channel and self._can_view_channel(guild.system_channel) else None
        rules_ch = guild.rules_channel if guild.rules_channel and self._can_view_channel(guild.rules_channel) else None
        return {
            "guild_id": str(guild.id),
            "name": guild.name,
            "description": guild.description,
            "verification_level": str(guild.verification_level),
            "preferred_locale": str(guild.preferred_locale),
            "afk_timeout": guild.afk_timeout,
            "system_channel_id": str(system_ch.id) if system_ch else None,
            "rules_channel_id": str(rules_ch.id) if rules_ch else None,
        }

    async def tool_get_channel_settings(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        channel = await self._get_allowed_channel(channel_id, allow_category=True, allow_forum=True)
        guild = getattr(channel, "guild", None)
        default_role = getattr(guild, "default_role", None) if guild is not None else None
        overwrites: list[dict[str, Any]] = []
        for target, ow in (getattr(channel, "overwrites", None) or {}).items():
            allow_perms, deny_perms = ow.pair()
            allowed_flags = sorted(flag for flag, val in allow_perms if val)
            denied_flags = sorted(flag for flag, val in deny_perms if val)
            is_default = default_role is not None and target == default_role
            target_type = "everyone" if is_default else ("role" if isinstance(target, discord.Role) else "member")
            overwrites.append(
                {
                    "target_type": target_type,
                    "target_id": str(target.id),
                    "target_name": getattr(target, "name", str(target)),
                    "allow": allowed_flags,
                    "deny": denied_flags,
                }
            )
        return {
            "channel_id": str(channel.id),
            "guild_id": str(guild.id) if guild else None,
            "name": getattr(channel, "name", None),
            "type": str(channel.type),
            "topic": getattr(channel, "topic", None),
            "nsfw": bool(getattr(channel, "nsfw", False)),
            "slowmode_delay": getattr(channel, "slowmode_delay", None),
            "category_id": str(channel.category_id) if getattr(channel, "category_id", None) else None,
            "overwrites": overwrites,
        }

    @staticmethod
    def _serialize_role(role: discord.Role) -> dict[str, Any]:
        perms = role.permissions
        enabled_perms = sorted(flag for flag, value in perms if value)
        color_val = getattr(getattr(role, "color", None), "value", 0)
        return {
            "role_id": str(role.id),
            "name": role.name,
            "position": role.position,
            "color": f"#{int(color_val):06x}",
            "hoist": role.hoist,
            "mentionable": role.mentionable,
            "managed": role.managed,
            "is_admin": bool(perms.administrator),
            "permissions": enabled_perms,
        }

    async def tool_list_roles(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)
        roles = [self._serialize_role(role) for role in guild.roles]
        return {"guild_id": str(guild.id), "roles": roles}

    def _require_writes_enabled(self) -> None:
        if not self.config.writes_enabled:
            raise ToolPermissionError("Writes are disabled (PI_WRITES_ENABLED=false).")

    @staticmethod
    def _require_guild_permission(guild: discord.Guild, flag: str, label: str) -> None:
        me = getattr(guild, "me", None)
        if me is None:
            raise ToolPermissionError(f"Bot is not an active member of guild {guild.id}.")
        guild_perms = getattr(me, "guild_permissions", None)
        if guild_perms is None or not (getattr(guild_perms, "administrator", False) or getattr(guild_perms, flag, False)):
            raise ToolPermissionError(f"Missing Discord {label} permission in guild {guild.id}.")

    @staticmethod
    def _check_role_hierarchy(guild: discord.Guild, role: discord.Role, action: str) -> None:
        me = getattr(guild, "me", None)
        if me is None:
            raise ToolPermissionError(f"Bot is not an active member of guild {guild.id}.")
        if getattr(guild, "owner_id", None) == getattr(me, "id", None):
            return
        top_role = getattr(me, "top_role", None)
        if top_role is not None:
            at_or_above = (
                top_role <= role
                if isinstance(top_role, discord.Role) and isinstance(role, discord.Role)
                else getattr(top_role, "position", 0) <= getattr(role, "position", 0)
            )
            if at_or_above:
                raise ToolPermissionError(
                    f"Cannot {action} role {role.id} because it is at or above the bot's highest role."
                )

    @staticmethod
    def _apply_permission_updates(
        guild: discord.Guild,
        base_permissions: discord.Permissions,
        updates: dict[str, bool | None],
    ) -> discord.Permissions:
        me = getattr(guild, "me", None)
        bot_perms = getattr(me, "guild_permissions", None)
        bot_is_admin = bool(bot_perms is not None and getattr(bot_perms, "administrator", False))
        new_perms = discord.Permissions(base_permissions.value)
        for flag, value in updates.items():
            assert isinstance(value, bool)
            if value and not getattr(base_permissions, flag, False) and not bot_is_admin:
                if bot_perms is None or not getattr(bot_perms, flag, False):
                    raise ToolPermissionError(
                        f"Cannot grant permission {flag!r} that the bot itself does not hold."
                    )
            setattr(new_perms, flag, value)
        return new_perms

    async def tool_send_message(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        channel = await self._get_allowed_channel(channel_id, require_send=True, allow_thread=True)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError(f"Channel {channel_id} is not messageable.")

        content = args.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-empty string.")
        if len(content) > MAX_CONTENT_LENGTH:
            raise ValueError(f"content exceeds {MAX_CONTENT_LENGTH} characters.")

        reference: discord.MessageReference | None = None
        if "reply_to_message_id" in args and args["reply_to_message_id"] is not None:
            if not self._can_read_channel(channel):
                raise ToolPermissionError(
                    f"Missing Discord Read Message History permission to reply in channel {channel_id}."
                )
            reply_id = _parse_snowflake(args["reply_to_message_id"], "reply_to_message_id")
            reference = discord.MessageReference(message_id=reply_id, channel_id=channel_id)

        try:
            sent = await channel.send(
                content=content,
                reference=reference,
                allowed_mentions=ALLOWED_MENTIONS_SAFE,
            )
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"send message in channel {channel_id}") from exc
        return {"sent": _serialize_message(sent)}

    async def tool_edit_message(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        message_id = _parse_snowflake(args.get("message_id"), "message_id")
        channel = await self._get_allowed_channel(channel_id, require_read=True, require_send=True, allow_thread=True)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError(f"Channel {channel_id} is not messageable.")

        content = args.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-empty string.")
        if len(content) > MAX_CONTENT_LENGTH:
            raise ValueError(f"content exceeds {MAX_CONTENT_LENGTH} characters.")

        try:
            msg = await channel.fetch_message(message_id)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"fetch message {message_id}") from exc

        if self.user is None or msg.author.id != self.user.id:
            raise ToolPermissionError("Can only edit messages authored by this bot.")

        try:
            edited = await msg.edit(content=content, allowed_mentions=ALLOWED_MENTIONS_SAFE)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"edit message {message_id}") from exc
        return {"edited": _serialize_message(edited or msg)}

    async def tool_delete_message(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        message_id = _parse_snowflake(args.get("message_id"), "message_id")
        channel = await self._get_allowed_channel(channel_id, require_read=True, allow_thread=True)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError(f"Channel {channel_id} is not messageable.")

        try:
            msg = await channel.fetch_message(message_id)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"fetch message {message_id}") from exc

        is_own = self.user is not None and msg.author.id == self.user.id
        if not is_own:
            perms = self._resolve_bot_permissions(channel, allow_category=False, allow_thread=True)
            if perms is None or not getattr(perms, "manage_messages", False):
                raise ToolPermissionError(
                    f"Missing Discord Manage Messages permission to delete another user's message in channel {channel_id}."
                )

        try:
            await msg.delete()
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"delete message {message_id}") from exc

        return {
            "channel_id": str(channel_id),
            "message_id": str(message_id),
            "deleted": True,
        }

    async def tool_create_role(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)
        self._require_guild_permission(guild, "manage_roles", "Manage Roles")

        name = args.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise ValueError("name must be a non-empty string up to 100 characters.")

        create_kwargs: dict[str, Any] = {"name": name.strip()}
        if "color" in args and args["color"] is not None:
            create_kwargs["color"] = _parse_color(args["color"])
        if "hoist" in args and args["hoist"] is not None:
            if not isinstance(args["hoist"], bool):
                raise ValueError("hoist must be a boolean.")
            create_kwargs["hoist"] = args["hoist"]
        if "mentionable" in args and args["mentionable"] is not None:
            if not isinstance(args["mentionable"], bool):
                raise ValueError("mentionable must be a boolean.")
            create_kwargs["mentionable"] = args["mentionable"]
        if "permissions" in args and args["permissions"] is not None:
            updates = _validate_permission_flags(args["permissions"], allow_none=False)
            create_kwargs["permissions"] = self._apply_permission_updates(
                guild, discord.Permissions.none(), updates
            )

        try:
            role = await guild.create_role(**create_kwargs, reason="pi_bridge role creation")
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"create role in guild {guild_id}") from exc
        return {"guild_id": str(guild.id), "role": self._serialize_role(role)}

    async def tool_edit_role(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        role_id = _parse_snowflake(args.get("role_id"), "role_id")
        guild = self._get_allowed_guild(guild_id)
        self._require_guild_permission(guild, "manage_roles", "Manage Roles")

        role = guild.get_role(role_id)
        if role is None:
            raise ValueError(f"Role {role_id} not found in guild {guild_id}.")
        if role.managed:
            raise ToolPermissionError("Cannot edit integration-managed roles.")
        if not role.is_default():
            self._check_role_hierarchy(guild, role, "edit")

        edit_kwargs: dict[str, Any] = {}
        if "name" in args and args["name"] is not None:
            if role.is_default():
                raise ValueError("Cannot rename the @everyone role.")
            name = args["name"]
            if not isinstance(name, str) or not name.strip() or len(name) > 100:
                raise ValueError("name must be a non-empty string up to 100 characters.")
            edit_kwargs["name"] = name.strip()
        if "color" in args and args["color"] is not None:
            if role.is_default():
                raise ValueError("Cannot change color on the @everyone role.")
            edit_kwargs["color"] = _parse_color(args["color"])
        if "hoist" in args and args["hoist"] is not None:
            if role.is_default():
                raise ValueError("Cannot change hoist on the @everyone role.")
            if not isinstance(args["hoist"], bool):
                raise ValueError("hoist must be a boolean.")
            edit_kwargs["hoist"] = args["hoist"]
        if "mentionable" in args and args["mentionable"] is not None:
            if role.is_default():
                raise ValueError("Cannot change mentionable on the @everyone role.")
            if not isinstance(args["mentionable"], bool):
                raise ValueError("mentionable must be a boolean.")
            edit_kwargs["mentionable"] = args["mentionable"]
        if "permissions" in args and args["permissions"] is not None:
            updates = _validate_permission_flags(args["permissions"], allow_none=False)
            edit_kwargs["permissions"] = self._apply_permission_updates(guild, role.permissions, updates)

        if not edit_kwargs:
            raise ValueError("At least one role field (name, color, hoist, mentionable, permissions) must be provided.")

        try:
            updated = await role.edit(**edit_kwargs, reason="pi_bridge role edit")
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"edit role {role_id}") from exc
        return {"guild_id": str(guild.id), "role": self._serialize_role(updated or role)}

    async def tool_manage_member_role(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        user_id = _parse_snowflake(args.get("user_id"), "user_id")
        role_id = _parse_snowflake(args.get("role_id"), "role_id")
        action = args.get("action")
        if action not in {"add", "remove"}:
            raise ValueError("action must be 'add' or 'remove'.")

        guild = self._get_allowed_guild(guild_id)
        self._require_guild_permission(guild, "manage_roles", "Manage Roles")

        role = guild.get_role(role_id)
        if role is None:
            raise ValueError(f"Role {role_id} not found in guild {guild_id}.")
        if role.is_default() or role.managed:
            raise ToolPermissionError("Cannot assign or remove @everyone or integration-managed roles.")
        self._check_role_hierarchy(guild, role, "assign/remove")

        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.DiscordException as exc:
                raise _translate_discord_error(exc, f"fetch member {user_id}") from exc

        try:
            if action == "add":
                await member.add_roles(role, reason="pi_bridge role assignment")
            else:
                await member.remove_roles(role, reason="pi_bridge role removal")
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"{action} role {role_id} on member {user_id}") from exc

        return {
            "guild_id": str(guild.id),
            "user_id": str(member.id),
            "role_id": str(role.id),
            "action": action,
            "ok": True,
        }

    async def tool_create_channel(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)
        self._require_guild_permission(guild, "manage_channels", "Manage Channels")

        name = args.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise ValueError("name must be a non-empty string up to 100 characters.")

        kind = args.get("kind", "text")
        if kind not in {"text", "category"}:
            raise ValueError("kind must be 'text' or 'category'.")

        try:
            if kind == "category":
                if any(args.get(k) is not None for k in ("category_id", "topic", "slowmode_delay", "nsfw")):
                    raise ValueError("category_id, topic, slowmode_delay, and nsfw apply only to kind='text'.")
                created = await guild.create_category(name=name.strip(), reason="pi_bridge category creation")
            else:
                kwargs: dict[str, Any] = {}
                if "category_id" in args and args["category_id"] is not None:
                    cat_id = _parse_snowflake(args["category_id"], "category_id")
                    cat = guild.get_channel(cat_id)
                    if not isinstance(cat, discord.CategoryChannel) or not self._can_view_channel(cat, allow_category=True):
                        raise ValueError(f"Category {cat_id} not found or not accessible in guild {guild_id}.")
                    kwargs["category"] = cat
                if "topic" in args and args["topic"] is not None:
                    topic = args["topic"]
                    if not isinstance(topic, str) or len(topic) > 1024:
                        raise ValueError("topic must be a string up to 1024 characters.")
                    kwargs["topic"] = topic
                if "slowmode_delay" in args and args["slowmode_delay"] is not None:
                    delay = args["slowmode_delay"]
                    if not isinstance(delay, int) or not (0 <= delay <= 21600):
                        raise ValueError("slowmode_delay must be an integer between 0 and 21600.")
                    kwargs["slowmode_delay"] = delay
                if "nsfw" in args and args["nsfw"] is not None:
                    if not isinstance(args["nsfw"], bool):
                        raise ValueError("nsfw must be a boolean.")
                    kwargs["nsfw"] = args["nsfw"]
                created = await guild.create_text_channel(
                    name=name.strip(),
                    **kwargs,
                    reason="pi_bridge channel creation",
                )
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"create {kind} in guild {guild_id}") from exc

        return {
            "guild_id": str(guild.id),
            "channel_id": str(created.id),
            "name": created.name,
            "type": str(created.type),
            "category_id": str(created.category_id) if getattr(created, "category_id", None) else None,
        }

    async def tool_edit_channel_metadata(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        channel = await self._get_allowed_channel(channel_id, allow_category=True)
        perms = self._resolve_bot_permissions(channel, allow_category=True)
        if perms is None or not getattr(perms, "manage_channels", False):
            raise ToolPermissionError(f"Missing Discord Manage Channels permission in channel {channel_id}.")

        is_category = isinstance(channel, discord.CategoryChannel)
        edit_kwargs: dict[str, Any] = {}
        if "name" in args and args["name"] is not None:
            name = args["name"]
            if not isinstance(name, str) or not name.strip() or len(name) > 100:
                raise ValueError("name must be a non-empty string up to 100 characters.")
            edit_kwargs["name"] = name.strip()
        if "topic" in args and args["topic"] is not None:
            if is_category:
                raise ValueError("Categories do not support 'topic'.")
            topic = args["topic"]
            if not isinstance(topic, str) or len(topic) > 1024:
                raise ValueError("topic must be a string up to 1024 characters.")
            edit_kwargs["topic"] = topic
        if "slowmode_delay" in args and args["slowmode_delay"] is not None:
            if is_category:
                raise ValueError("Categories do not support 'slowmode_delay'.")
            delay = args["slowmode_delay"]
            if not isinstance(delay, int) or not (0 <= delay <= 21600):
                raise ValueError("slowmode_delay must be an integer between 0 and 21600.")
            edit_kwargs["slowmode_delay"] = delay
        if "nsfw" in args and args["nsfw"] is not None:
            if is_category:
                raise ValueError("Categories do not support 'nsfw'.")
            if not isinstance(args["nsfw"], bool):
                raise ValueError("nsfw must be a boolean.")
            edit_kwargs["nsfw"] = args["nsfw"]
        if "category_id" in args:
            if is_category:
                raise ValueError("Categories cannot be moved inside another category.")
            raw_cat = args["category_id"]
            if raw_cat is None or raw_cat == "":
                edit_kwargs["category"] = None
            else:
                cat_id = _parse_snowflake(raw_cat, "category_id")
                cat = channel.guild.get_channel(cat_id)
                if not isinstance(cat, discord.CategoryChannel) or not self._can_view_channel(cat, allow_category=True):
                    raise ValueError(f"Category {cat_id} not found or not accessible in guild {channel.guild.id}.")
                edit_kwargs["category"] = cat

        if not edit_kwargs:
            raise ValueError("At least one editable field must be provided.")

        try:
            await channel.edit(**edit_kwargs, reason="pi_bridge channel metadata edit")
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"edit channel {channel_id}") from exc
        return {
            "channel_id": str(channel_id),
            "updated": sorted(edit_kwargs.keys()),
            "ok": True,
        }

    @staticmethod
    def _is_allowed_self_view_channel_grant(
        *,
        target_type: str,
        member: discord.Member,
        me: discord.Member,
        channel: Any,
        perms: discord.Permissions,
        clear: bool,
        updates: dict[str, bool | None] | None,
    ) -> bool:
        """Allow self-target View Channel=true only on an already-visible channel/category."""
        if target_type != "member" or member.id != me.id:
            return False
        if not isinstance(channel, (discord.TextChannel, discord.CategoryChannel)):
            return False
        if not getattr(perms, "manage_roles", False) or not getattr(perms, "view_channel", False):
            return False
        if clear or not updates or len(updates) != 1:
            return False
        flag, value = next(iter(updates.items()))
        return flag in {"view_channel", "read_messages"} and value is True

    async def tool_set_channel_permissions(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        target_type = args.get("target_type")
        if target_type not in {"role", "member"}:
            raise ValueError("target_type must be 'role' or 'member'.")
        target_id = _parse_snowflake(args.get("target_id"), "target_id")
        clear = bool(args.get("clear", False))

        channel = await self._get_allowed_channel(channel_id, allow_category=True)
        perms = self._resolve_bot_permissions(channel, allow_category=True)
        if perms is None or not getattr(perms, "manage_roles", False):
            raise ToolPermissionError(
                f"Missing Discord Manage Roles permission to edit overwrites in channel {channel_id}."
            )
        updates = None if clear else _validate_permission_flags(args.get("permissions"), allow_none=True)

        guild = channel.guild
        target: discord.Role | discord.Member
        if target_type == "role":
            role = guild.get_role(target_id)
            if role is None:
                raise ValueError(f"Role {target_id} not found in guild {guild.id}.")
            is_default = getattr(guild, "default_role", None) is not None and role == guild.default_role
            if not is_default and not getattr(perms, "administrator", False):
                self._check_role_hierarchy(guild, role, "edit overwrites for")
            target = role
        else:
            member = guild.get_member(target_id)
            if member is None:
                try:
                    member = await guild.fetch_member(target_id)
                except discord.DiscordException as exc:
                    raise _translate_discord_error(exc, f"fetch member {target_id}") from exc
            me = getattr(guild, "me", None)
            if (
                me is not None
                and getattr(guild, "owner_id", None) != me.id
                and not getattr(perms, "administrator", False)
            ):
                if getattr(guild, "owner_id", None) == member.id:
                    raise ToolPermissionError("Cannot edit channel overwrites for the server owner.")
                bot_top = getattr(me, "top_role", None)
                member_top = getattr(member, "top_role", None)
                if bot_top is not None and member_top is not None:
                    at_or_above = (
                        bot_top <= member_top
                        if isinstance(bot_top, discord.Role) and isinstance(member_top, discord.Role)
                        else getattr(bot_top, "position", 0) <= getattr(member_top, "position", 0)
                    )
                    if at_or_above and not self._is_allowed_self_view_channel_grant(
                        target_type=target_type,
                        member=member,
                        me=me,
                        channel=channel,
                        perms=perms,
                        clear=clear,
                        updates=updates,
                    ):
                        raise ToolPermissionError(
                            f"Cannot edit overwrites for member {target_id} because their highest role is at or above the bot's highest role."
                        )
            target = member

        try:
            if clear:
                await channel.set_permissions(target, overwrite=None, reason="pi_bridge clear permission overwrite")
                return {
                    "channel_id": str(channel_id),
                    "target_type": target_type,
                    "target_id": str(target_id),
                    "cleared": True,
                    "ok": True,
                }

            assert updates is not None
            if not getattr(perms, "administrator", False):
                for flag, val in updates.items():
                    if val is True and not getattr(perms, flag, False):
                        raise ToolPermissionError(
                            f"Cannot grant channel permission {flag!r} that the bot itself does not hold."
                        )
            overwrite = channel.overwrites_for(target)
            overwrite.update(**updates)
            await channel.set_permissions(target, overwrite=overwrite, reason="pi_bridge update permission overwrite")
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"update permissions in channel {channel_id}") from exc

        return {
            "channel_id": str(channel_id),
            "target_type": target_type,
            "target_id": str(target_id),
            "updated_flags": sorted(updates.keys()),
            "ok": True,
        }

    async def tool_reply_owner_dm(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()
        if not self.config.allow_owner_dms or not self.config.owner_user_ids:
            raise ToolPermissionError("Owner DMs are disabled.")

        raw_uid = args.get("user_id")
        if raw_uid is not None:
            target_uid = _parse_snowflake(raw_uid, "user_id")
        elif len(self.config.owner_user_ids) == 1:
            target_uid = next(iter(self.config.owner_user_ids))
        else:
            raise ValueError("user_id is required when multiple owner IDs are configured.")

        if target_uid not in self.config.owner_user_ids:
            raise ToolPermissionError(f"User {target_uid} is not a configured owner; generic DM targeting is disabled.")

        verified = await self.mcp_server.store.get_verified_owner_dm(str(target_uid))
        current_bot_id = str(self.user.id) if self.user is not None else None
        if verified is None or (current_bot_id is not None and verified.bot_user_id != current_bot_id):
            raise ToolPermissionError(
                f"No verified incoming owner DM found for user {target_uid} on the active bot identity. The owner must DM the bot first."
            )

        content = args.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-empty string.")
        if len(content) > MAX_CONTENT_LENGTH:
            raise ValueError(f"content exceeds {MAX_CONTENT_LENGTH} characters.")

        reference: discord.MessageReference | None = None
        if "reply_to_message_id" in args and args["reply_to_message_id"] is not None:
            reply_id = _parse_snowflake(args["reply_to_message_id"], "reply_to_message_id")
            reference = discord.MessageReference(message_id=reply_id, channel_id=int(verified.dm_channel_id))

        dm_channel = self.get_channel(int(verified.dm_channel_id))
        if dm_channel is None:
            user = self.get_user(target_uid)
            if user is None:
                try:
                    user = await self.fetch_user(target_uid)
                except discord.DiscordException as exc:
                    raise _translate_discord_error(exc, f"fetch owner user {target_uid}") from exc
            try:
                dm_channel = user.dm_channel or await user.create_dm()
            except discord.DiscordException as exc:
                raise _translate_discord_error(exc, f"open DM with owner {target_uid}") from exc

        if not isinstance(dm_channel, discord.DMChannel):
            raise ToolPermissionError("Only 1:1 owner DM channels are permitted (group DMs are disallowed).")

        try:
            sent = await dm_channel.send(
                content=content,
                reference=reference,
                allowed_mentions=ALLOWED_MENTIONS_SAFE,
            )
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"reply in owner DM {target_uid}") from exc
        return {"sent": _serialize_message(sent)}

    @staticmethod
    def _serialize_rule(rule: InboundEventRule) -> dict[str, Any]:
        return {
            "rule_id": rule.rule_id,
            "mode": rule.mode,
            "channel_id": rule.channel_id,
            "author_id": rule.author_id,
            "event_type": rule.event_type,
            "expires_at": rule.expires_at.isoformat() if rule.expires_at else None,
            "reason": rule.reason,
            "created_at": rule.created_at.isoformat() if rule.created_at else None,
        }

    async def tool_list_event_rules(self, args: dict[str, Any]) -> dict[str, Any]:
        include_expired = bool(args.get("include_expired", False))
        rules = await self.mcp_server.store.list_inbound_rules(include_expired=include_expired)
        debounce = await self.mcp_server.store.get_debounce_config()
        return {
            "rules": [self._serialize_rule(r) for r in rules],
            "debounce": {
                "sender_cooldown_seconds": debounce.sender_cooldown_seconds,
                "channel_max_per_minute": debounce.channel_max_per_minute,
            },
        }

    async def tool_set_event_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        mode = args.get("mode", "allow")
        if mode not in VALID_RULE_MODES:
            raise ValueError("mode must be 'allow' or 'mute'.")

        raw_channel = args.get("channel_id")
        raw_author = args.get("author_id")
        channel_id: str | None = None
        author_id: str | None = None

        if raw_channel is not None and raw_channel != "":
            cid = _parse_snowflake(raw_channel, "channel_id")
            await self._get_allowed_channel(cid, require_read=True)
            channel_id = str(cid)

        if raw_author is not None and raw_author != "":
            aid = _parse_snowflake(raw_author, "author_id")
            author_id = str(aid)

        if channel_id is None and author_id is None:
            raise ValueError("At least one selector (channel_id or author_id) is required; catch-all rules are disallowed.")

        event_type = args.get("event_type", "mention")
        if event_type not in VALID_RULE_EVENT_TYPES:
            raise ValueError("event_type must be one of: mention, reply, question, *.")

        if "ttl_seconds" in args and args["ttl_seconds"] is not None and "expires_at" in args and args["expires_at"] is not None:
            raise ValueError("Specify at most one of ttl_seconds or expires_at.")

        expires_at: datetime | None = None
        now = utc_now()
        if "ttl_seconds" in args and args["ttl_seconds"] is not None:
            ttl = args["ttl_seconds"]
            if not isinstance(ttl, int) or isinstance(ttl, bool) or not (60 <= ttl <= 365 * 86400):
                raise ValueError("ttl_seconds must be an integer between 60 and 31536000.")
            expires_at = now + timedelta(seconds=ttl)
        elif "expires_at" in args and args["expires_at"] is not None:
            raw_exp = args["expires_at"]
            if not isinstance(raw_exp, str) or not raw_exp.strip():
                raise ValueError("expires_at must be an ISO-8601 UTC timestamp string.")
            try:
                parsed = datetime.fromisoformat(raw_exp.strip().replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("expires_at must be a valid ISO-8601 timestamp.") from exc
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            parsed = parsed.astimezone(timezone.utc)
            if parsed <= now:
                raise ValueError("expires_at must be in the future.")
            expires_at = parsed

        reason = args.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
            raise ValueError("reason must be a string up to 200 characters.")

        rule = InboundEventRule(
            rule_id=compute_rule_id(mode, channel_id, author_id, event_type),
            mode=mode,
            channel_id=channel_id,
            author_id=author_id,
            event_type=event_type,
            expires_at=expires_at,
            reason=reason.strip() if isinstance(reason, str) and reason.strip() else None,
            created_at=now,
        )
        saved = await self.mcp_server.store.upsert_inbound_rule(rule)
        return {"rule": self._serialize_rule(saved), "ok": True}

    async def tool_remove_event_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        rule_id = args.get("rule_id")
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise ValueError("rule_id must be a non-empty string.")
        removed = await self.mcp_server.store.remove_inbound_rule(rule_id.strip())
        return {"rule_id": rule_id.strip(), "removed": removed}

    async def tool_get_debounce_config(self, _args: dict[str, Any]) -> dict[str, Any]:
        cfg = await self.mcp_server.store.get_debounce_config()
        return {
            "sender_cooldown_seconds": cfg.sender_cooldown_seconds,
            "channel_max_per_minute": cfg.channel_max_per_minute,
        }

    async def tool_set_debounce_config(self, args: dict[str, Any]) -> dict[str, Any]:
        current = await self.mcp_server.store.get_debounce_config()
        cooldown = current.sender_cooldown_seconds
        max_per_min = current.channel_max_per_minute

        if "sender_cooldown_seconds" in args and args["sender_cooldown_seconds"] is not None:
            val = args["sender_cooldown_seconds"]
            if not isinstance(val, int) or isinstance(val, bool) or not (0 <= val <= MAX_SENDER_COOLDOWN_SECONDS):
                raise ValueError(f"sender_cooldown_seconds must be an integer between 0 and {MAX_SENDER_COOLDOWN_SECONDS}.")
            cooldown = val

        if "channel_max_per_minute" in args and args["channel_max_per_minute"] is not None:
            val = args["channel_max_per_minute"]
            if not isinstance(val, int) or isinstance(val, bool) or not (1 <= val <= MAX_CHANNEL_MAX_PER_MINUTE):
                raise ValueError(f"channel_max_per_minute must be an integer between 1 and {MAX_CHANNEL_MAX_PER_MINUTE}.")
            max_per_min = val

        if "sender_cooldown_seconds" not in args and "channel_max_per_minute" not in args:
            raise ValueError("At least one of sender_cooldown_seconds or channel_max_per_minute must be provided.")

        saved = await self.mcp_server.store.set_debounce_config(
            DebounceConfig(sender_cooldown_seconds=cooldown, channel_max_per_minute=max_per_min)
        )
        return {
            "sender_cooldown_seconds": saved.sender_cooldown_seconds,
            "channel_max_per_minute": saved.channel_max_per_minute,
            "ok": True,
        }

    async def tool_moderate_member(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()

        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        user_id = _parse_snowflake(args.get("user_id"), "user_id")
        action = args.get("action")
        if action not in {"kick", "ban", "unban", "timeout", "remove_timeout"}:
            raise ValueError("action must be one of: kick, ban, unban, timeout, remove_timeout.")

        reason = args.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 512):
            raise ValueError("reason must be a string up to 512 characters.")
        clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "pi_bridge moderation action"

        guild = self._get_allowed_guild(guild_id)
        if self.user is not None and user_id == self.user.id:
            raise ToolPermissionError("Cannot moderate the bot itself.")
        if getattr(guild, "owner_id", None) == user_id:
            raise ToolPermissionError("Cannot moderate the server owner.")

        perm_map = {
            "kick": ("kick_members", "Kick Members"),
            "ban": ("ban_members", "Ban Members"),
            "unban": ("ban_members", "Ban Members"),
            "timeout": ("moderate_members", "Moderate Members"),
            "remove_timeout": ("moderate_members", "Moderate Members"),
        }
        flag, label = perm_map[action]
        self._require_guild_permission(guild, flag, label)

        if action == "unban":
            try:
                await guild.unban(discord.Object(id=user_id), reason=clean_reason)
            except discord.DiscordException as exc:
                raise _translate_discord_error(exc, f"unban user {user_id}") from exc
            return {
                "guild_id": str(guild.id),
                "user_id": str(user_id),
                "action": action,
                "ok": True,
            }

        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.DiscordException as exc:
                raise _translate_discord_error(exc, f"fetch member {user_id}") from exc

        me = guild.me
        assert me is not None
        if getattr(guild, "owner_id", None) != me.id:
            bot_top = getattr(me, "top_role", None)
            member_top = getattr(member, "top_role", None)
            if bot_top is not None and member_top is not None:
                at_or_above = (
                    bot_top <= member_top
                    if isinstance(bot_top, discord.Role) and isinstance(member_top, discord.Role)
                    else getattr(bot_top, "position", 0) <= getattr(member_top, "position", 0)
                )
                if at_or_above:
                    raise ToolPermissionError(
                        f"Cannot {action} member {user_id} because their highest role is at or above the bot's highest role."
                    )

        duration_minutes: int | None = None
        if action == "timeout":
            raw_dur = args.get("duration_minutes")
            if not isinstance(raw_dur, int) or isinstance(raw_dur, bool) or not (1 <= raw_dur <= MAX_TIMEOUT_MINUTES):
                raise ValueError(f"duration_minutes must be an integer between 1 and {MAX_TIMEOUT_MINUTES} for timeout.")
            duration_minutes = raw_dur

        try:
            if action == "kick":
                await member.kick(reason=clean_reason)
            elif action == "ban":
                # Never implicitly delete message history on ban.
                await member.ban(reason=clean_reason, delete_message_seconds=0)
            elif action == "timeout":
                assert duration_minutes is not None
                await member.timeout(timedelta(minutes=duration_minutes), reason=clean_reason)
            else:
                await member.timeout(None, reason=clean_reason)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"{action} member {user_id}") from exc

        result: dict[str, Any] = {
            "guild_id": str(guild.id),
            "user_id": str(member.id),
            "action": action,
            "ok": True,
        }
        if duration_minutes is not None:
            result["duration_minutes"] = duration_minutes
        return result

    async def _resolve_guild_member(self, guild: discord.Guild, user_id: int) -> discord.Member:
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.DiscordException as exc:
                raise _translate_discord_error(exc, f"fetch member {user_id}") from exc
        return member

    async def tool_get_member(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        user_id = _parse_snowflake(args.get("user_id"), "user_id")
        guild = self._get_allowed_guild(guild_id)
        member = await self._resolve_guild_member(guild, user_id)
        avatar = getattr(member, "display_avatar", None) or getattr(member, "avatar", None)
        joined_at = getattr(member, "joined_at", None)
        timed_out_until = getattr(member, "timed_out_until", None)
        roles = [
            {"role_id": str(r.id), "name": r.name}
            for r in (getattr(member, "roles", None) or [])
            if not getattr(r, "is_default", lambda: False)()
        ]
        return {
            "guild_id": str(guild.id),
            "user_id": str(member.id),
            "username": getattr(member, "name", str(member)),
            "global_name": getattr(member, "global_name", None),
            "display_name": getattr(member, "display_name", str(member)),
            "nick": getattr(member, "nick", None),
            "bot": bool(getattr(member, "bot", False)),
            "avatar_url": str(avatar.url) if avatar is not None and getattr(avatar, "url", None) else None,
            "roles": roles,
            "joined_at": joined_at.isoformat() if joined_at else None,
            "timed_out_until": timed_out_until.isoformat() if timed_out_until else None,
        }

    async def tool_set_nickname(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        user_id = _parse_snowflake(args.get("user_id"), "user_id")
        raw_nick = args.get("nickname")
        if raw_nick is not None and not isinstance(raw_nick, str):
            raise ValueError("nickname must be a string or null.")
        clean_nick = raw_nick.strip() if isinstance(raw_nick, str) else None
        if clean_nick == "":
            clean_nick = None
        if clean_nick is not None and len(clean_nick) > 32:
            raise ValueError("nickname must be at most 32 characters.")

        reason = args.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 512):
            raise ValueError("reason must be a string up to 512 characters.")
        clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "pi_bridge nickname update"

        guild = self._get_allowed_guild(guild_id)
        is_self = self.user is not None and user_id == self.user.id
        if is_self:
            me = guild.me
            assert me is not None
            guild_perms = getattr(me, "guild_permissions", None)
            if guild_perms is None or not (
                getattr(guild_perms, "administrator", False)
                or getattr(guild_perms, "change_nickname", False)
                or getattr(guild_perms, "manage_nicknames", False)
            ):
                raise ToolPermissionError(f"Missing Discord Change Nickname permission in guild {guild.id}.")
        else:
            self._require_guild_permission(guild, "manage_nicknames", "Manage Nicknames")
            if getattr(guild, "owner_id", None) == user_id:
                raise ToolPermissionError("Cannot change the server owner's nickname.")

        member = await self._resolve_guild_member(guild, user_id)
        if not is_self:
            me = guild.me
            assert me is not None
            if getattr(guild, "owner_id", None) != me.id:
                bot_top = getattr(me, "top_role", None)
                member_top = getattr(member, "top_role", None)
                if bot_top is not None and member_top is not None:
                    at_or_above = (
                        bot_top <= member_top
                        if isinstance(bot_top, discord.Role) and isinstance(member_top, discord.Role)
                        else getattr(bot_top, "position", 0) <= getattr(member_top, "position", 0)
                    )
                    if at_or_above:
                        raise ToolPermissionError(
                            f"Cannot change nickname for member {user_id} because their highest role is at or above the bot's highest role."
                        )

        try:
            updated = await member.edit(nick=clean_nick, reason=clean_reason)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"set nickname for member {user_id}") from exc

        result_nick = getattr(updated, "nick", clean_nick) if updated is not None else clean_nick
        return {
            "guild_id": str(guild.id),
            "user_id": str(member.id),
            "nickname": result_nick,
            "ok": True,
        }

    async def tool_get_ban_status(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        user_id = _parse_snowflake(args.get("user_id"), "user_id")
        guild = self._get_allowed_guild(guild_id)
        self._require_guild_permission(guild, "ban_members", "Ban Members")
        try:
            ban_entry = await guild.fetch_ban(discord.Object(id=user_id))
            return {
                "guild_id": str(guild.id),
                "user_id": str(user_id),
                "banned": True,
                "reason": getattr(ban_entry, "reason", None),
            }
        except discord.NotFound:
            return {
                "guild_id": str(guild.id),
                "user_id": str(user_id),
                "banned": False,
                "reason": None,
            }
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"fetch ban status for user {user_id}") from exc

    async def tool_explain_permissions(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)

        if args.get("user_id") is not None:
            target_uid = _parse_snowflake(args["user_id"], "user_id")
            member = await self._resolve_guild_member(guild, target_uid)
        else:
            assert guild.me is not None
            member = guild.me

        channel_id: int | None = None
        overwrites_summary: list[dict[str, Any]] = []
        if args.get("channel_id") is not None:
            channel_id = _parse_snowflake(args["channel_id"], "channel_id")
            channel = await self._get_allowed_channel(
                channel_id,
                allow_category=True,
                allow_forum=True,
                allow_thread=True,
            )
            if getattr(channel, "guild", None) != guild:
                raise ToolPermissionError(f"Channel {channel_id} does not belong to guild {guild_id}.")
            perms = channel.permissions_for(member)
            raw_overwrites = getattr(channel, "overwrites", None) or {}
            member_role_ids = {r.id for r in (getattr(member, "roles", None) or [])}
            default_role = getattr(guild, "default_role", None)
            for target, ow in raw_overwrites.items():
                is_default = default_role is not None and target == default_role
                is_member = getattr(target, "id", None) == member.id
                is_role = isinstance(target, discord.Role) and target.id in member_role_ids
                if not (is_default or is_member or is_role):
                    continue
                allow_perms, deny_perms = ow.pair()
                allowed_flags = sorted(flag for flag, val in allow_perms if val)
                denied_flags = sorted(flag for flag, val in deny_perms if val)
                if allowed_flags or denied_flags:
                    overwrites_summary.append(
                        {
                            "target_type": "member" if is_member else ("everyone" if is_default else "role"),
                            "target_id": str(target.id),
                            "target_name": getattr(target, "name", str(target)),
                            "allow": allowed_flags,
                            "deny": denied_flags,
                        }
                    )
        else:
            perms = member.guild_permissions

        allowed_list = sorted(flag for flag, val in perms if val)
        denied_list = sorted(flag for flag, val in perms if not val)
        return {
            "guild_id": str(guild.id),
            "channel_id": str(channel_id) if channel_id is not None else None,
            "user_id": str(member.id),
            "is_administrator": bool(getattr(perms, "administrator", False)),
            "allowed_permissions": allowed_list,
            "denied_permissions": denied_list,
            "overwrites": overwrites_summary,
        }

    async def tool_get_audit_log(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)
        self._require_guild_permission(guild, "view_audit_log", "View Audit Log")

        raw_limit = args.get("limit", 20)
        if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or not (1 <= raw_limit <= 50):
            raise ValueError("limit must be an integer between 1 and 50.")

        action_enum: discord.AuditLogAction | None = None
        if args.get("action") is not None:
            raw_action = args["action"]
            if not isinstance(raw_action, str) or not raw_action.strip():
                raise ValueError("action must be a non-empty AuditLogAction name.")
            key = raw_action.strip().lower()
            try:
                action_enum = discord.AuditLogAction[key]
            except KeyError as exc:
                raise ValueError(f"Unknown audit log action: {raw_action!r}.") from exc

        user_obj: discord.Object | None = None
        if args.get("user_id") is not None:
            user_obj = discord.Object(id=_parse_snowflake(args["user_id"], "user_id"))

        entries: list[dict[str, Any]] = []
        try:
            async for entry in guild.audit_logs(limit=raw_limit, action=action_enum, user=user_obj):
                target = getattr(entry, "target", None)
                target_id = getattr(target, "id", None)
                entry_user = getattr(entry, "user", None)
                entries.append(
                    {
                        "entry_id": str(entry.id),
                        "action": getattr(getattr(entry, "action", None), "name", str(getattr(entry, "action", ""))),
                        "user_id": str(entry_user.id) if entry_user is not None and getattr(entry_user, "id", None) else None,
                        "target_id": str(target_id) if target_id is not None else None,
                        "reason": getattr(entry, "reason", None),
                        "created_at": entry.created_at.isoformat() if getattr(entry, "created_at", None) else None,
                    }
                )
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"read audit log in guild {guild_id}") from exc

        return {"guild_id": str(guild.id), "entries": entries}

    @staticmethod
    def _serialize_thread(thread: discord.Thread) -> dict[str, Any]:
        return {
            "thread_id": str(thread.id),
            "name": thread.name,
            "parent_id": str(thread.parent_id) if getattr(thread, "parent_id", None) else None,
            "type": str(getattr(thread, "type", "")),
            "archived": bool(getattr(thread, "archived", False)),
            "locked": bool(getattr(thread, "locked", False)),
            "owner_id": str(thread.owner_id) if getattr(thread, "owner_id", None) else None,
            "member_count": getattr(thread, "member_count", None),
            "message_count": getattr(thread, "message_count", None),
            "created_at": thread.created_at.isoformat() if getattr(thread, "created_at", None) else None,
        }

    async def tool_list_threads(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)

        parent_filter_id: int | None = None
        if args.get("channel_id") is not None:
            parent_filter_id = _parse_snowflake(args["channel_id"], "channel_id")
            await self._get_allowed_channel(parent_filter_id, allow_forum=True)

        include_archived = args.get("include_archived", False)
        if not isinstance(include_archived, bool):
            raise ValueError("include_archived must be a boolean.")

        active_fn = getattr(guild, "active_threads", None)
        if callable(active_fn):
            try:
                raw_active = await active_fn()
            except discord.DiscordException as exc:
                raise _translate_discord_error(exc, f"list active threads in guild {guild_id}") from exc
        else:
            raw_active = list(getattr(guild, "threads", ()) or ())

        threads_by_id: dict[int, discord.Thread] = {}
        for thread in raw_active:
            if not isinstance(thread, discord.Thread):
                continue
            if parent_filter_id is not None and thread.parent_id != parent_filter_id:
                continue
            if self._can_view_channel(thread, allow_thread=True):
                threads_by_id[thread.id] = thread

        if include_archived:
            if parent_filter_id is not None:
                parents: list[Any] = [await self._get_allowed_channel(parent_filter_id, allow_forum=True)]
            else:
                parents = [
                    ch
                    for ch in guild.channels
                    if isinstance(ch, (discord.TextChannel, discord.ForumChannel))
                    and self._can_view_channel(ch, allow_forum=True)
                ][:10]
            for parent in parents:
                archived_fn = getattr(parent, "archived_threads", None)
                if not callable(archived_fn):
                    continue
                try:
                    async for thread in archived_fn(limit=25):
                        if isinstance(thread, discord.Thread) and self._can_view_channel(thread, allow_thread=True):
                            threads_by_id.setdefault(thread.id, thread)
                except discord.Forbidden:
                    continue
                except discord.DiscordException as exc:
                    raise _translate_discord_error(exc, f"list archived threads in channel {parent.id}") from exc

        return {
            "guild_id": str(guild.id),
            "threads": [self._serialize_thread(t) for t in threads_by_id.values()],
        }

    async def tool_list_pins(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        channel = await self._get_allowed_channel(channel_id, require_read=True, allow_thread=True)
        try:
            pins = await channel.pins()
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"list pins in channel {channel_id}") from exc
        return {
            "channel_id": str(channel.id),
            "messages": [_serialize_message(msg) for msg in pins],
        }

    async def tool_manage_pin(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()
        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        message_id = _parse_snowflake(args.get("message_id"), "message_id")
        action = args.get("action")
        if action not in {"pin", "unpin"}:
            raise ValueError("action must be 'pin' or 'unpin'.")

        reason = args.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 512):
            raise ValueError("reason must be a string up to 512 characters.")
        clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "pi_bridge pin update"

        channel = await self._get_allowed_channel(channel_id, require_read=True, allow_thread=True)
        perms = self._resolve_bot_permissions(channel, allow_thread=True)
        if perms is None or not (getattr(perms, "administrator", False) or getattr(perms, "manage_messages", False)):
            raise ToolPermissionError(f"Missing Discord Manage Messages permission in channel {channel_id}.")

        try:
            msg = await channel.fetch_message(message_id)
            if action == "pin":
                await msg.pin(reason=clean_reason)
            else:
                await msg.unpin(reason=clean_reason)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"{action} message {message_id}") from exc

        return {
            "channel_id": str(channel.id),
            "message_id": str(msg.id),
            "action": action,
            "ok": True,
        }

    async def tool_list_reactions(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        message_id = _parse_snowflake(args.get("message_id"), "message_id")
        raw_limit = args.get("limit", 25)
        if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or not (1 <= raw_limit <= 50):
            raise ValueError("limit must be an integer between 1 and 50.")

        emoji_filter = args.get("emoji")
        if emoji_filter is not None and (not isinstance(emoji_filter, str) or not emoji_filter.strip()):
            raise ValueError("emoji must be a non-empty string when provided.")

        channel = await self._get_allowed_channel(channel_id, require_read=True, allow_thread=True)
        try:
            msg = await channel.fetch_message(message_id)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"fetch message {message_id}") from exc

        reactions_out: list[dict[str, Any]] = []
        users_out: list[dict[str, Any]] | None = [] if emoji_filter is not None else None
        for reaction in getattr(msg, "reactions", None) or ():
            emoji_str = str(reaction.emoji)
            reactions_out.append(
                {
                    "emoji": emoji_str,
                    "count": int(getattr(reaction, "count", 0)),
                    "me": bool(getattr(reaction, "me", False)),
                }
            )
            if emoji_filter is not None and emoji_str == emoji_filter.strip():
                assert users_out is not None
                try:
                    async for u in reaction.users(limit=raw_limit):
                        users_out.append(
                            {
                                "user_id": str(u.id),
                                "username": getattr(u, "name", str(u)),
                                "bot": bool(getattr(u, "bot", False)),
                            }
                        )
                except discord.DiscordException as exc:
                    raise _translate_discord_error(exc, f"list reaction users for message {message_id}") from exc

        result: dict[str, Any] = {
            "channel_id": str(channel.id),
            "message_id": str(msg.id),
            "reactions": reactions_out,
        }
        if users_out is not None:
            result["emoji"] = emoji_filter.strip()
            result["users"] = users_out
        return result

    async def tool_manage_reaction(self, args: dict[str, Any]) -> dict[str, Any]:
        self._require_writes_enabled()
        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        message_id = _parse_snowflake(args.get("message_id"), "message_id")
        emoji = args.get("emoji")
        if not isinstance(emoji, str) or not emoji.strip():
            raise ValueError("emoji must be a non-empty string.")
        clean_emoji = emoji.strip()

        action = args.get("action")
        if action not in {"add", "remove_own"}:
            raise ValueError("action must be 'add' or 'remove_own'.")

        channel = await self._get_allowed_channel(channel_id, require_read=True, allow_thread=True)
        perms = self._resolve_bot_permissions(channel, allow_thread=True)
        if action == "add":
            if perms is None or not (getattr(perms, "administrator", False) or getattr(perms, "add_reactions", False)):
                raise ToolPermissionError(f"Missing Discord Add Reactions permission in channel {channel_id}.")

        try:
            msg = await channel.fetch_message(message_id)
            if action == "add":
                await msg.add_reaction(clean_emoji)
            else:
                me = getattr(channel.guild, "me", None) or self.user
                if me is None:
                    raise ToolPermissionError("Bot user is not active.")
                await msg.remove_reaction(clean_emoji, me)
        except discord.DiscordException as exc:
            raise _translate_discord_error(exc, f"{action} reaction on message {message_id}") from exc

        return {
            "channel_id": str(channel.id),
            "message_id": str(msg.id),
            "emoji": clean_emoji,
            "action": action,
            "ok": True,
        }

    async def _is_reply_to_bot(self, message: discord.Message) -> bool:
        if self.user is None or message.reference is None or message.reference.message_id is None:
            return False
        ref = message.reference
        # Prevent cross-channel / cross-guild reference scope escape
        ref_channel_id = getattr(ref, "channel_id", None)
        ref_guild_id = getattr(ref, "guild_id", None)
        if ref_channel_id is not None and ref_channel_id != message.channel.id:
            return False
        if ref_guild_id is not None and message.guild is not None and ref_guild_id != message.guild.id:
            return False
        resolved = ref.resolved
        if isinstance(resolved, discord.Message):
            if resolved.channel.id != message.channel.id:
                return False
            resolved_guild = getattr(resolved, "guild", None)
            if resolved_guild is not None and message.guild is not None and resolved_guild.id != message.guild.id:
                return False
            return resolved.author.id == self.user.id
        try:
            ref_msg = await message.channel.fetch_message(ref.message_id)
        except discord.DiscordException:
            return False
        return ref_msg.author.id == self.user.id

    def _is_direct_mention(self, message: discord.Message) -> bool:
        if self.user is None:
            return False
        if self.user in message.mentions:
            return True
        bot_id = self.user.id
        content = message.content or ""
        return f"<@{bot_id}>" in content or f"<@!{bot_id}>" in content

    async def handle_on_message(self, message: discord.Message) -> None:
        if self.user is None:
            return
        if message.author.bot or message.webhook_id is not None:
            return
        if message.author.id == self.user.id:
            return

        is_dm = isinstance(message.channel, discord.DMChannel)
        trigger_type: str | None = None

        if is_dm:
            self._dm_channels_by_user[message.author.id] = message.channel.id
            if not self.config.allow_owner_dms or message.author.id not in self.config.owner_user_ids:
                return
            await self.mcp_server.store.record_verified_owner_dm(
                str(message.author.id),
                str(message.channel.id),
                str(message.id),
                bot_user_id=str(self.user.id),
            )
            trigger_type = "owner_dm"
        else:
            if not self._can_read_channel(message.channel):
                return
            ch_id = str(message.channel.id)
            auth_id = str(message.author.id)
            is_owner = message.author.id in self.config.owner_user_ids
            rules = await self.mcp_server.store.list_inbound_rules()

            detected_type: str | None = None
            if self._is_direct_mention(message):
                detected_type = "mention"
            elif (
                message.reference is not None
                and message.reference.message_id is not None
                and any(r.event_type in {"reply", "*"} for r in rules)
                and await self._is_reply_to_bot(message)
            ):
                detected_type = "reply"
            elif _is_obvious_question(message.content or ""):
                detected_type = "question"
            else:
                return

            # Mute rules take precedence over allow rules and owner default.
            for rule in rules:
                if rule.mode != "mute":
                    continue
                if rule.channel_id is not None and rule.channel_id != ch_id:
                    continue
                if rule.author_id is not None and rule.author_id != auth_id:
                    continue
                if rule.event_type in {"*", detected_type}:
                    return

            owner_default = is_owner and detected_type == "mention"
            rule_allowed = any(
                rule.mode == "allow"
                and (rule.channel_id is None or rule.channel_id == ch_id)
                and (rule.author_id is None or rule.author_id == auth_id)
                and rule.event_type in {"*", detected_type}
                for rule in rules
            )
            if not (owner_default or rule_allowed):
                return
            trigger_type = detected_type

        guild_id = str(message.guild.id) if message.guild is not None else None
        channel_id = str(message.channel.id)
        reply_id = (
            str(message.reference.message_id)
            if message.reference and message.reference.message_id
            else None
        )
        raw_atts = list(getattr(message, "attachments", None) or [])
        data = {
            "trigger_type": trigger_type,
            "guild_id": guild_id,
            "channel_id": channel_id,
            "message_id": str(message.id),
            "author_id": str(message.author.id),
            "author_name": str(message.author),
            "is_dm": is_dm,
            "reply_to_message_id": reply_id,
            "content_untrusted": message.content or "",
            "attachment_count": len(raw_atts),
            "attachments": [serialize_attachment(att) for att in raw_atts[:MAX_ATTACHMENTS_PER_MESSAGE]],
            "jump_url": message.jump_url,
        }
        delivered = await self.mcp_server.dispatch_event(
            event_name="discord.message.received",
            data=data,
            guild_id=guild_id,
            channel_id=channel_id,
            author_id=str(message.author.id),
            trigger_type=trigger_type,
            is_dm=is_dm,
        )
        if delivered > 0:
            try:
                async with message.channel.typing():
                    pass
            except Exception:
                LOGGER.debug("Best-effort typing pulse failed in channel %s", channel_id, exc_info=True)


class PiDiscordBot(discord.Client):
    """Isolated discord.py client for Pi MCP bridge."""

    def __init__(self, config: PiBridgeConfig, mcp_server: PiMcpServer) -> None:
        super().__init__(intents=build_pi_intents())
        self.controller = PiBridgeController(self, config, mcp_server)

    @property
    def config(self) -> PiBridgeConfig:
        return self.controller.config

    @config.setter
    def config(self, value: PiBridgeConfig) -> None:
        self.controller.config = value

    @property
    def mcp_server(self) -> PiMcpServer:
        return self.controller.mcp_server

    async def on_message(self, message: discord.Message) -> None:
        await self.controller.handle_on_message(message)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.controller, name)
