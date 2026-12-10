from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
import math
import re
from typing import TYPE_CHECKING, Any, TypeVar

import discord
from discord import app_commands

from pi.profiles import PakClanProfile

from ..coc_service import CocConfigurationError, CocFetchError, LiveClanMember
from ..database import AllowlistEntry, Database, RosterWatcherConfig, WatchedMember
from ..fwastats import normalize_tag
from . import (
    ClanSelectView,
    PAK_CLAN_CHOICES,
    get_authoritative_guild_id,
    get_pak_clans_for_bot,
    is_bot_owner,
    is_management_guild,
    resolve_clan_target,
    resolve_guild_clan_config,
)

if TYPE_CHECKING:
    from ..main import PakOriginalsBot

T = TypeVar("T")
SELECT_PAGE_SIZE = 25
VALID_TAG_RE = re.compile(r"^#[A-Z0-9]{2,15}$")
FUZZY_MIN_RATIO = 0.55


@dataclass(frozen=True, slots=True)
class EditorEntry:
    """Selectable player in initial /roster player selection."""

    tag: str
    name: str | None
    town_hall: int | None = None
    is_away: bool = False


@dataclass(frozen=True, slots=True)
class PlayerCandidate:
    """Autocomplete candidate for /roster add and /roster remove."""

    tag: str
    name: str | None


def is_clan_officer(user: Any, guild: Any, *, bot: Any = None) -> bool:
    """Allow bot owners, administrators, and members with Manage Server in guilds."""
    if guild is None or user is None:
        return False
    if is_bot_owner(bot, user):
        return True
    perms = getattr(user, "guild_permissions", None)
    if perms is None:
        return False
    return bool(getattr(perms, "manage_guild", False) or getattr(perms, "administrator", False))


def validate_player_tag(raw: str) -> str | None:
    """Return canonical #TAG if valid, or None if invalid."""
    cleaned = raw.strip().upper()
    if not cleaned:
        return None
    normalized = cleaned if cleaned.startswith("#") else f"#{cleaned}"
    return normalized if VALID_TAG_RE.match(normalized) else None


def paginate_items(items: Sequence[T], page: int, page_size: int = SELECT_PAGE_SIZE) -> tuple[list[T], int, int]:
    """Return (page_slice, clamped_page, total_pages) for 0-indexed pagination."""
    if not items:
        return [], 0, 1
    total_pages = max(1, math.ceil(len(items) / page_size))
    clamped = max(0, min(page, total_pages - 1))
    start = clamped * page_size
    return list(items[start : start + page_size]), clamped, total_pages


def build_editor_entries(
    live_members: list[LiveClanMember],
    allowlist: list[AllowlistEntry],
) -> list[EditorEntry]:
    """Build combined list of live clan members plus any already-approved away players."""
    entries: list[EditorEntry] = []
    seen: set[str] = set()
    for m in live_members:
        tag = normalize_tag(m.tag)
        if tag in seen:
            continue
        seen.add(tag)
        entries.append(EditorEntry(tag=tag, name=m.name, town_hall=m.town_hall, is_away=False))

    for entry in allowlist:
        tag = normalize_tag(entry.player_tag)
        if tag in seen:
            continue
        seen.add(tag)
        entries.append(EditorEntry(tag=tag, name=entry.player_name, town_hall=None, is_away=True))

    return entries


def format_editor_option_label(entry: EditorEntry) -> str:
    """Format an editor option showing Name (#TAG) where known, or #TAG."""
    if entry.name:
        return f"{entry.name} ({entry.tag})"[:100]
    return entry.tag[:100]


def format_player_label(tag: str, name: str | None) -> str:
    if name:
        return f"{name} ({tag})"[:100]
    return tag[:100]


def _fuzzy_name_score(query_lower: str, name_lower: str) -> float:
    best = SequenceMatcher(None, query_lower, name_lower).ratio()
    for word in re.split(r"[\s_\-]+", name_lower):
        if word:
            best = max(best, SequenceMatcher(None, query_lower, word).ratio())
    return best


def rank_autocomplete_candidates(
    candidates: Sequence[PlayerCandidate],
    query: str,
    *,
    limit: int = SELECT_PAGE_SIZE,
) -> list[PlayerCandidate]:
    """Rank players by exact/prefix/substring tag or name, then fuzzy name; no junk matches."""
    q = query.strip()
    if not q:
        ordered = sorted(
            candidates,
            key=lambda c: ((c.name or c.tag).lower(), c.tag),
        )
        return ordered[:limit]

    q_lower = q.lower()
    q_tag = q.upper().replace(" ", "").lstrip("#")

    scored: list[tuple[tuple[int, float, str, str], PlayerCandidate]] = []
    for cand in candidates:
        tag_body = normalize_tag(cand.tag).lstrip("#")
        name_lower = (cand.name or "").strip().lower()
        sort_name = (cand.name or cand.tag).lower()

        if q_tag and tag_body == q_tag:
            key = (0, 0.0, sort_name, cand.tag)
        elif (q_tag and tag_body.startswith(q_tag)) or (name_lower and name_lower == q_lower):
            key = (1, 0.0, sort_name, cand.tag)
        elif name_lower and name_lower.startswith(q_lower):
            key = (2, 0.0, sort_name, cand.tag)
        elif (q_tag and q_tag in tag_body) or (name_lower and q_lower in name_lower):
            key = (3, 0.0, sort_name, cand.tag)
        elif name_lower:
            ratio = _fuzzy_name_score(q_lower, name_lower)
            if ratio < FUZZY_MIN_RATIO:
                continue
            key = (4, -ratio, sort_name, cand.tag)
        else:
            continue

        scored.append((key, cand))

    scored.sort(key=lambda item: item[0])
    return [cand for _, cand in scored[:limit]]


