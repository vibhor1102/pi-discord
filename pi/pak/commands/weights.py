from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import logging
import math
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from ..config import DEFAULT_CLAN_NAME, DEFAULT_CLAN_TAG
from . import (
    ClanSelectView,
    PAK_CLAN_CHOICES,
    is_bot_owner,
    resolve_clan_target,
    resolve_guild_clan_config,
)
from ..fwastats import FwaStatsClient, FwaStatsError, MemberWeight, normalize_tag, weight_to_th_band

if TYPE_CHECKING:
    from ..main import PakOriginalsBot

LOGGER = logging.getLogger(__name__)
MAX_EMBED_DESCRIPTION = 4096
TARGET_WAR_SIZE = 50
WEIGHTS_PAGE_SIZE = 25


@dataclass(frozen=True, slots=True)
class RosterEntry:
    """Member entry in the projected war roster."""

    member: MemberWeight
    provisional: bool = False


def sort_members_by_weight(members: list[MemberWeight]) -> list[MemberWeight]:
    """Sort members by weight descending, then town hall descending, then rank ascending."""
    return sorted(
        members,
        key=lambda m: (
            -(m.weight if m.weight is not None else -1),
            -(m.town_hall if m.town_hall is not None else -1),
            m.rank if m.rank is not None else 999,
            m.name.lower(),
        ),
    )


def build_provisional_roster(
    current_members: list[MemberWeight],
    departed_members: list[MemberWeight] | None = None,
    *,
    target_size: int = TARGET_WAR_SIZE,
) -> tuple[list[RosterEntry], int, int]:
    """Build up to `target_size` war roster entries, filling missing slots with departed members."""
    current_sorted = sort_members_by_weight(current_members)
    entries: list[RosterEntry] = [
        RosterEntry(m, provisional=False) for m in current_sorted[:target_size]
    ]

    if len(entries) < target_size and departed_members:
        needed = target_size - len(entries)
        entries.extend(RosterEntry(m, provisional=True) for m in departed_members[:needed])

    entries.sort(
        key=lambda e: (
            -(e.member.weight if e.member.weight is not None else -1),
            -(e.member.town_hall if e.member.town_hall is not None else -1),
            e.member.rank if e.member.rank is not None else 999,
            e.member.name.lower(),
        )
    )
    current_count = sum(1 for e in entries if not e.provisional)
    provisional_count = sum(1 for e in entries if e.provisional)
    return entries, current_count, provisional_count


async def fetch_projected_roster(
    fwastats: FwaStatsClient,
    clan_tag: str,
    current_members: list[MemberWeight],
    *,
    target_size: int = TARGET_WAR_SIZE,
) -> tuple[list[RosterEntry], int, int, list[MemberWeight]]:
    """Fill any shortfall below `target_size` using previous-war members from WarMembers.json?warNo=1."""
    departed: list[MemberWeight] = []
    if len(current_members) < target_size:
        current_tags = {normalize_tag(m.tag) for m in current_members if m.tag.strip()}
        try:
            prev_war_members = await fwastats.fetch_war_members(clan_tag, war_no=1)
            departed = [
                m
                for m in sort_members_by_weight(prev_war_members)
                if m.tag.strip() and normalize_tag(m.tag) not in current_tags
            ]
        except FwaStatsError as exc:
            LOGGER.warning("Could not fetch WarMembers.json?warNo=1 for %s: %s", clan_tag, exc)

    entries, current_count, provisional_count = build_provisional_roster(
        current_members, departed, target_size=target_size
    )
    return entries, current_count, provisional_count, departed


def summarize_weight_bands(members: list[MemberWeight]) -> Counter[int]:
    """Count members in each 10k war-weight TH band."""
    counts: Counter[int] = Counter()
    for member in members:
        band = weight_to_th_band(member.weight)
        if band is not None:
            counts[band] += 1
    return counts


def format_compact_weight(weight: int | None) -> str:
    """Shorten exact multiples of 1,000 to `<n>k`, otherwise preserve exact comma-formatted weight."""
    if weight is None:
        return "N/A"
    if weight > 0 and weight % 1000 == 0:
        return f"{weight // 1000}k"
    return f"{weight:,}"


def _sanitize_code_text(text: str) -> str:
    return " ".join(text.replace("`", "'").split())


