from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any, Sequence

import discord

from .commands import get_authoritative_guild_id, is_bot_owner, is_management_guild
from .giveaway_store import (
    DrawResult,
    GiveawayRecord,
    GiveawayStore,
    RedrawResult,
    normalize_required_role_ids,
)

LOGGER = logging.getLogger(__name__)

MIN_GIVEAWAY_DURATION_SECONDS = 5
MAX_GIVEAWAY_DURATION_SECONDS = 90 * 86400  # 90 days
MAX_PRIZE_LENGTH = 500
MAX_GIVEAWAY_WINNERS = 25
POLL_CAP_SECONDS = 60.0

_DURATION_FULL_RE = re.compile(r"^\s*(?:\d+\s*[wdhms]\s*)+$", re.IGNORECASE)
_DURATION_TOKEN_RE = re.compile(r"(\d+)\s*([wdhms])", re.IGNORECASE)
_UNIT_SECONDS = {
    "w": 7 * 86400,
    "d": 86400,
    "h": 3600,
    "m": 60,
    "s": 1,
}


def parse_duration(raw: str) -> timedelta:
    """Parse durations like '3d', '12h', '30m', '1d12h' into a bounded timedelta."""
    text = (raw or "").strip()
    if not text or not _DURATION_FULL_RE.match(text):
        raise ValueError("Enter a valid duration like `3d`, `12h`, `30m`, or `1d12h`.")

    total_seconds = 0
    for amount_str, unit in _DURATION_TOKEN_RE.findall(text):
        total_seconds += int(amount_str) * _UNIT_SECONDS[unit.lower()]

    if total_seconds < MIN_GIVEAWAY_DURATION_SECONDS:
        raise ValueError(f"Duration must be at least {MIN_GIVEAWAY_DURATION_SECONDS} seconds.")
    if total_seconds > MAX_GIVEAWAY_DURATION_SECONDS:
        raise ValueError("Duration cannot exceed 90 days.")
    return timedelta(seconds=total_seconds)