def compute_discrepancies(
    live_members: list[LiveClanMember],
    allowlist: list[AllowlistEntry],
) -> tuple[list[LiveClanMember], list[AllowlistEntry]]:
    """Return (not_on_roster, away)."""
    allow_tags = {normalize_tag(e.player_tag) for e in allowlist}
    live_tags = {normalize_tag(m.tag) for m in live_members}

    not_on_roster = [m for m in live_members if normalize_tag(m.tag) not in allow_tags]
    away = [e for e in allowlist if normalize_tag(e.player_tag) not in live_tags]
    return not_on_roster, away


def _format_bounded_lines(lines: list[str], *, max_chars: int = 1024) -> str:
    kept: list[str] = []
    used = 0
    for idx, line in enumerate(lines):
        remaining = len(lines) - idx
        suffix = f"\n... +{remaining} more" if remaining > 0 else ""
        addition = (1 if kept else 0) + len(line)
        if used + addition + len(suffix) > max_chars:
            kept.append(f"... +{remaining} more")
            break
        kept.append(line)
        used += addition
    return "\n".join(kept)


def format_roster_report_embed(
    not_on_roster: list[LiveClanMember],
    away: list[AllowlistEntry],
    *,
    live_warning: str | None = None,
    clan_name: str | None = None,
    clan_tag: str | None = None,
) -> discord.Embed:
    """Build the minimal public read-only /roster embed."""
    if clan_name and clan_tag:
        title = f"{clan_name} ({clan_tag}) · Roster"
    elif clan_name:
        title = f"{clan_name} · Roster"
    elif clan_tag:
        title = f"{clan_tag} · Roster"
    else:
        title = "Roster"

    embed = discord.Embed(
        title=title,
        color=discord.Color.green() if (not not_on_roster and not away) else discord.Color.orange(),
    )

    if live_warning:
        embed.description = live_warning
        return embed

    if not not_on_roster and not away:
        embed.description = "All approved players are in the clan."
        return embed

    if not_on_roster:
        lines = [f"• **{m.name}** (`{normalize_tag(m.tag)}`)" for m in not_on_roster]
        embed.add_field(
            name="Not on the roster",
            value=_format_bounded_lines(lines),
            inline=False,
        )

    if away:
        lines = [
            f"• **{e.player_name}** (`{normalize_tag(e.player_tag)}`)"
            if e.player_name
            else f"• `{normalize_tag(e.player_tag)}`"
            for e in away
        ]
        embed.add_field(
            name="Away",
            value=_format_bounded_lines(lines),
            inline=False,
        )

    return embed


async def apply_allowlist_save(
    db: Database,
    *,
    guild_id: int,
    config: RosterWatcherConfig,
    entries_by_tag: dict[str, EditorEntry],
    selected_tags: set[str],
    initial_snapshot: frozenset[str],
    actor_id: int,
) -> tuple[bool, RosterWatcherConfig, str]:
    """Persist initial allowlist setup with stale-UI check and onboarding activation."""
    clan_tag = config.clan_tag or ""
    current_saved = {e.player_tag for e in await db.get_allowlist(guild_id, clan_tag)}
    if current_saved != initial_snapshot:
        return (
            False,
            config,
            "List changed. Run `/roster settings:True` again.",
        )

    to_add = [
        (tag, entries_by_tag[tag].name if tag in entries_by_tag else None)
        for tag in sorted(selected_tags - current_saved)
    ]
    to_remove = sorted(current_saved - selected_tags)

    if to_add:
        await db.add_allowlist_entries(guild_id, clan_tag, to_add, added_by=actor_id)
    if to_remove:
        await db.remove_allowlist_tags(guild_id, clan_tag, to_remove)

    updated_cfg = config
    if not config.setup_completed and len(selected_tags) > 0:
        updated_cfg = await db.upsert_watcher_config(
            guild_id,
            clan_tag=clan_tag,
            enabled=True,
            setup_completed=True,
            updated_by=actor_id,
        )
        state_note = "Alerts on."
    elif not config.setup_completed:
        state_note = "Select at least one player."
    else:
        state_note = "Alerts on." if updated_cfg.enabled else "Alerts off."

    return (
        True,
        updated_cfg,
        f"Saved **{len(selected_tags)}** players for **{updated_cfg.clan_name or clan_tag}** (`{clan_tag}`). {state_note}",
    )