def format_weights_page_embed(
    entries: list[RosterEntry],
    *,
    current_count: int,
    provisional_count: int,
    current_weight: int,
    projected_weight: int,
    page: int = 0,
    page_size: int = WEIGHTS_PAGE_SIZE,
    clan_name: str = DEFAULT_CLAN_NAME,
) -> discord.Embed:
    """Build one compact mobile-friendly /weights embed page from a fixed roster snapshot."""
    total_pages = max(1, math.ceil(len(entries) / page_size)) if entries else 1
    clamped = max(0, min(page, total_pages - 1))
    start = clamped * page_size
    page_entries = entries[start : start + page_size]

    if provisional_count > 0:
        summary_lines = [
            f"Current: **{current_weight:,}** · {current_count} players",
            f"Projected: **{projected_weight:,}** · {len(entries)} players ({provisional_count} from previous war)",
        ]
    else:
        summary_lines = [f"**{current_weight:,}** · {len(entries)} players"]

    rows: list[str] = []
    has_visible_provisional = False
    for offset, entry in enumerate(page_entries):
        rank_num = start + offset + 1
        member = entry.member
        if entry.provisional:
            has_visible_provisional = True
        mark = "~" if entry.provisional else ""
        band_th = weight_to_th_band(member.weight)
        band_label = f"TH{band_th}" if band_th is not None else "TH?"
        if member.town_hall is not None and band_th is not None and member.town_hall != band_th:
            th_label = f"{band_label} (actual TH{member.town_hall})"
        else:
            th_label = band_label
        weight_label = format_compact_weight(member.weight)
        safe_name = _sanitize_code_text(member.name)
        rows.append(f"{rank_num}.{mark} {weight_label} | {th_label} | {safe_name}")

    header_block = "\n".join(summary_lines)
    body = "\n".join(rows) if rows else "No members found."
    description = f"{header_block}\n```\n{body}\n```"
    if len(description) > MAX_EMBED_DESCRIPTION:
        overhead = len(header_block) + len("\n```\n\n... (truncated)\n```")
        kept: list[str] = []
        used = 0
        for row in rows:
            add = (1 if kept else 0) + len(row)
            if overhead + used + add > MAX_EMBED_DESCRIPTION:
                break
            kept.append(row)
            used += add
        body = "\n".join(kept) + "\n... (truncated)"
        description = f"{header_block}\n```\n{body}\n```"

    embed = discord.Embed(
        title=f"{clan_name} · War weights",
        description=description,
        color=discord.Color.blurple(),
    )
    if has_visible_provisional:
        embed.set_footer(text="~ = from the previous war")
    return embed


def format_weights_embed(
    current_members: list[MemberWeight],
    *,
    departed_members: list[MemberWeight] | None = None,
    clan_name: str = DEFAULT_CLAN_NAME,
    page: int = 0,
    page_size: int = WEIGHTS_PAGE_SIZE,
) -> discord.Embed:
    """Build a compact /weights embed from current and optional departed members."""
    entries, current_count, provisional_count = build_provisional_roster(
        current_members, departed_members, target_size=TARGET_WAR_SIZE
    )
    projected_weight = sum(
        e.member.weight for e in entries if e.member.weight is not None and e.member.weight > 0
    )
    current_weight = sum(
        e.member.weight
        for e in entries
        if not e.provisional and e.member.weight is not None and e.member.weight > 0
    )
    return format_weights_page_embed(
        entries,
        current_count=current_count,
        provisional_count=provisional_count,
        current_weight=current_weight,
        projected_weight=projected_weight,
        page=page,
        page_size=page_size,
        clan_name=clan_name,
    )


