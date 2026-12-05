from __future__ import annotations

import logging
from typing import Any

import discord

from .config import PiBridgeConfig
from .mcp_server import PiMcpServer, ToolDefinition, ToolPermissionError

LOGGER = logging.getLogger(__name__)

MAX_HISTORY_LIMIT = 50
MAX_CONTENT_LENGTH = 2000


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


def _serialize_message(msg: discord.Message) -> dict[str, Any]:
    guild_id = str(msg.guild.id) if msg.guild is not None else None
    reply_id = str(msg.reference.message_id) if msg.reference and msg.reference.message_id else None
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
        "attachment_count": len(msg.attachments),
        "jump_url": msg.jump_url,
    }


class PiDiscordBot(discord.Client):
    """Isolated discord.py client for Pi MCP bridge."""

    def __init__(self, config: PiBridgeConfig, mcp_server: PiMcpServer) -> None:
        super().__init__(intents=build_pi_intents())
        self.config = config
        self.mcp_server = mcp_server
        self._register_tools()

    def _is_guild_allowed(self, guild_id: int) -> bool:
        if not self.config.allowed_guild_ids:
            return True
        return guild_id in self.config.allowed_guild_ids

    def _is_channel_allowed(self, channel: Any) -> bool:
        guild = getattr(channel, "guild", None)
        if guild is not None and not self._is_guild_allowed(guild.id):
            return False
        if self.config.allowed_channel_ids and channel.id not in self.config.allowed_channel_ids:
            return False
        return True

    def _get_allowed_guild(self, guild_id: int) -> discord.Guild:
        if not self._is_guild_allowed(guild_id):
            raise ToolPermissionError(f"Guild {guild_id} is not in PI_ALLOWED_GUILD_IDS.")
        guild = self.get_guild(guild_id)
        if guild is None:
            raise ValueError(f"Guild {guild_id} not found in bot cache.")
        return guild

    async def _get_allowed_channel(self, channel_id: int) -> Any:
        if self.config.allowed_channel_ids and channel_id not in self.config.allowed_channel_ids:
            raise ToolPermissionError(f"Channel {channel_id} is not in PI_ALLOWED_CHANNEL_IDS.")
        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except discord.DiscordException as exc:
                raise ValueError(f"Could not resolve channel {channel_id}: {exc}") from exc
        if isinstance(channel, (discord.DMChannel, discord.GroupChannel)) or getattr(channel, "guild", None) is None:
            raise ToolPermissionError("Direct message channels are not accessible via guild channel tools.")
        if not self._is_channel_allowed(channel):
            raise ToolPermissionError(f"Channel {channel_id} is outside allowed scope.")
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
                description="List channels in an allowed Discord server.",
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
                description="Read bounded message history from an allowed channel with cursor pagination.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_HISTORY_LIMIT},
                        "before": {"type": "string"},
                        "after": {"type": "string"},
                    },
                    "required": ["channel_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_messages,
        )
        self.mcp_server.register_tool(
            ToolDefinition(
                name="discord_get_message",
                description="Fetch a single message by ID from an allowed channel.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "message_id": {"type": "string"},
                    },
                    "required": ["channel_id", "message_id"],
                    "additionalProperties": False,
                },
                read_only=True,
            ),
            self.tool_get_message,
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
                description="Read settings/metadata for an allowed Discord channel.",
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
                description="List roles in an allowed Discord server.",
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
                description="Send or reply to a message in an allowed channel (requires PI_WRITES_ENABLED=true; mass mentions disabled).",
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
                name="discord_manage_member_role",
                description="Assign or remove an explicitly allowed manageable role (requires PI_WRITES_ENABLED=true and PI_ADMIN_ENABLED=true).",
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
                name="discord_edit_channel_metadata",
                description="Edit topic or slowmode on an explicitly editable channel (requires PI_WRITES_ENABLED=true and PI_ADMIN_ENABLED=true).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "topic": {"type": "string"},
                        "slowmode_delay": {"type": "integer", "minimum": 0, "maximum": 21600},
                    },
                    "required": ["channel_id"],
                    "additionalProperties": False,
                },
                read_only=False,
            ),
            self.tool_edit_channel_metadata,
        )

    async def tool_list_guilds(self, _args: dict[str, Any]) -> dict[str, Any]:
        guilds = [
            {
                "guild_id": str(g.id),
                "name": g.name,
                "member_count": g.member_count,
            }
            for g in self.guilds
            if self._is_guild_allowed(g.id)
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
            if self._is_channel_allowed(ch)
        ]
        return {"guild_id": str(guild.id), "channels": channels}

    async def tool_get_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        channel = await self._get_allowed_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError(f"Channel {channel_id} is not messageable.")

        raw_limit = args.get("limit", 20)
        if not isinstance(raw_limit, int) or not (1 <= raw_limit <= MAX_HISTORY_LIMIT):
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
        if before_obj is not None and after_obj is not None:
            raise ValueError("Specify at most one of 'before' or 'after'.")

        messages: list[dict[str, Any]] = []
        async for msg in channel.history(limit=raw_limit, before=before_obj, after=after_obj):
            messages.append(_serialize_message(msg))

        return {
            "channel_id": str(channel_id),
            "messages": messages,
            "next_before": messages[-1]["message_id"] if messages else None,
            "next_after": messages[0]["message_id"] if messages else None,
        }

    async def tool_get_message(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        message_id = _parse_snowflake(args.get("message_id"), "message_id")
        channel = await self._get_allowed_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError(f"Channel {channel_id} is not messageable.")
        msg = await channel.fetch_message(message_id)
        return {"message": _serialize_message(msg)}

    async def tool_get_guild_settings(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)
        return {
            "guild_id": str(guild.id),
            "name": guild.name,
            "description": guild.description,
            "verification_level": str(guild.verification_level),
            "preferred_locale": str(guild.preferred_locale),
            "afk_timeout": guild.afk_timeout,
            "system_channel_id": str(guild.system_channel.id) if guild.system_channel else None,
            "rules_channel_id": str(guild.rules_channel.id) if guild.rules_channel else None,
        }

    async def tool_get_channel_settings(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        channel = await self._get_allowed_channel(channel_id)
        return {
            "channel_id": str(channel.id),
            "guild_id": str(channel.guild.id) if getattr(channel, "guild", None) else None,
            "name": getattr(channel, "name", None),
            "type": str(channel.type),
            "topic": getattr(channel, "topic", None),
            "nsfw": bool(getattr(channel, "nsfw", False)),
            "slowmode_delay": getattr(channel, "slowmode_delay", None),
            "category_id": str(channel.category_id) if getattr(channel, "category_id", None) else None,
        }

    async def tool_list_roles(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        guild = self._get_allowed_guild(guild_id)
        roles = [
            {
                "role_id": str(role.id),
                "name": role.name,
                "position": role.position,
                "hoist": role.hoist,
                "mentionable": role.mentionable,
                "managed": role.managed,
                "is_admin": bool(role.permissions.administrator),
            }
            for role in guild.roles
        ]
        return {"guild_id": str(guild.id), "roles": roles}

    async def tool_send_message(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.config.writes_enabled:
            raise ToolPermissionError("Message sending is disabled (PI_WRITES_ENABLED=false).")

        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        channel = await self._get_allowed_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError(f"Channel {channel_id} is not messageable.")

        content = args.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-empty string.")
        if len(content) > MAX_CONTENT_LENGTH:
            raise ValueError(f"content exceeds {MAX_CONTENT_LENGTH} characters.")

        reference: discord.MessageReference | None = None
        if "reply_to_message_id" in args and args["reply_to_message_id"] is not None:
            reply_id = _parse_snowflake(args["reply_to_message_id"], "reply_to_message_id")
            reference = discord.MessageReference(message_id=reply_id, channel_id=channel_id)

        allowed_mentions = discord.AllowedMentions(
            everyone=False,
            roles=False,
            users=True,
            replied_user=True,
        )
        sent = await channel.send(
            content=content,
            reference=reference,
            allowed_mentions=allowed_mentions,
        )
        return {"sent": _serialize_message(sent)}

    async def tool_manage_member_role(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.config.writes_enabled or not self.config.admin_enabled:
            raise ToolPermissionError(
                "Scoped admin tools are disabled (require PI_WRITES_ENABLED=true and PI_ADMIN_ENABLED=true)."
            )
        guild_id = _parse_snowflake(args.get("guild_id"), "guild_id")
        user_id = _parse_snowflake(args.get("user_id"), "user_id")
        role_id = _parse_snowflake(args.get("role_id"), "role_id")
        action = args.get("action")
        if action not in {"add", "remove"}:
            raise ValueError("action must be 'add' or 'remove'.")

        if role_id not in self.config.manageable_role_ids:
            raise ToolPermissionError(f"Role {role_id} is not in PI_MANAGEABLE_ROLE_IDS.")

        guild = self._get_allowed_guild(guild_id)
        role = guild.get_role(role_id)
        if role is None:
            raise ValueError(f"Role {role_id} not found in guild {guild_id}.")
        if role.is_default() or role.managed:
            raise ToolPermissionError("Cannot manage @everyone or integration-managed roles.")
        perms = role.permissions
        if (
            perms.administrator
            or perms.manage_guild
            or perms.manage_roles
            or perms.manage_webhooks
            or perms.ban_members
            or perms.kick_members
        ):
            raise ToolPermissionError("Cannot manage roles with elevated administrative/moderation permissions.")

        member = guild.get_member(user_id)
        if member is None:
            member = await guild.fetch_member(user_id)
        if member.bot:
            raise ToolPermissionError("Refusing to modify roles on bot accounts.")

        if action == "add":
            await member.add_roles(role, reason="pi_bridge scoped role assignment")
        else:
            await member.remove_roles(role, reason="pi_bridge scoped role removal")

        return {
            "guild_id": str(guild.id),
            "user_id": str(member.id),
            "role_id": str(role.id),
            "action": action,
            "ok": True,
        }

    async def tool_edit_channel_metadata(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.config.writes_enabled or not self.config.admin_enabled:
            raise ToolPermissionError(
                "Scoped admin tools are disabled (require PI_WRITES_ENABLED=true and PI_ADMIN_ENABLED=true)."
            )
        channel_id = _parse_snowflake(args.get("channel_id"), "channel_id")
        if channel_id not in self.config.editable_channel_ids:
            raise ToolPermissionError(f"Channel {channel_id} is not in PI_EDITABLE_CHANNEL_IDS.")

        channel = await self._get_allowed_channel(channel_id)
        edit_kwargs: dict[str, Any] = {}
        if "topic" in args and args["topic"] is not None:
            topic = args["topic"]
            if not isinstance(topic, str) or len(topic) > 1024:
                raise ValueError("topic must be a string up to 1024 characters.")
            edit_kwargs["topic"] = topic
        if "slowmode_delay" in args and args["slowmode_delay"] is not None:
            delay = args["slowmode_delay"]
            if not isinstance(delay, int) or not (0 <= delay <= 21600):
                raise ValueError("slowmode_delay must be an integer between 0 and 21600.")
            edit_kwargs["slowmode_delay"] = delay

        if not edit_kwargs:
            raise ValueError("At least one of 'topic' or 'slowmode_delay' must be provided.")

        await channel.edit(**edit_kwargs, reason="pi_bridge scoped channel metadata edit")
        return {
            "channel_id": str(channel_id),
            "updated": sorted(edit_kwargs.keys()),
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

    async def on_message(self, message: discord.Message) -> None:
        if self.user is None:
            return
        if message.author.bot or message.webhook_id is not None:
            return
        if message.author.id == self.user.id:
            return

        is_dm = isinstance(message.channel, discord.DMChannel)
        trigger_type: str | None = None

        if is_dm:
            if not self.config.allow_owner_dms or message.author.id not in self.config.owner_user_ids:
                return
            trigger_type = "owner_dm"
        else:
            if not self._is_channel_allowed(message.channel):
                return
            if self._is_direct_mention(message):
                trigger_type = "mention"
            elif await self._is_reply_to_bot(message):
                trigger_type = "reply"
            else:
                return

        guild_id = str(message.guild.id) if message.guild is not None else None
        channel_id = str(message.channel.id)
        reply_id = (
            str(message.reference.message_id)
            if message.reference and message.reference.message_id
            else None
        )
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
            "attachment_count": len(message.attachments),
            "jump_url": message.jump_url,
        }
        await self.mcp_server.dispatch_event(
            event_name="discord.message.received",
            data=data,
            guild_id=guild_id,
            channel_id=channel_id,
            author_id=str(message.author.id),
            trigger_type=trigger_type,
            is_dm=is_dm,
        )