async def apply_add_current_members(
    db: Database,
    *,
    guild_id: int,
    clan_tag: str,
    clan_name: str,
    live_members: list[LiveClanMember],
    actor_id: int,
    initial_allowlist_tags: frozenset[str] | None = None,
) -> tuple[bool, RosterWatcherConfig | None, str]:
    """First-setup-only bulk approval after explicit confirmation."""
    cfg = await db.get_watcher_config(guild_id, clan_tag)
    if cfg is None or not cfg.is_configured:
        return False, cfg, "Set clan and alert channel first."
    if cfg.setup_completed:
        return False, cfg, "First-time setup is already completed. Use `/roster add` instead."
    if initial_allowlist_tags is not None:
        current_saved = {
            normalize_tag(e.player_tag) for e in await db.get_allowlist(guild_id, clan_tag)
        }
        if current_saved != initial_allowlist_tags:
            return False, cfg, "Roster changed. Run `/roster settings:True` again."
    if not live_members:
        return False, cfg, f"No live members found for **{clan_name}** (`{clan_tag}`)."

    entries = [(normalize_tag(m.tag), m.name) for m in live_members]
    await db.add_allowlist_entries(guild_id, clan_tag, entries, added_by=actor_id)
    await db.save_clan_roster_snapshot(guild_id, clan_tag, clan_name, live_members)
    updated_cfg = await db.upsert_watcher_config(
        guild_id,
        clan_tag=clan_tag,
        clan_name=clan_name,
        enabled=True,
        setup_completed=True,
        updated_by=actor_id,
    )
    return (
        True,
        updated_cfg,
        f"Added **{len(entries)}** current members to **{clan_name}** (`{clan_tag}`). Alerts on.",
    )


class AllowlistPageSelect(discord.ui.Select):
    def __init__(
        self,
        panel: "RosterManageView",
        options: list[discord.SelectOption],
        *,
        placeholder: str,
    ) -> None:
        super().__init__(
            placeholder=placeholder,
            min_values=0,
            max_values=len(options),
            options=options,
            row=0,
        )
        self.panel = panel

    async def callback(self, interaction: discord.Interaction) -> None:
        if not self.panel.can_interact(interaction):
            await interaction.response.send_message(
                "Only clan officers (Manage Server / Admin) in this server can edit this.",
                ephemeral=True,
            )
            return

        page_tags = {opt.value for opt in self.options}
        self.panel.selected_tags.difference_update(page_tags)
        self.panel.selected_tags.update(self.values)
        self.panel.rebuild_components()
        await interaction.response.edit_message(content=self.panel.build_content(), view=self.panel)