class WeightsPaginatorView(discord.ui.View):
    """Paginates a fixed /weights snapshot; only the invoking user can flip pages."""

    def __init__(
        self,
        *,
        author_id: int,
        entries: list[RosterEntry],
        current_count: int,
        provisional_count: int,
        current_weight: int,
        projected_weight: int,
        clan_name: str = DEFAULT_CLAN_NAME,
        page_size: int = WEIGHTS_PAGE_SIZE,
    ) -> None:
        super().__init__(timeout=300)
        self.author_id = author_id
        self.entries = entries
        self.current_count = current_count
        self.provisional_count = provisional_count
        self.current_weight = current_weight
        self.projected_weight = projected_weight
        self.clan_name = clan_name
        self.page_size = page_size
        self.page = 0
        self.total_pages = max(1, math.ceil(len(entries) / page_size)) if entries else 1
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def build_embed(self) -> discord.Embed:
        return format_weights_page_embed(
            self.entries,
            current_count=self.current_count,
            provisional_count=self.provisional_count,
            current_weight=self.current_weight,
            projected_weight=self.projected_weight,
            page=self.page,
            page_size=self.page_size,
            clan_name=self.clan_name,
        )

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.author_id and not is_bot_owner(interaction.client, interaction.user):
            await interaction.response.send_message(
                "Only the person who ran `/weights` can change pages.",
                ephemeral=True,
            )
            return
        self.page = max(0, self.page - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.author_id and not is_bot_owner(interaction.client, interaction.user):
            await interaction.response.send_message(
                "Only the person who ran `/weights` can change pages.",
                ephemeral=True,
            )
            return
        self.page = min(self.total_pages - 1, self.page + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


async def _build_weights_response(
    bot: "PakOriginalsBot",
    *,
    author_id: int,
    clan_tag: str,
    clan_name: str,
) -> tuple[discord.Embed | None, WeightsPaginatorView | None, str | None]:
    try:
        members = await bot.fwastats.fetch_clan_members(clan_tag)
    except FwaStatsError as exc:
        return None, None, f"Could not fetch war weights: {exc}"

    if not members:
        return None, None, f"No members returned by fwastats.com for {clan_name} (`{clan_tag}`)."

    entries, current_count, provisional_count, _ = await fetch_projected_roster(
        bot.fwastats, clan_tag, members
    )
    projected_weight = sum(
        e.member.weight for e in entries if e.member.weight is not None and e.member.weight > 0
    )
    current_weight = sum(
        e.member.weight
        for e in entries
        if not e.provisional and e.member.weight is not None and e.member.weight > 0
    )

    if len(entries) > WEIGHTS_PAGE_SIZE:
        view = WeightsPaginatorView(
            author_id=author_id,
            entries=entries,
            current_count=current_count,
            provisional_count=provisional_count,
            current_weight=current_weight,
            projected_weight=projected_weight,
            clan_name=clan_name,
        )
        return view.build_embed(), view, None

    embed = format_weights_page_embed(
        entries,
        current_count=current_count,
        provisional_count=provisional_count,
        current_weight=current_weight,
        projected_weight=projected_weight,
        clan_name=clan_name,
    )
    return embed, None, None


def build_weights_command() -> app_commands.Command:
    @app_commands.command(
        name="weights",
        description="Show war weights for a PAK clan",
    )
    @app_commands.choices(clan=PAK_CLAN_CHOICES)
    @app_commands.describe(clan="Clan (defaults to channel category)")
    async def weights_command(
        interaction: discord.Interaction,
        clan: str | None = None,
    ) -> None:
        bot: PakOriginalsBot = interaction.client  # type: ignore[assignment]
        res = resolve_clan_target(
            bot,
            interaction.guild_id,
            channel=getattr(interaction, "channel", None),
            explicit_clan=clan,
        )
        if not res.allowed or res.error_message:
            await interaction.response.send_message(
                res.error_message or "This server is not configured for PAK.",
                ephemeral=True,
            )
            return

        if res.ambiguous:
            async def _on_pick(pick_interaction: discord.Interaction, chosen) -> None:
                await pick_interaction.response.defer()
                embed, view, err = await _build_weights_response(
                    bot,
                    author_id=pick_interaction.user.id,
                    clan_tag=chosen.clan_tag,
                    clan_name=chosen.clan_name,
                )
                if err or embed is None:
                    await pick_interaction.edit_original_response(
                        content=err or "Could not fetch war weights.",
                        embed=None,
                        view=None,
                    )
                    return
                await pick_interaction.edit_original_response(
                    content=None,
                    embed=embed,
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

            selector = ClanSelectView(
                author_id=interaction.user.id,
                clans=res.clans,
                on_select=_on_pick,
            )
            await interaction.response.send_message(
                "Which clan's war weights do you want to view?",
                view=selector,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        assert res.clan_tag and res.clan_name
        await interaction.response.defer(thinking=True)
        embed, view, err = await _build_weights_response(
            bot,
            author_id=interaction.user.id,
            clan_tag=res.clan_tag,
            clan_name=res.clan_name,
        )
        if err or embed is None:
            await interaction.followup.send(err or "Could not fetch war weights.", ephemeral=True)
            return
        if view is not None:
            await interaction.followup.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await interaction.followup.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    return weights_command
