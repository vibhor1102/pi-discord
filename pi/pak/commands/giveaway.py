from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from ..giveaway_service import (
    MAX_GIVEAWAY_WINNERS,
    MAX_PRIZE_LENGTH,
    GiveawayJoinView,
    GiveawayService,
    build_active_giveaway_embed,
    format_required_roles,
    parse_duration,
)
from ..giveaway_store import GiveawayRecord, GiveawayStore, GiveawayWinner, RedrawResult
from . import is_bot_owner, is_management_guild

if TYPE_CHECKING:
    pass

_MESSAGE_LINK_RE = re.compile(r"/channels/\d+/\d+/(\d+)/?$")
_USER_MENTION_RE = re.compile(r"^<@!?(\d+)>$")


def is_giveaway_organizer(bot: Any, user: Any, guild: Any) -> bool:
    """Allow configured owner, guild owner, or trusted organizer perms (Administrator, Manage Server, Manage Events)."""
    if user is None or guild is None:
        return False
    user_id = getattr(user, "id", None)
    if is_bot_owner(bot, user):
        return True
    if isinstance(user_id, int) and getattr(guild, "owner_id", None) == user_id:
        return True
    perms = getattr(user, "guild_permissions", None)
    if perms is None:
        return False
    return bool(
        getattr(perms, "administrator", False)
        or getattr(perms, "manage_guild", False)
        or getattr(perms, "manage_events", False)
    )


def can_redraw_giveaway(bot: Any, user: Any, guild: Any, giveaway: GiveawayRecord) -> bool:
    """Allow the giveaway host or a trusted organizer."""
    user_id = getattr(user, "id", None)
    if isinstance(user_id, int) and user_id == giveaway.host_user_id:
        return True
    return is_giveaway_organizer(bot, user, guild)


def _parse_giveaway_ref(raw: str) -> tuple[str, int] | None:
    text = (raw or "").strip()
    if not text:
        return None
    link_match = _MESSAGE_LINK_RE.search(text)
    if link_match:
        return ("message_id", int(link_match.group(1)))
    cleaned = text.lstrip("#").strip()
    if cleaned.isdigit() and int(cleaned) > 0:
        val = int(cleaned)
        # Discord snowflake IDs are >= 17 digits; giveaway IDs are small sequences.
        if len(cleaned) >= 16:
            return ("message_id", val)
        return ("id", val)
    return None


def _parse_user_id(raw: str) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    mention = _USER_MENTION_RE.match(text)
    if mention:
        return int(mention.group(1))
    if text.isdigit() and int(text) > 0:
        return int(text)
    return None


def _winner_option_label(guild: Any, winner: GiveawayWinner) -> str:
    member = guild.get_member(winner.user_id) if guild is not None and hasattr(guild, "get_member") else None
    if member is not None:
        display = getattr(member, "display_name", None) or getattr(member, "name", str(winner.user_id))
        username = getattr(member, "name", None)
        if username and username != display:
            return f"Slot {winner.slot}: {display} (@{username})"[:100]
        return f"Slot {winner.slot}: {display}"[:100]
    return f"Slot {winner.slot}: User {winner.user_id}"[:100]


def _format_redraw_feedback(result: RedrawResult) -> str:
    if result.outcome == "redrawn":
        assert result.giveaway is not None
        return (
            f"Redrew winner for giveaway **#{result.giveaway.id}** (**{result.giveaway.prize}**) "
            f"in <#{result.giveaway.channel_id}>: "
            f"<@{result.replacement_user_id}> replaces <@{result.replaced_user_id}>."
        )
    if result.outcome == "no_eligible_entrants":
        return (
            f"No eligible entrants remain to replace <@{result.replaced_user_id}> "
            f"(all **{result.entrant_count}** entrant(s) have already been selected)."
        )
    if result.outcome == "winner_not_active":
        return "That user is no longer an active winner for this giveaway."
    if result.outcome == "not_drawn":
        return "This giveaway has not closed yet."
    return "Giveaway not found."