def _discord_ts(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def effective_required_role_ids(giveaway: GiveawayRecord) -> tuple[int, ...]:
    """Return deduplicated required role IDs, supporting legacy single-role records."""
    return normalize_required_role_ids(
        giveaway.required_role_ids,
        required_role_id=giveaway.required_role_id,
    )


def format_required_roles(role_ids: Sequence[int]) -> str:
    """Format 1–3 required role mentions in natural OR phrasing."""
    mentions = [f"<@&{rid}>" for rid in role_ids]
    if not mentions:
        return ""
    if len(mentions) == 1:
        return mentions[0]
    if len(mentions) == 2:
        return f"{mentions[0]} or {mentions[1]}"
    return f"{', '.join(mentions[:-1])}, or {mentions[-1]}"


def _add_required_roles_field(embed: discord.Embed, giveaway: GiveawayRecord) -> None:
    role_ids = effective_required_role_ids(giveaway)
    if not role_ids:
        return
    if len(role_ids) == 1:
        embed.add_field(name="Required Role", value=f"<@&{role_ids[0]}>", inline=False)
    else:
        embed.add_field(
            name="Required Roles (any one)",
            value=format_required_roles(role_ids),
            inline=False,
        )


def _member_has_role(member: Any, role_id: int) -> bool:
    roles = getattr(member, "roles", None)
    if roles is None:
        return False
    return any(getattr(role, "id", None) == role_id for role in roles)


async def resolve_member_has_any_role(
    interaction: discord.Interaction,
    role_ids: Sequence[int],
) -> bool:
    """Verify guild member holds at least one required role, falling back to fetch_member if needed."""
    if not role_ids:
        return True
    user = getattr(interaction, "user", None)
    if user is None:
        return False
    if hasattr(user, "roles"):
        return any(_member_has_role(user, rid) for rid in role_ids)

    guild = getattr(interaction, "guild", None)
    if guild is None:
        return False
    get_member = getattr(guild, "get_member", None)
    member = get_member(user.id) if callable(get_member) else None
    if member is None:
        fetch_member = getattr(guild, "fetch_member", None)
        if callable(fetch_member):
            try:
                member = await fetch_member(user.id)
            except discord.DiscordException:
                return False
    if member is None:
        return False
    return any(_member_has_role(member, rid) for rid in role_ids)


async def resolve_member_has_role(
    interaction: discord.Interaction,
    role_id: int,
) -> bool:
    """Verify guild member role possession, falling back to fetch_member if needed."""
    return await resolve_member_has_any_role(interaction, (role_id,))


def build_active_giveaway_embed(giveaway: GiveawayRecord) -> discord.Embed:
    """Build the public embed for a live giveaway."""
    end_ts = _discord_ts(giveaway.ends_at)
    embed = discord.Embed(
        title="🎉 Giveaway",
        description=f"**{giveaway.prize}**",
        color=discord.Color.gold(),
    )
    embed.add_field(name="Ends", value=f"<t:{end_ts}:R> (<t:{end_ts}:F>)", inline=False)
    embed.add_field(name="Winners", value=str(giveaway.winner_count), inline=True)
    embed.add_field(name="Host", value=f"<@{giveaway.host_user_id}>", inline=True)
    if giveaway.donor_user_id is not None:
        embed.add_field(name="Donor", value=f"<@{giveaway.donor_user_id}>", inline=True)
    _add_required_roles_field(embed, giveaway)
    embed.set_footer(text=f"Giveaway #{giveaway.id} · Click Join below to enter")
    return embed


def build_closed_giveaway_embed(result: DrawResult) -> discord.Embed:
    """Build the updated embed once a giveaway has closed and been drawn."""
    giveaway = result.giveaway
    closed_dt = giveaway.closed_at or giveaway.ends_at
    closed_ts = _discord_ts(closed_dt)

    if result.active_winners:
        winner_text = ", ".join(f"<@{w.user_id}>" for w in result.active_winners)
        if len(winner_text) > 1024:
            winner_text = "\n".join(f"• <@{w.user_id}>" for w in result.active_winners)[:1024]
    else:
        winner_text = "No valid entries"

    embed = discord.Embed(
        title="🎉 Giveaway Ended",
        description=f"**{giveaway.prize}**",
        color=discord.Color.green() if result.active_winners else discord.Color.light_grey(),
    )
    winner_label = "Winner" if len(result.active_winners) <= 1 else "Winners"
    embed.add_field(name=winner_label, value=winner_text, inline=False)
    embed.add_field(name="Entries", value=str(result.entrant_count), inline=True)
    embed.add_field(name="Ended", value=f"<t:{closed_ts}:R> (<t:{closed_ts}:F>)", inline=True)
    embed.add_field(name="Host", value=f"<@{giveaway.host_user_id}>", inline=True)
    if giveaway.donor_user_id is not None:
        embed.add_field(name="Donor", value=f"<@{giveaway.donor_user_id}>", inline=True)
    _add_required_roles_field(embed, giveaway)
    embed.set_footer(text=f"Giveaway #{giveaway.id} · Ended")
    return embed


def build_winner_announcement_content(result: DrawResult) -> tuple[str, discord.AllowedMentions]:
    """Build the new reply text and AllowedMentions for initial winner announcement."""
    giveaway = result.giveaway
    if not result.active_winners:
        content = (
            f"Giveaway **#{giveaway.id}** (**{giveaway.prize}**) ended with **0** entries — "
            "no winner could be drawn."
        )
        return content, discord.AllowedMentions.none()

    winner_mentions = ", ".join(f"<@{w.user_id}>" for w in result.active_winners)
    shortfall = ""
    if len(result.active_winners) < giveaway.winner_count:
        shortfall = (
            f" ({len(result.active_winners)} of {giveaway.winner_count} winner slots filled — "
            "not enough entries for all slots)"
        )
    content = (
        f"🎉 Congratulations {winner_mentions}! You won **{giveaway.prize}**!{shortfall}\n"
        f"Entrants: **{result.entrant_count}** · Giveaway #{giveaway.id}"
    )
    allowed = discord.AllowedMentions(
        everyone=False,
        roles=False,
        users=[discord.Object(id=w.user_id) for w in result.active_winners],
        replied_user=False,
    )
    return content, allowed


def build_redraw_announcement_content(result: RedrawResult) -> tuple[str, discord.AllowedMentions]:
    """Build the clearly labeled NEW 'Redraw' reply text and AllowedMentions."""
    assert result.giveaway is not None
    assert result.replaced_user_id is not None
    assert result.replacement_user_id is not None
    giveaway = result.giveaway
    lines = [
        f"🔄 **Redraw** — Giveaway #{giveaway.id} (**{giveaway.prize}**)",
        f"Replacement winner: <@{result.replacement_user_id}> (replacing <@{result.replaced_user_id}>)",
    ]
    if len(result.active_winners) > 1:
        current = ", ".join(f"<@{w.user_id}>" for w in result.active_winners)
        lines.append(f"Current winners: {current}")
    lines.append(f"Entrants: **{result.entrant_count}**")

    allowed = discord.AllowedMentions(
        everyone=False,
        roles=False,
        users=[discord.Object(id=result.replacement_user_id)],
        replied_user=False,
    )
    return "\n".join(lines), allowed


class GiveawayJoinButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"pak_giveaway:join:(?P<id>\d+)",
):
    """Persistent Join button routed via discord.py DynamicItem across restarts."""

    def __init__(self, giveaway_id: int, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="Join",
                style=discord.ButtonStyle.primary,
                emoji="🎉",
                custom_id=f"pak_giveaway:join:{giveaway_id}",
                disabled=disabled,
            )
        )
        self.giveaway_id = giveaway_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> "GiveawayJoinButton":
        return cls(int(match.group("id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        if getattr(interaction.user, "bot", False):
            return

        bot = interaction.client
        guild_id = getattr(interaction, "guild_id", None)
        if guild_id is None or not is_management_guild(bot, guild_id):
            await interaction.response.send_message(
                "Giveaways are not enabled in this server.",
                ephemeral=True,
            )
            return

        store: GiveawayStore | None = getattr(bot, "giveaway_store", None)
        if store is None or not store.connected:
            await interaction.response.send_message(
                "Giveaways are unavailable right now (database offline).",
                ephemeral=True,
            )
            return

        giveaway = await store.get_giveaway(self.giveaway_id, guild_id=guild_id)
        if giveaway is None:
            await interaction.response.send_message(
                "This giveaway no longer exists.",
                ephemeral=True,
            )
            return

        now_utc = datetime.now(timezone.utc)
        ends_at = giveaway.ends_at if giveaway.ends_at.tzinfo else giveaway.ends_at.replace(tzinfo=timezone.utc)
        service: GiveawayService | None = getattr(bot, "giveaway_service", None)
        if giveaway.status != "active" or ends_at <= now_utc:
            if service is not None:
                service.notify()
            await interaction.response.send_message(
                "This giveaway has already ended.",
                ephemeral=True,
            )
            return

        required_role_ids = effective_required_role_ids(giveaway)
        if required_role_ids and not is_bot_owner(bot, interaction.user):
            has_role = await resolve_member_has_any_role(interaction, required_role_ids)
            if not has_role:
                if len(required_role_ids) == 1:
                    msg = f"You need the <@&{required_role_ids[0]}> role to enter this giveaway."
                else:
                    msg = (
                        "You need one of these roles to enter this giveaway: "
                        f"{format_required_roles(required_role_ids)}."
                    )
                await interaction.response.send_message(
                    msg,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

        join_res = await store.join_giveaway(self.giveaway_id, guild_id, interaction.user.id)
        if join_res.outcome == "joined":
            await interaction.response.send_message(
                f"You're entered in **{giveaway.prize}**! (Entries: **{join_res.entry_count}**)",
                view=GiveawayLeaveView(self.giveaway_id),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if join_res.outcome == "already_entered":
            await interaction.response.send_message(
                f"You're already entered in **{giveaway.prize}**! (Entries: **{join_res.entry_count}**)",
                view=GiveawayLeaveView(self.giveaway_id),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if join_res.outcome == "ended":
            if service is not None:
                service.notify()
            await interaction.response.send_message(
                "This giveaway has already ended.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "This giveaway no longer exists.",
            ephemeral=True,
        )


class GiveawayLeaveButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"pak_giveaway:leave:(?P<id>\d+)",
):
    """Persistent Leave giveaway button attached to private entry confirmations."""

    def __init__(self, giveaway_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Leave giveaway",
                style=discord.ButtonStyle.secondary,
                custom_id=f"pak_giveaway:leave:{giveaway_id}",
            )
        )
        self.giveaway_id = giveaway_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> "GiveawayLeaveButton":
        return cls(int(match.group("id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        if getattr(interaction.user, "bot", False):
            return

        bot = interaction.client
        guild_id = getattr(interaction, "guild_id", None)
        if guild_id is None or not is_management_guild(bot, guild_id):
            await interaction.response.send_message(
                "Giveaways are not enabled in this server.",
                ephemeral=True,
            )
            return

        store: GiveawayStore | None = getattr(bot, "giveaway_store", None)
        if store is None or not store.connected:
            await interaction.response.send_message(
                "Giveaways are unavailable right now (database offline).",
                ephemeral=True,
            )
            return

        leave_res = await store.leave_giveaway(self.giveaway_id, guild_id, interaction.user.id)
        if leave_res.outcome == "left":
            await interaction.response.edit_message(
                content="You left the giveaway.",
                view=None,
            )
            return
        if leave_res.outcome == "not_entered":
            await interaction.response.edit_message(
                content="You are not entered in this giveaway.",
                view=None,
            )
            return
        if leave_res.outcome == "ended":
            service: GiveawayService | None = getattr(bot, "giveaway_service", None)
            if service is not None:
                service.notify()
            await interaction.response.send_message(
                "This giveaway has already ended.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "This giveaway no longer exists.",
            ephemeral=True,
        )


class GiveawayLeaveView(discord.ui.View):
    """Private confirmation view holding only the Leave giveaway button."""

    def __init__(self, giveaway_id: int) -> None:
        super().__init__(timeout=None)
        self.add_item(GiveawayLeaveButton(giveaway_id))


class GiveawayJoinView(discord.ui.View):
    """View holding the single Join button for a giveaway message."""

    def __init__(self, giveaway_id: int, *, disabled: bool = False) -> None:
        super().__init__(timeout=None)
        self.add_item(GiveawayJoinButton(giveaway_id, disabled=disabled))


class GiveawayService:
    """Handles scheduled closing, restart recovery, announcements, and manual redraws."""

    def __init__(self, bot: Any, store: GiveawayStore) -> None:
        self.bot = bot
        self.store = store
        self._wakeup_event = asyncio.Event()
        self._process_lock = asyncio.Lock()

    def notify(self) -> None:
        self._wakeup_event.set()

    def _scoped_guild_id(self) -> int | None:
        return get_authoritative_guild_id(self.bot, None)

    async def _resolve_channel(self, channel_id: int) -> Any | None:
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.DiscordException as exc:
                LOGGER.warning("Could not resolve giveaway channel %s: %s", channel_id, exc)
                return None
        return channel

    async def _update_original_message(self, result: DrawResult) -> None:
        giveaway = result.giveaway
        if giveaway.message_id is None:
            return
        channel = await self._resolve_channel(giveaway.channel_id)
        if channel is None:
            return

        embed = build_closed_giveaway_embed(result)
        view = GiveawayJoinView(giveaway.id, disabled=True)
        get_partial = getattr(channel, "get_partial_message", None)
        if callable(get_partial):
            target = get_partial(giveaway.message_id)
            edit_fn = getattr(target, "edit", None)
        else:
            fetch_msg = getattr(channel, "fetch_message", None)
            if not callable(fetch_msg):
                return
            try:
                target = await fetch_msg(giveaway.message_id)
            except discord.DiscordException as exc:
                LOGGER.warning("Could not fetch giveaway message %s: %s", giveaway.message_id, exc)
                return
            edit_fn = getattr(target, "edit", None)

        if not callable(edit_fn):
            return
        try:
            await edit_fn(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            LOGGER.warning("Could not edit closed giveaway message %s: %s", giveaway.message_id, exc)

    async def _send_channel_reply(
        self,
        giveaway: GiveawayRecord,
        content: str,
        allowed_mentions: discord.AllowedMentions,
    ) -> bool:
        """Send a reply to the giveaway message. Returns True if delivered or permanently undeliverable."""
        channel = await self._resolve_channel(giveaway.channel_id)
        if channel is None or not callable(getattr(channel, "send", None)):
            return False

        reference = (
            discord.MessageReference(
                message_id=giveaway.message_id,
                channel_id=giveaway.channel_id,
                fail_if_not_exists=False,
            )
            if giveaway.message_id is not None
            else None
        )
        try:
            await channel.send(
                content=content,
                reference=reference,
                allowed_mentions=allowed_mentions,
            )
            return True
        except (discord.NotFound, discord.Forbidden) as exc:
            LOGGER.error(
                "Permanent Discord failure sending giveaway #%s announcement to channel %s: %s",
                giveaway.id,
                giveaway.channel_id,
                exc,
            )
            return True
        except discord.DiscordException as exc:
            LOGGER.warning(
                "Transient Discord error sending giveaway #%s announcement to channel %s: %s",
                giveaway.id,
                giveaway.channel_id,
                exc,
            )
            return False

    async def _deliver_draw_result(self, result: DrawResult) -> None:
        await self._update_original_message(result)
        content, allowed = build_winner_announcement_content(result)
        delivered = await self._send_channel_reply(result.giveaway, content, allowed)
        if delivered:
            await self.store.mark_giveaway_announced(result.giveaway.id)

    async def process_pending_once(self) -> int:
        """Deliver unannounced draws and close/draw any overdue active giveaways."""
        if not self.store.connected:
            return 0
        scoped_gid = self._scoped_guild_id()
        processed = 0

        async with self._process_lock:
            unannounced = await self.store.list_unannounced_giveaways(guild_id=scoped_gid)
            for giveaway in unannounced:
                existing = await self.store.get_draw_result(giveaway.id, guild_id=giveaway.guild_id)
                if existing is not None:
                    await self._deliver_draw_result(existing)
                    processed += 1

            due = await self.store.list_due_giveaways(guild_id=scoped_gid)
            for giveaway in due:
                result = await self.store.close_and_draw_giveaway(giveaway.id)
                if result is None:
                    continue
                await self._deliver_draw_result(result)
                processed += 1

        return processed

    async def redraw_winner(
        self,
        giveaway_id: int,
        *,
        guild_id: int,
        replaced_user_id: int,
    ) -> RedrawResult:
        """Perform a manual redraw, update the giveaway embed, and send a NEW 'Redraw' reply."""
        result = await self.store.redraw_giveaway_winner(
            giveaway_id,
            guild_id=guild_id,
            replaced_user_id=replaced_user_id,
        )
        if result.outcome != "redrawn" or result.giveaway is None:
            return result

        draw_view = DrawResult(
            giveaway=result.giveaway,
            active_winners=result.active_winners,
            entrant_count=result.entrant_count,
        )
        await self._update_original_message(draw_view)
        content, allowed = build_redraw_announcement_content(result)
        await self._send_channel_reply(result.giveaway, content, allowed)
        return result

    async def run_forever(self) -> None:
        LOGGER.info("Giveaway scheduler loop started.")
        while True:
            self._wakeup_event.clear()
            timeout = POLL_CAP_SECONDS
            try:
                await self.process_pending_once()
                next_due = await self.store.get_next_active_deadline(guild_id=self._scoped_guild_id())
                if next_due is not None:
                    _, seconds_left = next_due
                    timeout = max(0.25, min(seconds_left + 0.05, POLL_CAP_SECONDS))
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Giveaway scheduler cycle failed.")

            try:
                await asyncio.wait_for(self._wakeup_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