class RosterManageView(discord.ui.View):
    """Initial onboarding multi-select approved-player picker with cross-page selection state."""

    def __init__(
        self,
        bot: "PakOriginalsBot",
        *,
        guild_id: int,
        config: RosterWatcherConfig,
        entries: list[EditorEntry],
        saved_tags: set[str],
        live_warning: str | None = None,
    ) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.guild_id = guild_id
        self.config = config
        self.entries = entries
        self.entries_by_tag = {e.tag: e for e in entries}
        self.initial_snapshot: frozenset[str] = frozenset(saved_tags)
        self.selected_tags: set[str] = set(saved_tags)
        self.live_warning = live_warning
        self.page = 0
        self.status_note: str | None = None
        self.rebuild_components()

    def can_interact(self, interaction: discord.Interaction) -> bool:
        return interaction.guild_id == self.guild_id and is_clan_officer(
            interaction.user, interaction.guild, bot=self.bot
        )

    def rebuild_components(self) -> None:
        self.clear_items()
        page_items, clamped_page, total_pages = paginate_items(
            self.entries, self.page, SELECT_PAGE_SIZE
        )
        self.page = clamped_page

        if page_items:
            options = [
                discord.SelectOption(
                    label=format_editor_option_label(entry),
                    value=entry.tag,
                    description=(f"TH{entry.town_hall}" if entry.town_hall else "Clan member")[:100],
                    default=(entry.tag in self.selected_tags),
                )
                for entry in page_items
            ]
            placeholder = (
                f"Choose players ({clamped_page + 1}/{total_pages})"
                if total_pages > 1
                else "Choose players"
            )
            self.add_item(AllowlistPageSelect(self, options, placeholder=placeholder))

        if total_pages > 1:
            prev_btn = discord.ui.Button(
                label="◀ Prev",
                style=discord.ButtonStyle.secondary,
                disabled=clamped_page <= 0,
                row=1,
            )
            prev_btn.callback = self._on_prev_page
            self.add_item(prev_btn)

            next_btn = discord.ui.Button(
                label="Next ▶",
                style=discord.ButtonStyle.secondary,
                disabled=clamped_page >= total_pages - 1,
                row=1,
            )
            next_btn.callback = self._on_next_page
            self.add_item(next_btn)

        save_btn = discord.ui.Button(
            label="Save",
            style=discord.ButtonStyle.success,
            disabled=not bool(self.entries),
            row=1,
        )
        save_btn.callback = self._on_save
        self.add_item(save_btn)

    def build_content(self) -> str:
        lines = [
            "**Choose players**",
            f"Selected: **{len(self.selected_tags)}** / {len(self.entries)}",
        ]
        if self.live_warning:
            lines.append(self.live_warning)
        if self.status_note:
            lines.append(self.status_note)
        return "\n".join(lines)

    async def _on_prev_page(self, interaction: discord.Interaction) -> None:
        if not self.can_interact(interaction):
            await interaction.response.send_message("Officer permission required.", ephemeral=True)
            return
        self.page = max(0, self.page - 1)
        self.rebuild_components()
        await interaction.response.edit_message(content=self.build_content(), view=self)

    async def _on_next_page(self, interaction: discord.Interaction) -> None:
        if not self.can_interact(interaction):
            await interaction.response.send_message("Officer permission required.", ephemeral=True)
            return
        self.page += 1
        self.rebuild_components()
        await interaction.response.edit_message(content=self.build_content(), view=self)

    async def _on_save(self, interaction: discord.Interaction) -> None:
        if not self.can_interact(interaction):
            await interaction.response.send_message("Officer permission required.", ephemeral=True)
            return

        ok, updated_cfg, note = await apply_allowlist_save(
            self.bot.db,
            guild_id=self.guild_id,
            config=self.config,
            entries_by_tag=self.entries_by_tag,
            selected_tags=self.selected_tags,
            initial_snapshot=self.initial_snapshot,
            actor_id=interaction.user.id,
        )
        self.config = updated_cfg
        if ok:
            self.initial_snapshot = frozenset(self.selected_tags)
            for item in self.children:
                if hasattr(item, "disabled"):
                    item.disabled = True  # type: ignore[attr-defined]
            await interaction.response.edit_message(content=note, view=None)
            if self.selected_tags:
                await interaction.followup.send(
                    note,
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        else:
            for item in self.children:
                if hasattr(item, "disabled"):
                    item.disabled = True  # type: ignore[attr-defined]
            self.status_note = note
            await interaction.response.edit_message(content=self.build_content(), view=self)


class ClanSettingsSelect(discord.ui.Select):
    def __init__(self, panel: "RosterSettingsView") -> None:
        selected_tag = panel.selected_clan.clan_tag if panel.selected_clan else None
        options = [
            discord.SelectOption(
                label=f"{clan.clan_name} ({clan.clan_tag})"[:100],
                value=clan.clan_tag,
                default=(selected_tag == clan.clan_tag),
            )
            for clan in panel.clans
        ]
        super().__init__(
            placeholder="Select clan",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )
        self.panel = panel

    async def callback(self, interaction: discord.Interaction) -> None:
        if not self.panel.can_interact(interaction):
            await interaction.response.send_message(
                "Roster settings require Manage Server permission in the shared PAK server.",
                ephemeral=True,
            )
            return

        chosen_tag = self.values[0]
        chosen_clan = next((c for c in self.panel.clans if c.clan_tag == chosen_tag), None)
        if chosen_clan is None:
            await interaction.response.send_message("Unknown clan.", ephemeral=True)
            return

        self.panel.selected_clan = chosen_clan
        existing = await self.panel.bot.db.get_watcher_config(self.panel.guild_id, chosen_clan.clan_tag)
        if existing is None:
            existing = RosterWatcherConfig(
                guild_id=self.panel.guild_id,
                clan_tag=chosen_clan.clan_tag,
                clan_name=chosen_clan.clan_name,
                alert_channel_id=None,
                enabled=False,
                seeded_at=None,
                last_polled_at=None,
                setup_completed=False,
            )
        self.panel.config = existing
        self.panel.rebuild_components()
        await interaction.response.edit_message(content=self.panel.build_content(), view=self.panel)


class AlertChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, panel: "RosterSettingsView") -> None:
        super().__init__(
            placeholder="Alert channel",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
            row=1,
        )
        self.panel = panel

    async def callback(self, interaction: discord.Interaction) -> None:
        if not self.panel.can_interact(interaction):
            await interaction.response.send_message(
                "Roster settings require Manage Server permission in the shared PAK server.",
                ephemeral=True,
            )
            return
        if self.panel.selected_clan is None:
            await interaction.response.send_message("Select a clan first.", ephemeral=True)
            return

        selected = self.values[0]
        self.panel.config = await self.panel.bot.db.upsert_watcher_config(
            self.panel.guild_id,
            clan_tag=self.panel.selected_clan.clan_tag,
            clan_name=self.panel.selected_clan.clan_name,
            alert_channel_id=selected.id,
            updated_by=interaction.user.id,
        )
        self.panel.rebuild_components()
        await interaction.response.edit_message(content=self.panel.build_content(), view=self.panel)
        await interaction.followup.send(
            f"Alert channel for **{self.panel.selected_clan.clan_name}** (`{self.panel.selected_clan.clan_tag}`): <#{selected.id}>.",
            ephemeral=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ConfirmAddCurrentMembersView(discord.ui.View):
    """Explicit confirmation before adding all current live clan members during first setup."""

    def __init__(
        self,
        parent: "RosterSettingsView",
        *,
        clan: PakClanProfile,
        live_members: list[LiveClanMember],
        initial_allowlist_tags: frozenset[str] | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.parent = parent
        self.clan = clan
        self.live_members = list(live_members)
        self.initial_allowlist_tags = initial_allowlist_tags

        confirm_btn = discord.ui.Button(
            label=f"Confirm add ({len(live_members)})",
            style=discord.ButtonStyle.success,
            row=0,
        )
        confirm_btn.callback = self._on_confirm
        self.add_item(confirm_btn)

        back_btn = discord.ui.Button(
            label="Back",
            style=discord.ButtonStyle.secondary,
            row=0,
        )
        back_btn.callback = self._on_back
        self.add_item(back_btn)

    def build_content(self) -> str:
        return (
            f"**Confirm first-time roster setup**\n"
            f"Clan: **{self.clan.clan_name}** (`{self.clan.clan_tag}`)\n"
            f"Add all **{len(self.live_members)}** current members to the approved roster?\n"
            f"Skip this and use **Choose players** if visitors are currently in the clan."
        )

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        if not self.parent.can_interact(interaction):
            await interaction.response.send_message(
                "Roster settings require Manage Server permission in the shared PAK server.",
                ephemeral=True,
            )
            return

        ok, updated_cfg, note = await apply_add_current_members(
            self.parent.bot.db,
            guild_id=self.parent.guild_id,
            clan_tag=self.clan.clan_tag,
            clan_name=self.clan.clan_name,
            live_members=self.live_members,
            actor_id=interaction.user.id,
            initial_allowlist_tags=self.initial_allowlist_tags,
        )
        if updated_cfg is not None:
            self.parent.config = updated_cfg
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True  # type: ignore[attr-defined]
        await interaction.response.edit_message(content=note, view=None)
        if ok:
            await interaction.followup.send(
                note,
                ephemeral=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        if not self.parent.can_interact(interaction):
            await interaction.response.send_message(
                "Roster settings require Manage Server permission in the shared PAK server.",
                ephemeral=True,
            )
            return
        self.parent.rebuild_components()
        await interaction.response.edit_message(content=self.parent.build_content(), view=self.parent)


class RosterSettingsView(discord.ui.View):
    """Private officer-only settings panel for /roster settings:True."""

    def __init__(
        self,
        bot: "PakOriginalsBot",
        *,
        guild_id: int,
        clans: tuple[PakClanProfile, ...],
        selected_clan: PakClanProfile | None,
        config: RosterWatcherConfig | None,
    ) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.guild_id = guild_id
        self.clans = clans
        self.selected_clan = selected_clan
        self.config = config
        self.rebuild_components()

    def can_interact(self, interaction: discord.Interaction) -> bool:
        return interaction.guild_id == self.guild_id and is_clan_officer(
            interaction.user, interaction.guild, bot=self.bot
        )

    def rebuild_components(self) -> None:
        self.clear_items()
        if self.clans:
            self.add_item(ClanSettingsSelect(self))
        if self.selected_clan is not None:
            self.add_item(AlertChannelSelect(self))

        if self.config is not None and self.config.is_configured and not self.config.setup_completed:
            choose_btn = discord.ui.Button(
                label="Choose players",
                style=discord.ButtonStyle.primary,
                row=2,
            )
            choose_btn.callback = self._on_choose_players
            self.add_item(choose_btn)

            add_current_btn = discord.ui.Button(
                label="Add current members",
                style=discord.ButtonStyle.secondary,
                row=2,
            )
            add_current_btn.callback = self._on_add_current_members
            self.add_item(add_current_btn)
        elif self.config is not None and self.config.is_configured and self.config.setup_completed:
            toggle_btn = discord.ui.Button(
                label="Turn alerts off" if self.config.enabled else "Turn alerts on",
                style=discord.ButtonStyle.danger if self.config.enabled else discord.ButtonStyle.success,
                row=2,
            )
            toggle_btn.callback = self._on_toggle_alerts
            self.add_item(toggle_btn)

    def build_content(self) -> str:
        if self.selected_clan is None or self.config is None:
            return "**Settings**\nSelect a clan to configure its alert channel and roster."

        clan_text = f"**{self.selected_clan.clan_name}** (`{self.selected_clan.clan_tag}`)"
        channel_text = (
            f"<#{self.config.alert_channel_id}>" if self.config.alert_channel_id else "Not set"
        )
        if not self.config.is_configured:
            alerts_text = "Off"
        elif not self.config.setup_completed:
            alerts_text = "Off (finish first-time setup)"
        else:
            alerts_text = "On" if self.config.enabled else "Off"

        return (
            "**Settings**\n"
            f"Clan: {clan_text}\n"
            f"Alert channel: {channel_text}\n"
            f"Alerts: **{alerts_text}**"
        )

    async def _on_toggle_alerts(self, interaction: discord.Interaction) -> None:
        if not self.can_interact(interaction):
            await interaction.response.send_message(
                "Roster settings require Manage Server permission in the shared PAK server.",
                ephemeral=True,
            )
            return
        if self.config is None or not self.config.is_configured or not self.config.setup_completed:
            await interaction.response.send_message(
                "Finish setup first.",
                ephemeral=True,
            )
            return

        new_state = not self.config.enabled
        self.config = await self.bot.db.upsert_watcher_config(
            self.guild_id,
            clan_tag=self.config.clan_tag,
            enabled=new_state,
            updated_by=interaction.user.id,
        )
        self.rebuild_components()
        await interaction.response.edit_message(content=self.build_content(), view=self)
        clan_label = (
            f"**{self.selected_clan.clan_name}** (`{self.selected_clan.clan_tag}`)"
            if self.selected_clan
            else "Clan"
        )
        await interaction.followup.send(
            f"{clan_label}: {'Alerts on.' if self.config.enabled else 'Alerts off.'}",
            ephemeral=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _on_choose_players(self, interaction: discord.Interaction) -> None:
        if not self.can_interact(interaction):
            await interaction.response.send_message(
                "Roster settings require Manage Server permission in the shared PAK server.",
                ephemeral=True,
            )
            return
        if self.config is None or not self.config.is_configured or not self.config.clan_tag:
            await interaction.response.send_message("Set clan and alert channel first.", ephemeral=True)
            return

        live_members: list[LiveClanMember] = []
        live_warning: str | None = None
        if self.bot.coc_service.configured:
            try:
                snap = await self.bot.coc_service.fetch_clan_snapshot(self.config.clan_tag)
                live_members = list(snap.members)
                _update_roster_cache(self.bot, self.guild_id, self.config.clan_tag, live_members)
            except (CocFetchError, CocConfigurationError):
                live_warning = "Live roster unavailable."
        else:
            live_warning = "CoC API not configured."

        allowlist = await self.bot.db.get_allowlist(self.guild_id, self.config.clan_tag)
        entries = build_editor_entries(live_members, allowlist)
        saved_tags = {normalize_tag(e.player_tag) for e in allowlist}
        picker = RosterManageView(
            self.bot,
            guild_id=self.guild_id,
            config=self.config,
            entries=entries,
            saved_tags=saved_tags,
            live_warning=live_warning,
        )
        await interaction.response.edit_message(content=picker.build_content(), view=picker)

    async def _on_add_current_members(self, interaction: discord.Interaction) -> None:
        if not self.can_interact(interaction):
            await interaction.response.send_message(
                "Roster settings require Manage Server permission in the shared PAK server.",
                ephemeral=True,
            )
            return
        if (
            self.selected_clan is None
            or self.config is None
            or not self.config.is_configured
            or not self.config.clan_tag
        ):
            await interaction.response.send_message("Set clan and alert channel first.", ephemeral=True)
            return
        if self.config.setup_completed:
            await interaction.response.send_message(
                "First-time setup is already completed. Use `/roster add` instead.",
                ephemeral=True,
            )
            return
        if not self.bot.coc_service.configured:
            await interaction.response.send_message(
                "CoC API not configured. Use **Choose players** instead.",
                ephemeral=True,
            )
            return
        try:
            snap = await self.bot.coc_service.fetch_clan_snapshot(self.config.clan_tag)
            live_members = list(snap.members)
            _update_roster_cache(self.bot, self.guild_id, self.config.clan_tag, live_members)
        except (CocFetchError, CocConfigurationError):
            await interaction.response.send_message(
                f"Could not fetch live members for **{self.selected_clan.clan_name}** (`{self.selected_clan.clan_tag}`).",
                ephemeral=True,
            )
            return

        if not live_members:
            await interaction.response.send_message(
                f"No live members found for **{self.selected_clan.clan_name}** (`{self.selected_clan.clan_tag}`).",
                ephemeral=True,
            )
            return

        initial_tags = frozenset(
            normalize_tag(e.player_tag)
            for e in await self.bot.db.get_allowlist(self.guild_id, self.config.clan_tag)
        )
        confirm = ConfirmAddCurrentMembersView(
            self,
            clan=self.selected_clan,
            live_members=live_members,
            initial_allowlist_tags=initial_tags,
        )
        await interaction.response.edit_message(content=confirm.build_content(), view=confirm)


def _cached_or_db_members(
    bot: "PakOriginalsBot",
    guild_id: int,
    clan_tag: str,
    db_members: list[WatchedMember],
) -> list[PlayerCandidate]:
    cached = getattr(bot, "_roster_cache", {}).get((guild_id, normalize_tag(clan_tag)))
    if cached:
        return [PlayerCandidate(tag=normalize_tag(m.tag), name=m.name) for m in cached]
    return [PlayerCandidate(tag=normalize_tag(m.player_tag), name=m.player_name) for m in db_members]


def _update_roster_cache(
    bot: "PakOriginalsBot",
    guild_id: int,
    clan_tag: str,
    members: Sequence[LiveClanMember],
) -> None:
    cache = getattr(bot, "_roster_cache", None)
    if cache is None:
        cache = {}
        setattr(bot, "_roster_cache", cache)
    cache[(guild_id, normalize_tag(clan_tag))] = list(members)


async def _resolve_autocomplete_context(
    interaction: discord.Interaction,
) -> tuple["PakOriginalsBot", int, str] | None:
    bot: PakOriginalsBot = interaction.client  # type: ignore[assignment]
    if (
        interaction.guild_id is None
        or not is_management_guild(bot, interaction.guild_id)
        or not is_clan_officer(interaction.user, interaction.guild, bot=bot)
    ):
        return None
    if not bot.db.connected:
        return None

    namespace = getattr(interaction, "namespace", None)
    explicit_clan = getattr(namespace, "clan", None)
    res = resolve_clan_target(
        bot,
        interaction.guild_id,
        channel=getattr(interaction, "channel", None),
        explicit_clan=explicit_clan if isinstance(explicit_clan, str) else None,
    )
    if not res.allowed or res.error_message or res.ambiguous or not res.clan_tag:
        return None

    auth_guild_id = get_authoritative_guild_id(bot, interaction.guild_id)
    if auth_guild_id is None:
        return None
    return bot, auth_guild_id, res.clan_tag


async def autocomplete_add_player(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    ctx = await _resolve_autocomplete_context(interaction)
    if ctx is None:
        return []
    bot, auth_guild_id, clan_tag = ctx
    cfg = await bot.db.get_watcher_config(auth_guild_id, clan_tag)
    if cfg is None or not cfg.is_configured or not cfg.clan_tag:
        return []

    db_members = await bot.db.get_clan_roster(auth_guild_id, cfg.clan_tag)
    allowlist = await bot.db.get_allowlist(auth_guild_id, cfg.clan_tag)
    allow_tags = {normalize_tag(e.player_tag) for e in allowlist}
    candidates = [
        c
        for c in _cached_or_db_members(bot, auth_guild_id, cfg.clan_tag, db_members)
        if c.tag not in allow_tags
    ]
    ranked = rank_autocomplete_candidates(candidates, current, limit=SELECT_PAGE_SIZE)
    return [app_commands.Choice(name=format_player_label(c.tag, c.name), value=c.tag) for c in ranked]


async def autocomplete_remove_player(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    ctx = await _resolve_autocomplete_context(interaction)
    if ctx is None:
        return []
    bot, auth_guild_id, clan_tag = ctx
    cfg = await bot.db.get_watcher_config(auth_guild_id, clan_tag)
    if cfg is None or not cfg.is_configured or not cfg.clan_tag:
        return []

    allowlist = await bot.db.get_allowlist(auth_guild_id, cfg.clan_tag)
    candidates = [PlayerCandidate(tag=normalize_tag(e.player_tag), name=e.player_name) for e in allowlist]
    ranked = rank_autocomplete_candidates(candidates, current, limit=SELECT_PAGE_SIZE)
    return [app_commands.Choice(name=format_player_label(c.tag, c.name), value=c.tag) for c in ranked]


async def _build_roster_read_embed(
    bot: "PakOriginalsBot",
    *,
    auth_guild_id: int,
    clan_tag: str,
    clan_name: str,
) -> tuple[discord.Embed | None, str | None]:
    cfg = await bot.db.get_watcher_config(auth_guild_id, clan_tag)
    if cfg is None or not cfg.is_configured or not cfg.clan_tag:
        return None, f"**{clan_name}** (`{clan_tag}`) is not set up yet. Run `/roster settings:True` in the shared PAK server."

    live_members: list[LiveClanMember] = []
    live_warning: str | None = None
    if bot.coc_service.configured:
        try:
            snap = await bot.coc_service.fetch_clan_snapshot(cfg.clan_tag)
            live_members = list(snap.members)
            _update_roster_cache(bot, auth_guild_id, cfg.clan_tag, live_members)
        except (CocFetchError, CocConfigurationError):
            live_warning = "Live roster unavailable."
    else:
        live_warning = "CoC API not configured."

    allowlist = await bot.db.get_allowlist(auth_guild_id, cfg.clan_tag)
    not_on_roster, away = compute_discrepancies(live_members, allowlist)
    embed = format_roster_report_embed(
        not_on_roster,
        away,
        live_warning=live_warning,
        clan_name=clan_name,
        clan_tag=clan_tag,
    )
    return embed, None


def build_roster_command() -> app_commands.Command:
    @app_commands.command(
        name="roster",
        description="View or edit the roster",
    )
    @app_commands.guild_only()
    @app_commands.choices(clan=PAK_CLAN_CHOICES)
    @app_commands.autocomplete(add=autocomplete_add_player, remove=autocomplete_remove_player)
    @app_commands.describe(
        clan="Clan (defaults to channel category)",
        settings="Open settings",
        add="Add a player",
        remove="Remove a player",
    )
    async def roster_command(
        interaction: discord.Interaction,
        clan: str | None = None,
        settings: bool | None = None,
        add: str | None = None,
        remove: str | None = None,
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Use this in a server.",
                ephemeral=True,
            )
            return

        active_count = sum([bool(settings), add is not None, remove is not None])
        if active_count > 1:
            await interaction.response.send_message(
                "Choose one option at a time.",
                ephemeral=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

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
        if not bot.db.connected:
            await interaction.response.send_message(
                "Database unavailable.",
                ephemeral=True,
            )
            return

        auth_guild_id = get_authoritative_guild_id(bot, interaction.guild_id)
        assert auth_guild_id is not None

        # 1. /roster settings:True (private officer settings panel in shared PAK management server only)
        if settings:
            if not is_management_guild(bot, interaction.guild_id):
                await interaction.response.send_message(
                    "Roster settings are only allowed in the shared PAK management server.",
                    ephemeral=True,
                )
                return
            if not is_clan_officer(interaction.user, interaction.guild, bot=bot):
                await interaction.response.send_message(
                    "Manage Server permission required.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(thinking=True, ephemeral=True)
            clans = get_pak_clans_for_bot(bot, interaction.guild_id)
            selected_clan: PakClanProfile | None = None
            if not res.ambiguous and res.clan_tag:
                selected_clan = next((c for c in clans if c.clan_tag == res.clan_tag), None)
            elif len(clans) == 1:
                selected_clan = clans[0]

            cfg: RosterWatcherConfig | None = None
            if selected_clan is not None:
                cfg = await bot.db.get_watcher_config(auth_guild_id, selected_clan.clan_tag)
                if cfg is None:
                    cfg = RosterWatcherConfig(
                        guild_id=auth_guild_id,
                        clan_tag=selected_clan.clan_tag,
                        clan_name=selected_clan.clan_name,
                        alert_channel_id=None,
                        enabled=False,
                        seeded_at=None,
                        last_polled_at=None,
                        setup_completed=False,
                    )
            view = RosterSettingsView(
                bot,
                guild_id=auth_guild_id,
                clans=clans,
                selected_clan=selected_clan,
                config=cfg,
            )
            await interaction.followup.send(content=view.build_content(), view=view, ephemeral=True)
            return

        # 2. /roster add:<player>
        if add is not None:
            if not is_management_guild(bot, interaction.guild_id):
                await interaction.response.send_message(
                    "Roster edits are only allowed in the shared PAK management server.",
                    ephemeral=True,
                )
                return
            if not is_clan_officer(interaction.user, interaction.guild, bot=bot):
                await interaction.response.send_message(
                    "Manage Server permission required.",
                    ephemeral=True,
                )
                return
            if res.ambiguous or not res.clan_tag or not res.clan_name:
                await interaction.response.send_message(
                    "Which clan? Please pass the `clan` option (Pak, The Originals, or The Order) so autocomplete and updates target the right roster.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(thinking=True, ephemeral=False)
            cfg = await bot.db.get_watcher_config(auth_guild_id, res.clan_tag)
            if cfg is None or not cfg.is_configured or not cfg.clan_tag:
                await interaction.followup.send(
                    f"**{res.clan_name}** (`{res.clan_tag}`) is not set up yet. Run `/roster settings:True`.",
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            tag = validate_player_tag(add)
            if tag is None:
                await interaction.followup.send(
                    "Enter a valid player tag.",
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            existing_allow = {
                normalize_tag(e.player_tag): e
                for e in await bot.db.get_allowlist(auth_guild_id, cfg.clan_tag)
            }
            if tag in existing_allow:
                label = format_player_label(tag, existing_allow[tag].player_name)
                await interaction.followup.send(
                    f"**{label}** is already on the **{res.clan_name}** (`{res.clan_tag}`) roster.",
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            db_members = await bot.db.get_clan_roster(auth_guild_id, cfg.clan_tag)
            known_names = {
                c.tag: c.name
                for c in _cached_or_db_members(bot, auth_guild_id, cfg.clan_tag, db_members)
                if c.name
            }
            resolved_name = known_names.get(tag)
            if resolved_name is None:
                if not bot.coc_service.configured:
                    await interaction.followup.send(
                        f"Could not verify `{tag}`.",
                        ephemeral=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
                try:
                    info = await bot.coc_service.fetch_player(tag)
                    tag = info.tag
                    resolved_name = info.name
                except (CocFetchError, CocConfigurationError):
                    await interaction.followup.send(
                        f"Could not verify `{tag}`.",
                        ephemeral=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return

            added = await bot.db.add_allowlist_player(
                auth_guild_id,
                cfg.clan_tag,
                tag,
                resolved_name,
                added_by=interaction.user.id,
            )
            label = format_player_label(tag, resolved_name)
            if not added:
                await interaction.followup.send(
                    f"**{label}** is already on the **{res.clan_name}** (`{res.clan_tag}`) roster.",
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            await interaction.followup.send(
                f"Added **{label}** to **{res.clan_name}** (`{res.clan_tag}`).",
                ephemeral=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        # 3. /roster remove:<player>
        if remove is not None:
            if not is_management_guild(bot, interaction.guild_id):
                await interaction.response.send_message(
                    "Roster edits are only allowed in the shared PAK management server.",
                    ephemeral=True,
                )
                return
            if not is_clan_officer(interaction.user, interaction.guild, bot=bot):
                await interaction.response.send_message(
                    "Manage Server permission required.",
                    ephemeral=True,
                )
                return
            if res.ambiguous or not res.clan_tag or not res.clan_name:
                await interaction.response.send_message(
                    "Which clan? Please pass the `clan` option (Pak, The Originals, or The Order) so autocomplete and updates target the right roster.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(thinking=True, ephemeral=False)
            cfg = await bot.db.get_watcher_config(auth_guild_id, res.clan_tag)
            if cfg is None or not cfg.is_configured or not cfg.clan_tag:
                await interaction.followup.send(
                    f"**{res.clan_name}** (`{res.clan_tag}`) is not set up yet. Run `/roster settings:True`.",
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            tag = validate_player_tag(remove)
            if tag is None:
                await interaction.followup.send(
                    "Enter a valid player tag.",
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            existing_allow = {
                normalize_tag(e.player_tag): e
                for e in await bot.db.get_allowlist(auth_guild_id, cfg.clan_tag)
            }
            entry = existing_allow.get(tag)
            if entry is None:
                await interaction.followup.send(
                    f"`{tag}` is not on the **{res.clan_name}** (`{res.clan_tag}`) roster.",
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            removed = await bot.db.remove_allowlist_player(auth_guild_id, cfg.clan_tag, tag)
            label = format_player_label(tag, entry.player_name)
            if removed:
                await interaction.followup.send(
                    f"Removed **{label}** from **{res.clan_name}** (`{res.clan_tag}`).",
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await interaction.followup.send(
                    f"`{tag}` is not on the **{res.clan_name}** (`{res.clan_tag}`) roster.",
                    ephemeral=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            return

        # 4. /roster with no options (or settings:False): public read-only report for any PAK guild member
        if res.ambiguous:
            async def _on_pick(pick_interaction: discord.Interaction, chosen: PakClanProfile) -> None:
                await pick_interaction.response.defer()
                embed, err = await _build_roster_read_embed(
                    bot,
                    auth_guild_id=auth_guild_id,
                    clan_tag=chosen.clan_tag,
                    clan_name=chosen.clan_name,
                )
                if err or embed is None:
                    await pick_interaction.edit_original_response(
                        content=err or "Roster unavailable.",
                        embed=None,
                        view=None,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
                await pick_interaction.edit_original_response(
                    content=None,
                    embed=embed,
                    view=None,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

            selector = ClanSelectView(
                author_id=interaction.user.id,
                clans=res.clans,
                on_select=_on_pick,
            )
            await interaction.response.send_message(
                "Which clan's roster do you want to view?",
                view=selector,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        assert res.clan_tag and res.clan_name
        await interaction.response.defer(thinking=True, ephemeral=False)
        embed, err = await _build_roster_read_embed(
            bot,
            auth_guild_id=auth_guild_id,
            clan_tag=res.clan_tag,
            clan_name=res.clan_name,
        )
        if err or embed is None:
            await interaction.followup.send(
                err or "Roster unavailable.",
                ephemeral=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await interaction.followup.send(
            embed=embed,
            ephemeral=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    return roster_command