class RedrawWinnerSelect(discord.ui.Select):
    def __init__(self, parent_view: "RedrawWinnerSelectView", options: list[discord.SelectOption]) -> None:
        super().__init__(
            placeholder="Select the winner to replace...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.parent_view.on_pick(interaction, int(self.values[0]))


class RedrawWinnerSelectView(discord.ui.View):
    """Ephemeral selector shown when /giveaway redraw is run on a multi-winner giveaway without `winner`."""

    def __init__(
        self,
        *,
        author_id: int,
        giveaway: GiveawayRecord,
        active_winners: tuple[GiveawayWinner, ...],
        service: GiveawayService,
        guild: Any,
    ) -> None:
        super().__init__(timeout=120)
        self.author_id = author_id
        self.giveaway = giveaway
        self.service = service
        options = [
            discord.SelectOption(
                label=_winner_option_label(guild, w),
                value=str(w.user_id),
                description=f"User ID {w.user_id}"[:100],
            )
            for w in active_winners[:MAX_GIVEAWAY_WINNERS]
        ]
        self.add_item(RedrawWinnerSelect(self, options))

    async def on_pick(self, interaction: discord.Interaction, picked_user_id: int) -> None:
        if interaction.user.id != self.author_id and not is_bot_owner(interaction.client, interaction.user):
            await interaction.response.send_message(
                "Only the person who ran `/giveaway redraw` can choose a winner.",
                ephemeral=True,
            )
            return
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True  # type: ignore[attr-defined]
        await interaction.response.defer()
        result = await self.service.redraw_winner(
            self.giveaway.id,
            guild_id=self.giveaway.guild_id,
            replaced_user_id=picked_user_id,
        )
        await interaction.edit_original_response(
            content=_format_redraw_feedback(result),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def autocomplete_redraw_giveaway(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    bot = interaction.client
    guild_id = getattr(interaction, "guild_id", None)
    if guild_id is None or not is_management_guild(bot, guild_id):
        return []
    store: GiveawayStore | None = getattr(bot, "giveaway_store", None)
    if store is None or not store.connected:
        return []

    user = getattr(interaction, "user", None)
    is_org = is_giveaway_organizer(bot, user, getattr(interaction, "guild", None))
    host_filter = None if is_org else getattr(user, "id", None)
    if not is_org and host_filter is None:
        return []

    summaries = await store.list_redrawable_giveaways(
        guild_id,
        host_user_id=host_filter,
        limit=25,
    )
    q = (current or "").strip().lower().lstrip("#")
    choices: list[app_commands.Choice[str]] = []
    for item in summaries:
        if q and q not in str(item.id) and q not in item.prize.lower():
            continue
        suffix = f"({item.active_winner_count} winner{'s' if item.active_winner_count != 1 else ''})"
        label = f"#{item.id} · {item.prize[:55]} {suffix}"[:100]
        choices.append(app_commands.Choice(name=label, value=str(item.id)))
    return choices[:25]


async def autocomplete_redraw_winner(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    bot = interaction.client
    guild_id = getattr(interaction, "guild_id", None)
    if guild_id is None or not is_management_guild(bot, guild_id):
        return []
    store: GiveawayStore | None = getattr(bot, "giveaway_store", None)
    if store is None or not store.connected:
        return []

    namespace = getattr(interaction, "namespace", None)
    raw_giveaway = getattr(namespace, "giveaway", None) if namespace is not None else None
    if not raw_giveaway:
        return []
    ref = _parse_giveaway_ref(str(raw_giveaway))
    if ref is None:
        return []

    kind, value = ref
    giveaway = (
        await store.get_giveaway(value, guild_id=guild_id)
        if kind == "id"
        else await store.get_giveaway_by_message(value, guild_id=guild_id)
    )
    if giveaway is None or giveaway.status != "drawn":
        return []
    if not can_redraw_giveaway(bot, getattr(interaction, "user", None), getattr(interaction, "guild", None), giveaway):
        return []

    draw_res = await store.get_draw_result(giveaway.id, guild_id=guild_id)
    if draw_res is None:
        return []

    guild = getattr(interaction, "guild", None)
    q = (current or "").strip().lower()
    choices: list[app_commands.Choice[str]] = []
    for winner in draw_res.active_winners:
        label = _winner_option_label(guild, winner)
        if q and q not in label.lower() and q not in str(winner.user_id):
            continue
        choices.append(app_commands.Choice(name=label, value=str(winner.user_id)))
    return choices[:25]


def build_giveaway_command() -> app_commands.Group:
    giveaway_group = app_commands.Group(
        name="giveaway",
        description="Run and manage PAK giveaways",
        guild_only=True,
    )

    @giveaway_group.command(name="start", description="Start a giveaway in this channel")
    @app_commands.describe(
        prize="Prize or giveaway message",
        duration="Duration (e.g. 3d, 12h, 30m, 1d12h)",
        winners="Number of winners (default 1)",
        donor="Optional donor to credit",
        required_role="Optional role required to join (if multiple roles are set, any one qualifies)",
        required_role_2="Optional 2nd allowed role (any selected role qualifies)",
        required_role_3="Optional 3rd allowed role (any selected role qualifies)",
    )
    async def giveaway_start_command(
        interaction: discord.Interaction,
        prize: str,
        duration: str,
        winners: app_commands.Range[int, 1, MAX_GIVEAWAY_WINNERS] = 1,
        donor: discord.User | None = None,
        required_role: discord.Role | None = None,
        required_role_2: discord.Role | None = None,
        required_role_3: discord.Role | None = None,
    ) -> None:
        guild_id = getattr(interaction, "guild_id", None)
        if guild_id is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return

        bot = interaction.client
        if not is_management_guild(bot, guild_id):
            await interaction.response.send_message(
                "Giveaways are only enabled in the primary PAK server.",
                ephemeral=True,
            )
            return

        if not is_giveaway_organizer(bot, getattr(interaction, "user", None), getattr(interaction, "guild", None)):
            await interaction.response.send_message(
                "You don't have permission to start giveaways.",
                ephemeral=True,
            )
            return

        clean_prize = (prize or "").strip()
        if not clean_prize:
            await interaction.response.send_message("Prize cannot be empty.", ephemeral=True)
            return
        if len(clean_prize) > MAX_PRIZE_LENGTH:
            await interaction.response.send_message(
                f"Prize message must be {MAX_PRIZE_LENGTH} characters or fewer.",
                ephemeral=True,
            )
            return

        try:
            delta = parse_duration(duration)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        if winners < 1 or winners > MAX_GIVEAWAY_WINNERS:
            await interaction.response.send_message(
                f"Winner count must be between 1 and {MAX_GIVEAWAY_WINNERS}.",
                ephemeral=True,
            )
            return

        required_role_ids_list: list[int] = []
        seen_role_ids: set[int] = set()
        for role in (required_role, required_role_2, required_role_3):
            if role is None:
                continue
            role_guild = getattr(role, "guild", None)
            if role_guild is not None and getattr(role_guild, "id", None) != guild_id:
                await interaction.response.send_message(
                    "Required roles must belong to this server.",
                    ephemeral=True,
                )
                return
            is_default = getattr(role, "is_default", None)
            if (callable(is_default) and is_default()) or role.id == guild_id:
                continue
            if role.id not in seen_role_ids:
                seen_role_ids.add(role.id)
                required_role_ids_list.append(role.id)
        required_role_ids = tuple(required_role_ids_list)
        required_role_id: int | None = required_role_ids[0] if required_role_ids else None

        store: GiveawayStore | None = getattr(bot, "giveaway_store", None)
        service: GiveawayService | None = getattr(bot, "giveaway_service", None)
        if store is None or service is None or not store.connected:
            await interaction.response.send_message("Database unavailable.", ephemeral=True)
            return

        channel = getattr(interaction, "channel", None)
        channel_id = getattr(channel, "id", None)
        if channel is None or channel_id is None or not callable(getattr(channel, "send", None)):
            await interaction.response.send_message(
                "Giveaways can only be started in a text channel or thread.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        giveaway = await store.create_giveaway(
            guild_id=guild_id,
            channel_id=channel_id,
            host_user_id=interaction.user.id,
            prize=clean_prize,
            duration_seconds=delta.total_seconds(),
            winner_count=int(winners),
            donor_user_id=donor.id if donor is not None else None,
            required_role_id=required_role_id,
            required_role_ids=required_role_ids,
        )

        embed = build_active_giveaway_embed(giveaway)
        view = GiveawayJoinView(giveaway.id)
        try:
            sent_msg = await channel.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.DiscordException as exc:
            await store.delete_unposted_giveaway(giveaway.id)
            await interaction.followup.send(
                f"Could not post the giveaway in this channel: {exc}",
                ephemeral=True,
            )
            return

        await store.set_giveaway_message_id(giveaway.id, sent_msg.id)
        service.notify()
        confirm = f"Started giveaway **#{giveaway.id}** for **{giveaway.prize}**."
        if len(required_role_ids) == 1:
            confirm += f" (Required role: <@&{required_role_ids[0]}>)"
        elif len(required_role_ids) > 1:
            confirm += f" (Required roles: {format_required_roles(required_role_ids)})"
        await interaction.followup.send(
            confirm,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @giveaway_group.command(name="redraw", description="Redraw a winner for a finished giveaway")
    @app_commands.autocomplete(giveaway=autocomplete_redraw_giveaway, winner=autocomplete_redraw_winner)
    @app_commands.describe(
        giveaway="Finished giveaway to redraw",
        winner="Winner to replace (required when there are multiple winners)",
    )
    async def giveaway_redraw_command(
        interaction: discord.Interaction,
        giveaway: str,
        winner: str | None = None,
    ) -> None:
        guild_id = getattr(interaction, "guild_id", None)
        if guild_id is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return

        bot = interaction.client
        if not is_management_guild(bot, guild_id):
            await interaction.response.send_message(
                "Giveaways are only enabled in the primary PAK server.",
                ephemeral=True,
            )
            return

        store: GiveawayStore | None = getattr(bot, "giveaway_store", None)
        service: GiveawayService | None = getattr(bot, "giveaway_service", None)
        if store is None or service is None or not store.connected:
            await interaction.response.send_message("Database unavailable.", ephemeral=True)
            return

        ref = _parse_giveaway_ref(giveaway)
        if ref is None:
            await interaction.response.send_message(
                "Enter a valid giveaway ID (e.g. `12`) or message link.",
                ephemeral=True,
            )
            return

        kind, ref_val = ref
        giveaway_rec = (
            await store.get_giveaway(ref_val, guild_id=guild_id)
            if kind == "id"
            else await store.get_giveaway_by_message(ref_val, guild_id=guild_id)
        )
        if giveaway_rec is None:
            await interaction.response.send_message("Giveaway not found.", ephemeral=True)
            return

        if not can_redraw_giveaway(bot, getattr(interaction, "user", None), getattr(interaction, "guild", None), giveaway_rec):
            await interaction.response.send_message(
                "Only the giveaway host or an organizer can redraw this giveaway.",
                ephemeral=True,
            )
            return

        if giveaway_rec.status != "drawn":
            await interaction.response.send_message(
                "This giveaway has not closed yet.",
                ephemeral=True,
            )
            return

        draw_res = await store.get_draw_result(giveaway_rec.id, guild_id=guild_id)
        if draw_res is None or not draw_res.active_winners:
            await interaction.response.send_message(
                "This giveaway has no drawn winners to replace.",
                ephemeral=True,
            )
            return

        active_ids = {w.user_id for w in draw_res.active_winners}
        replaced_user_id: int | None = None
        if winner is not None and winner.strip():
            parsed_uid = _parse_user_id(winner)
            if parsed_uid is None or parsed_uid not in active_ids:
                current_list = ", ".join(f"<@{w.user_id}>" for w in draw_res.active_winners)
                await interaction.response.send_message(
                    f"That user is not an active winner for giveaway **#{giveaway_rec.id}**. "
                    f"Current winner(s): {current_list}",
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            replaced_user_id = parsed_uid
        elif len(draw_res.active_winners) == 1:
            replaced_user_id = draw_res.active_winners[0].user_id
        else:
            selector = RedrawWinnerSelectView(
                author_id=interaction.user.id,
                giveaway=giveaway_rec,
                active_winners=draw_res.active_winners,
                service=service,
                guild=getattr(interaction, "guild", None),
            )
            await interaction.response.send_message(
                f"Choose which winner to replace for giveaway **#{giveaway_rec.id}** (**{giveaway_rec.prize}**):",
                view=selector,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await service.redraw_winner(
            giveaway_rec.id,
            guild_id=guild_id,
            replaced_user_id=replaced_user_id,
        )
        await interaction.followup.send(
            _format_redraw_feedback(result),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    return giveaway_group
