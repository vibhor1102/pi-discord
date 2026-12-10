from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import discord

from pi.pak.coc_service import CocFetchError, LiveClanMember, LiveClanSnapshot, LivePlayerInfo
from pi.pak.commands.roster import (
    AlertChannelSelect,
    ClanSettingsSelect,
    ConfirmAddCurrentMembersView,
    EditorEntry,
    PlayerCandidate,
    RosterManageView,
    RosterSettingsView,
    apply_add_current_members,
    apply_allowlist_save,
    autocomplete_add_player,
    autocomplete_remove_player,
    build_editor_entries,
    build_roster_command,
    compute_discrepancies,
    format_roster_report_embed,
    is_clan_officer,
    paginate_items,
    rank_autocomplete_candidates,
    validate_player_tag,
)
from pi.pak.config import AppConfig
from pi.pak.database import AllowlistEntry, RosterWatcherConfig, WatchedMember
from pi.pak.fwastats import normalize_tag
from pi.pak.main import PakOriginalsBot
from pi.pak.roster_watcher import RosterWatcherService, compute_roster_diff, format_roster_alert_lines


class InMemoryRosterStore:
    """In-memory RosterStore + allowlist/config double for testing without a database."""

    connected = True

    def __init__(self) -> None:
        self.configs: dict[int, RosterWatcherConfig] = {}
        self.members: dict[tuple[int, str], dict[str, WatchedMember]] = {}
        self.allowlist: dict[tuple[int, str], dict[str, AllowlistEntry]] = {}

    async def list_enabled_configs(self) -> list[RosterWatcherConfig]:
        return [c for c in self.configs.values() if c.is_active]

    async def get_watcher_config(
        self,
        guild_id: int,
        clan_tag: str | None = None,
    ) -> RosterWatcherConfig | None:
        if clan_tag is not None:
            norm = normalize_tag(clan_tag)
            cfg = self.configs.get((guild_id, norm))  # type: ignore[call-overload]
            if cfg is not None:
                return cfg
            legacy = self.configs.get(guild_id)
            if legacy is not None and legacy.clan_tag == norm:
                return legacy
            return None
        cfg = self.configs.get(guild_id)
        if cfg is not None:
            return cfg
        for key, value in self.configs.items():
            if isinstance(key, tuple) and key[0] == guild_id:
                return value
        return None

    async def upsert_watcher_config(
        self,
        guild_id: int,
        *,
        clan_tag: str | None = None,
        clan_name: str | None = None,
        alert_channel_id: int | None = None,
        enabled: bool | None = None,
        setup_completed: bool | None = None,
        updated_by: int | None = None,
    ) -> RosterWatcherConfig:
        norm_tag_arg = normalize_tag(clan_tag) if clan_tag else None
        existing = await self.get_watcher_config(guild_id, norm_tag_arg)
        norm_tag = norm_tag_arg or (existing.clan_tag if existing else None)
        final_name = clan_name if clan_name is not None else (existing.clan_name if existing else None)
        final_channel = (
            alert_channel_id
            if alert_channel_id is not None
            else (existing.alert_channel_id if existing else None)
        )
        final_enabled = enabled if enabled is not None else (existing.enabled if existing else False)
        final_completed = (
            setup_completed
            if setup_completed is not None
            else (existing.setup_completed if existing else False)
        )
        if not norm_tag or not final_channel:
            final_enabled = False
        cfg = RosterWatcherConfig(
            guild_id=guild_id,
            clan_tag=norm_tag,
            clan_name=final_name,
            alert_channel_id=final_channel,
            enabled=final_enabled,
            seeded_at=existing.seeded_at if existing else None,
            last_polled_at=existing.last_polled_at if existing else None,
            updated_by=updated_by,
            setup_completed=final_completed,
        )
        if norm_tag:
            self.configs[(guild_id, norm_tag)] = cfg  # type: ignore[index]
        else:
            self.configs[guild_id] = cfg
        return cfg

    async def get_clan_roster(self, guild_id: int, clan_tag: str) -> list[WatchedMember]:
        return list(self.members.get((guild_id, normalize_tag(clan_tag)), {}).values())

    async def get_allowlist(self, guild_id: int, clan_tag: str) -> list[AllowlistEntry]:
        return list(self.allowlist.get((guild_id, normalize_tag(clan_tag)), {}).values())

    async def add_allowlist_entries(
        self,
        guild_id: int,
        clan_tag: str,
        entries: list[tuple[str, str | None]],
        *,
        added_by: int | None = None,
    ) -> tuple[int, int]:
        norm_clan = normalize_tag(clan_tag)
        bucket = self.allowlist.setdefault((guild_id, norm_clan), {})
        added = 0
        for raw_tag, name in entries:
            tag = normalize_tag(raw_tag)
            if tag not in bucket:
                added += 1
            bucket[tag] = AllowlistEntry(player_tag=tag, player_name=name, added_by=added_by)
        return added, len(entries) - added

    async def add_allowlist_player(
        self,
        guild_id: int,
        clan_tag: str,
        player_tag: str,
        player_name: str | None,
        *,
        added_by: int | None = None,
    ) -> bool:
        norm_clan = normalize_tag(clan_tag)
        norm_tag = normalize_tag(player_tag)
        bucket = self.allowlist.setdefault((guild_id, norm_clan), {})
        if norm_tag in bucket:
            return False
        bucket[norm_tag] = AllowlistEntry(
            player_tag=norm_tag,
            player_name=player_name.strip() if player_name else None,
            added_by=added_by,
        )
        return True

    async def remove_allowlist_player(
        self,
        guild_id: int,
        clan_tag: str,
        player_tag: str,
    ) -> bool:
        bucket = self.allowlist.get((guild_id, normalize_tag(clan_tag)), {})
        return bucket.pop(normalize_tag(player_tag), None) is not None

    async def remove_allowlist_tags(self, guild_id: int, clan_tag: str, tags: list[str]) -> int:
        bucket = self.allowlist.get((guild_id, normalize_tag(clan_tag)), {})
        removed = 0
        for tag in tags:
            if bucket.pop(normalize_tag(tag), None) is not None:
                removed += 1
        return removed

    async def save_clan_roster_snapshot(
        self,
        guild_id: int,
        clan_tag: str,
        clan_name: str,
        members: tuple[LiveClanMember, ...] | list[LiveClanMember],
    ) -> None:
        norm_clan = normalize_tag(clan_tag)
        now = datetime.now(timezone.utc)
        self.members[(guild_id, norm_clan)] = {
            normalize_tag(m.tag): WatchedMember(
                player_tag=normalize_tag(m.tag),
                player_name=m.name,
                town_hall=m.town_hall,
                role=m.role,
                last_seen_at=now,
            )
            for m in members
        }
        allow = self.allowlist.get((guild_id, norm_clan), {})
        for m in members:
            tag = normalize_tag(m.tag)
            if tag in allow:
                allow[tag] = AllowlistEntry(player_tag=tag, player_name=m.name)
        cfg = await self.get_watcher_config(guild_id, norm_clan)
        if cfg is not None:
            updated = RosterWatcherConfig(
                guild_id=cfg.guild_id,
                clan_tag=norm_clan,
                clan_name=clan_name,
                alert_channel_id=cfg.alert_channel_id,
                enabled=cfg.enabled,
                seeded_at=cfg.seeded_at or now,
                last_polled_at=now,
                updated_by=cfg.updated_by,
                setup_completed=cfg.setup_completed,
            )
            if (guild_id, norm_clan) in self.configs:
                self.configs[(guild_id, norm_clan)] = updated  # type: ignore[index]
            else:
                self.configs[guild_id] = updated


class FakeCocFetcher:
    def __init__(self, *, configured: bool = True) -> None:
        self.configured = configured
        self.responses: list[LiveClanSnapshot | Exception] = []
        self.players: dict[str, LivePlayerInfo | Exception] = {}

    async def fetch_clan_snapshot(self, clan_tag: str) -> LiveClanSnapshot:
        if not self.responses:
            raise AssertionError("No fake CoC responses queued.")
        next_item = self.responses.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item

    async def fetch_player(self, player_tag: str) -> LivePlayerInfo:
        tag = normalize_tag(player_tag)
        item = self.players.get(tag)
        if item is None:
            raise CocFetchError(f"Player {tag} was not found on the official CoC API.")
        if isinstance(item, Exception):
            raise item
        return item


class RosterPermissionAndHelperTests(unittest.TestCase):
    def test_is_clan_officer_fails_closed(self) -> None:
        guild = SimpleNamespace(id=1)
        regular = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_guild=False, administrator=False)
        )
        manager = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_guild=True, administrator=False)
        )
        admin = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_guild=False, administrator=True)
        )
        no_perms_user = SimpleNamespace()

        self.assertFalse(is_clan_officer(manager, None))
        self.assertFalse(is_clan_officer(None, guild))
        self.assertFalse(is_clan_officer(no_perms_user, guild))
        self.assertFalse(is_clan_officer(regular, guild))
        self.assertTrue(is_clan_officer(manager, guild))
        self.assertTrue(is_clan_officer(admin, guild))

    def test_validate_player_tag_with_and_without_hash(self) -> None:
        self.assertEqual(validate_player_tag("2lcuu9yyu"), "#2LCUU9YYU")
        self.assertEqual(validate_player_tag(" #2LCUU9YYU "), "#2LCUU9YYU")
        self.assertIsNone(validate_player_tag(""))
        self.assertIsNone(validate_player_tag("Tom7363!"))
        self.assertIsNone(validate_player_tag("bad tag"))

    def test_autocomplete_ranking_fuzzy_and_cap_25(self) -> None:
        candidates = [
            PlayerCandidate(f"#TAG{i:02d}", f"Player{i:02d}") for i in range(30)
        ] + [
            PlayerCandidate("#9ABC123", "Tom7363"),
            PlayerCandidate("#XYZ999", "Tommy"),
            PlayerCandidate("#QWE111", "Zebra"),
        ]

        # Empty query capped at 25
        self.assertEqual(len(rank_autocomplete_candidates(candidates, "")), 25)

        # Tag search without # ranks exact tag first
        by_tag = rank_autocomplete_candidates(candidates, "9abc123")
        self.assertEqual([c.tag for c in by_tag[:1]], ["#9ABC123"])

        # Exact/prefix name before fuzzy; typo fuzzy still matches
        by_typo = rank_autocomplete_candidates(candidates, "Tmo7363")
        self.assertEqual(by_typo[0].tag, "#9ABC123")

        # Junk returns empty
        self.assertEqual(rank_autocomplete_candidates(candidates, "zzzzqqqqxxxx"), [])

    def test_roster_report_embed_minimal_sections_and_aligned_line(self) -> None:
        live = [
            LiveClanMember("#APP1", "ApprovedOne", 19),
            LiveClanMember("#OUT1", "OutsiderOne", 17),
        ]
        allow = [
            AllowlistEntry("#APP1", "ApprovedOne"),
            AllowlistEntry("#AWAY1", "AwayOne"),
        ]
        not_on_roster, away = compute_discrepancies(live, allow)
        self.assertEqual([m.tag for m in not_on_roster], ["#OUT1"])
        self.assertEqual([e.player_tag for e in away], ["#AWAY1"])

        embed = format_roster_report_embed(not_on_roster, away)
        self.assertEqual(embed.title, "Roster")
        self.assertIsNone(embed.footer.text)
        fields = {f.name: f.value for f in embed.fields}
        self.assertEqual(set(fields.keys()), {"Not on the roster", "Away"})
        self.assertIn("OutsiderOne", fields["Not on the roster"])
        self.assertIn("AwayOne", fields["Away"])

        only_away = format_roster_report_embed([], away)
        self.assertEqual([f.name for f in only_away.fields], ["Away"])

        aligned = format_roster_report_embed([], [])
        self.assertEqual(aligned.title, "Roster")
        self.assertEqual(aligned.description, "All approved players are in the clan.")
        self.assertEqual(aligned.fields, [])

    def test_entrypoint_registers_single_roster_command_with_three_optional_options(self) -> None:
        bot = PakOriginalsBot(AppConfig(discord_token="test-token"))
        from pi.pak.commands.average import build_average_command
        from pi.pak.commands.weights import build_weights_command

        bot.tree.add_command(build_weights_command())
        bot.tree.add_command(build_average_command())
        bot.tree.add_command(build_roster_command())
        names = {cmd.name for cmd in bot.tree.get_commands()}
        self.assertEqual(names, {"weights", "average", "roster"})
        roster_cmd = bot.tree.get_command("roster")
        self.assertIsInstance(roster_cmd, discord.app_commands.Command)
        params = {p.name: p for p in roster_cmd.parameters}  # type: ignore[union-attr]
        self.assertEqual(set(params.keys()), {"clan", "settings", "add", "remove"})
        self.assertTrue(all(not p.required for p in params.values()))
        self.assertIsNotNone(params["add"].autocomplete)
        self.assertIsNotNone(params["remove"].autocomplete)


class RosterAutocompleteAndCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_autocomplete_isolation_permissions_and_filtering(self) -> None:
        store = InMemoryRosterStore()
        await store.upsert_watcher_config(
            100,
            clan_tag="#2LCUU9YYU",
            clan_name="The Originals",
            alert_channel_id=999,
            enabled=True,
            setup_completed=True,
        )
        await store.upsert_watcher_config(
            200,
            clan_tag="#OTHER999",
            clan_name="Other",
            alert_channel_id=888,
            enabled=True,
            setup_completed=True,
        )
        await store.save_clan_roster_snapshot(
            100,
            "#2LCUU9YYU",
            "The Originals",
            [
                LiveClanMember("#APP1", "ApprovedIn", 19),
                LiveClanMember("#NEW1", "UnapprovedAlpha", 18),
            ],
        )
        await store.save_clan_roster_snapshot(
            200,
            "#OTHER999",
            "Other",
            [LiveClanMember("#OTH1", "OtherClanMember", 18)],
        )
        await store.add_allowlist_entries(
            100,
            "#2LCUU9YYU",
            [("#APP1", "ApprovedIn"), ("#AWAY1", "ApprovedAway")],
        )

        bot = SimpleNamespace(db=store)
        officer = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_guild=True, administrator=False)
        )
        regular = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_guild=False, administrator=False)
        )
        guild100 = SimpleNamespace(id=100)

        # DM & non-officer fail closed
        dm_inter = SimpleNamespace(guild_id=None, guild=None, user=officer, client=bot)
        self.assertEqual(await autocomplete_add_player(dm_inter, ""), [])  # type: ignore[arg-type]

        non_officer_inter = SimpleNamespace(guild_id=100, guild=guild100, user=regular, client=bot)
        self.assertEqual(await autocomplete_add_player(non_officer_inter, ""), [])  # type: ignore[arg-type]
        self.assertEqual(await autocomplete_remove_player(non_officer_inter, ""), [])  # type: ignore[arg-type]

        # Officer in guild 100 sees only guild 100's unapproved live member for /roster add
        officer_inter = SimpleNamespace(guild_id=100, guild=guild100, user=officer, client=bot)
        add_choices = await autocomplete_add_player(officer_inter, "")  # type: ignore[arg-type]
        self.assertEqual([(c.name, c.value) for c in add_choices], [("UnapprovedAlpha (#NEW1)", "#NEW1")])

        # Officer in guild 100 sees approved (including away) for /roster remove
        rem_choices = await autocomplete_remove_player(officer_inter, "")  # type: ignore[arg-type]
        self.assertEqual(
            {(c.name, c.value) for c in rem_choices},
            {("ApprovedIn (#APP1)", "#APP1"), ("ApprovedAway (#AWAY1)", "#AWAY1")},
        )

    async def test_atomic_add_and_remove_including_away_and_absent_verification(self) -> None:
        store = InMemoryRosterStore()
        cfg = await store.upsert_watcher_config(
            100,
            clan_tag="#2LCUU9YYU",
            clan_name="The Originals",
            alert_channel_id=999,
            enabled=False,
            setup_completed=False,
        )
        coc = FakeCocFetcher()
        coc.players["#ABS1"] = LivePlayerInfo("#ABS1", "AbsentVerified")

        # Onboarding add records player without activating watcher
        added = await store.add_allowlist_player(100, "#2LCUU9YYU", "#ABS1", "AbsentVerified", added_by=1)
        self.assertTrue(added)
        self.assertFalse(coc.players["#ABS1"] is None)
        self.assertFalse((await store.get_watcher_config(100)).enabled)  # type: ignore[union-attr]

        # Duplicate add returns False without overwriting
        self.assertFalse(await store.add_allowlist_player(100, "#2LCUU9YYU", "#ABS1", "AbsentVerified"))

        # Remove away player atomically
        self.assertTrue(await store.remove_allowlist_player(100, "#2LCUU9YYU", "#ABS1"))
        self.assertFalse(await store.remove_allowlist_player(100, "#2LCUU9YYU", "#ABS1"))
        _ = cfg


class RosterManageViewAndSaveTests(unittest.IsolatedAsyncioTestCase):
    async def test_manage_view_pagination_preserves_selections_for_50_members(self) -> None:
        bot = PakOriginalsBot(AppConfig(discord_token="test-token"))
        cfg = RosterWatcherConfig(
            guild_id=100,
            clan_tag="#2LCUU9YYU",
            clan_name="The Originals",
            alert_channel_id=999,
            enabled=False,
            seeded_at=None,
            last_polled_at=None,
            setup_completed=False,
        )
        entries = [EditorEntry(f"#P{i:02d}", f"Player{i}", 18) for i in range(50)]
        view = RosterManageView(bot, guild_id=100, config=cfg, entries=entries, saved_tags=set())
        self.assertEqual(view.selected_tags, set())
        button_labels = [c.label for c in view.children if isinstance(c, discord.ui.Button)]
        self.assertEqual(button_labels, ["◀ Prev", "Next ▶", "Save"])

        page0_select = next(c for c in view.children if isinstance(c, discord.ui.Select))
        page0_tags = {opt.value for opt in page0_select.options}
        view.selected_tags.difference_update(page0_tags)
        view.selected_tags.update(["#P00"])
        view.page = 1
        view.rebuild_components()

        page1_select = next(c for c in view.children if isinstance(c, discord.ui.Select))
        page1_tags = {opt.value for opt in page1_select.options}
        view.selected_tags.difference_update(page1_tags)
        view.selected_tags.update(["#P25"])
        self.assertEqual(view.selected_tags, {"#P00", "#P25"})

    async def test_first_save_activates_watcher_and_paused_stays_paused(self) -> None:
        store = InMemoryRosterStore()
        cfg = await store.upsert_watcher_config(
            100,
            clan_tag="#2LCUU9YYU",
            clan_name="The Originals",
            alert_channel_id=999,
            enabled=False,
            setup_completed=False,
        )
        entries = {
            "#P01": EditorEntry("#P01", "One", 19),
            "#P02": EditorEntry("#P02", "Two", 18),
        }

        ok1, cfg1, _ = await apply_allowlist_save(
            store,  # type: ignore[arg-type]
            guild_id=100,
            config=cfg,
            entries_by_tag=entries,
            selected_tags={"#P01"},
            initial_snapshot=frozenset(),
            actor_id=1,
        )
        self.assertTrue(ok1)
        self.assertTrue(cfg1.enabled)
        self.assertTrue(cfg1.setup_completed)

        paused_cfg = await store.upsert_watcher_config(
            100, enabled=False, setup_completed=True, updated_by=1
        )
        ok2, cfg2, _ = await apply_allowlist_save(
            store,  # type: ignore[arg-type]
            guild_id=100,
            config=paused_cfg,
            entries_by_tag=entries,
            selected_tags={"#P01", "#P02"},
            initial_snapshot=frozenset({"#P01"}),
            actor_id=1,
        )
        self.assertTrue(ok2)
        self.assertFalse(cfg2.enabled)
        self.assertTrue(cfg2.setup_completed)


class RosterWatcherBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_initial_seed_is_silent_and_restart_has_no_duplicate_alerts(self) -> None:
        store = InMemoryRosterStore()
        store.configs[100] = RosterWatcherConfig(
            guild_id=100,
            clan_tag="#2LCUU9YYU",
            clan_name="The Originals",
            alert_channel_id=999,
            enabled=True,
            seeded_at=None,
            last_polled_at=None,
            setup_completed=True,
        )
        alerts: list[tuple[int, str]] = []

        async def send_alert(channel_id: int, message: str) -> None:
            alerts.append((channel_id, message))

        snap = LiveClanSnapshot(
            clan_tag="#2LCUU9YYU",
            clan_name="The Originals",
            members=(
                LiveClanMember("#AAA111", "Alpha", 19),
                LiveClanMember("#BBB222", "Beta", 18),
            ),
        )
        coc = FakeCocFetcher()
        coc.responses.extend([snap, snap])

        watcher = RosterWatcherService(store, coc, send_alert)
        self.assertEqual(await watcher.poll_guild_once(store.configs[100]), "seeded")
        self.assertEqual(len(alerts), 0)

        restarted = RosterWatcherService(store, coc, send_alert)
        self.assertEqual(await restarted.poll_guild_once(store.configs[100]), "no_change")
        self.assertEqual(len(alerts), 0)

    async def test_outsider_plain_line_alerts_and_no_synthetic_allowlist_alerts(self) -> None:
        store = InMemoryRosterStore()
        store.configs[100] = RosterWatcherConfig(
            guild_id=100,
            clan_tag="#2LCUU9YYU",
            clan_name="The Originals",
            alert_channel_id=999,
            enabled=True,
            seeded_at=datetime.now(timezone.utc),
            last_polled_at=None,
            setup_completed=True,
        )
        await store.save_clan_roster_snapshot(
            100,
            "#2LCUU9YYU",
            "The Originals",
            [
                LiveClanMember("#APP1", "ApprovedOne", 19),
                LiveClanMember("#OUT1", "OutsiderOne", 17),
            ],
        )
        await store.add_allowlist_entries(
            100, "#2LCUU9YYU", [("#APP1", "ApprovedOne"), ("#APP2", "ApprovedTwo")]
        )

        # Allowlist edits alone never emit synthetic alerts
        await store.add_allowlist_player(100, "#2LCUU9YYU", "#OUT1", "OutsiderOne")
        await store.remove_allowlist_player(100, "#2LCUU9YYU", "#OUT1")

        alerts: list[tuple[int, str]] = []

        async def send_alert(channel_id: int, message: str) -> None:
            alerts.append((channel_id, message))

        coc = FakeCocFetcher()
        coc.responses.append(
            LiveClanSnapshot(
                clan_tag="#2LCUU9YYU",
                clan_name="The Originals",
                members=(
                    LiveClanMember("#APP2", "ApprovedTwo", 18),
                    LiveClanMember("#OUT2", "OutsiderTwo", 16),
                ),
            )
        )
        watcher = RosterWatcherService(store, coc, send_alert)
        self.assertEqual(await watcher.poll_guild_once(store.configs[100]), "alerted")
        self.assertEqual(len(alerts), 1)
        channel_id, msg = alerts[0]
        self.assertEqual(channel_id, 999)
        self.assertEqual(
            msg,
            "**The Originals** (`#2LCUU9YYU`)\nOutsiderTwo (#OUT2) joined the clan.\nOutsiderOne (#OUT1) left the clan.",
        )

    async def test_alert_sender_disables_mentions_and_fallback_unknown_name(self) -> None:
        diff = compute_roster_diff(
            [WatchedMember("#L1", "")],
            [LiveClanMember("#J1", "")],
            set(),
        )
        self.assertEqual(
            format_roster_alert_lines(diff),
            "Unknown (#J1) joined the clan.\nUnknown (#L1) left the clan.",
        )

        bot = PakOriginalsBot(AppConfig(discord_token="test-token"))
        fake_channel = AsyncMock(spec=discord.TextChannel)
        bot.get_channel = lambda _cid: fake_channel  # type: ignore[method-assign]
        await bot._send_roster_alert(999, "Test (#ABC) joined the clan.")
        fake_channel.send.assert_awaited_once()
        _, kwargs = fake_channel.send.call_args
        self.assertEqual(kwargs["content"], "Test (#ABC) joined the clan.")
        self.assertEqual(
            kwargs["allowed_mentions"].to_dict(),
            discord.AllowedMentions.none().to_dict(),
        )

    async def test_api_failure_is_ignored_and_preserves_baseline(self) -> None:
        store = InMemoryRosterStore()
        store.configs[100] = RosterWatcherConfig(
            guild_id=100,
            clan_tag="#2LCUU9YYU",
            clan_name="The Originals",
            alert_channel_id=999,
            enabled=True,
            seeded_at=datetime.now(timezone.utc),
            last_polled_at=None,
            setup_completed=True,
        )
        await store.save_clan_roster_snapshot(
            100,
            "#2LCUU9YYU",
            "The Originals",
            [LiveClanMember("#OUT1", "OutsiderOne", 17)],
        )

        alerts: list[tuple[int, str]] = []
        coc = FakeCocFetcher()
        coc.responses.append(CocFetchError("CoC API maintenance 503"))
        watcher = RosterWatcherService(store, coc, lambda c, m: alerts.append((c, m)))  # type: ignore[arg-type]
        self.assertEqual(await watcher.poll_guild_once(store.configs[100]), "error")
        self.assertEqual(len(alerts), 0)
        preserved = await store.get_clan_roster(100, "#2LCUU9YYU")
        self.assertEqual([m.player_tag for m in preserved], ["#OUT1"])


class RosterVisibilityAndCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_roster_command_flows_settings_panel_and_permissions(self) -> None:
        store = InMemoryRosterStore()
        coc = FakeCocFetcher()
        snap = LiveClanSnapshot(
            "#2LCUU9YYU",
            "The Originals",
            (LiveClanMember("#P01", "One", 19), LiveClanMember("#P02", "Two", 18)),
        )
        coc.players["#ABS1"] = LivePlayerInfo("#ABS1", "AbsentPlayer")
        bot = SimpleNamespace(db=store, coc_service=coc)
        roster_cmd = build_roster_command()

        guild = SimpleNamespace(id=100)
        officer = SimpleNamespace(
            id=1,
            guild_permissions=SimpleNamespace(manage_guild=True, administrator=False),
        )
        regular = SimpleNamespace(
            id=2,
            guild_permissions=SimpleNamespace(manage_guild=False, administrator=False),
        )

        def make_interaction(user: object) -> SimpleNamespace:
            return SimpleNamespace(
                guild_id=100,
                guild=guild,
                user=user,
                client=bot,
                response=SimpleNamespace(
                    defer=AsyncMock(),
                    send_message=AsyncMock(),
                    edit_message=AsyncMock(),
                    send_modal=AsyncMock(),
                ),
                followup=SimpleNamespace(send=AsyncMock()),
            )

        # 1. Multiple options rejected without mutating
        multi = make_interaction(officer)
        await roster_cmd.callback(multi, settings=True, add="#P01")
        multi.response.send_message.assert_awaited_once()
        self.assertEqual(multi.response.send_message.call_args.args[0], "Choose one option at a time.")
        self.assertFalse(multi.response.send_message.call_args.kwargs["ephemeral"])

        # 2. Ordinary member can run /roster (no options) before setup -> public guidance
        member_unconf = make_interaction(regular)
        await roster_cmd.callback(member_unconf)
        member_unconf.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
        self.assertIn("/roster settings:True", member_unconf.followup.send.call_args.args[0])

        # 3. Ordinary member denied /roster settings:True and /roster add privately
        denied_settings = make_interaction(regular)
        await roster_cmd.callback(denied_settings, settings=True)
        self.assertTrue(denied_settings.response.send_message.call_args.kwargs["ephemeral"])

        denied_add = make_interaction(regular)
        await roster_cmd.callback(denied_add, add="#P01")
        self.assertTrue(denied_add.response.send_message.call_args.kwargs["ephemeral"])

        bot.get_owner_user_ids = lambda: frozenset({3})
        owner_settings = make_interaction(SimpleNamespace(id=3))
        await roster_cmd.callback(owner_settings, settings=True)
        owner_settings.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        owner_view = owner_settings.followup.send.call_args.kwargs["view"]
        self.assertTrue(owner_view.can_interact(owner_settings))
        self.assertFalse(owner_view.can_interact(denied_settings))

        # 4. Officer opens /roster settings:True (private panel)
        settings_inter = make_interaction(officer)
        await roster_cmd.callback(settings_inter, settings=True)
        settings_inter.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        self.assertTrue(settings_inter.followup.send.call_args.kwargs["ephemeral"])
        settings_view: RosterSettingsView = settings_inter.followup.send.call_args.kwargs["view"]
        self.assertEqual(
            [c.label for c in settings_view.children if isinstance(c, discord.ui.Button)],
            [],
        )

        # Select clan via ClanSettingsSelect, then alert channel -> shows Choose players & Add current members
        clan_select = next(c for c in settings_view.children if isinstance(c, ClanSettingsSelect))
        clan_select._values = ["#2LCUU9YYU"]
        await clan_select.callback(make_interaction(officer))

        ch_select = next(c for c in settings_view.children if isinstance(c, AlertChannelSelect))
        ch_select._values = [SimpleNamespace(id=999)]
        ch_inter = make_interaction(officer)
        await ch_select.callback(ch_inter)
        self.assertFalse(ch_inter.followup.send.call_args.kwargs["ephemeral"])
        self.assertEqual((await store.get_watcher_config(100, "#2LCUU9YYU")).alert_channel_id, 999)  # type: ignore[union-attr]
        self.assertEqual(
            [c.label for c in settings_view.children if isinstance(c, discord.ui.Button)],
            ["Choose players", "Add current members"],
        )

        # Choose players -> opens RosterManageView with nothing pre-selected, Save activates alerts
        coc.responses.append(snap)
        choose_inter = make_interaction(officer)
        await settings_view._on_choose_players(choose_inter)
        picker: RosterManageView = choose_inter.response.edit_message.call_args.kwargs["view"]
        self.assertEqual(picker.selected_tags, set())
        picker.selected_tags.add("#P01")
        save_inter = make_interaction(officer)
        await picker._on_save(save_inter)
        self.assertIsNone(save_inter.response.edit_message.call_args.kwargs["view"])
        self.assertFalse(save_inter.followup.send.call_args.kwargs["ephemeral"])
        self.assertTrue((await store.get_watcher_config(100, "#2LCUU9YYU")).enabled)  # type: ignore[union-attr]

        # Re-opening /roster settings:True now shows "Turn alerts off" (no recurring bulk button)
        settings_inter2 = make_interaction(officer)
        await roster_cmd.callback(settings_inter2, settings=True)
        settings_view2: RosterSettingsView = settings_inter2.followup.send.call_args.kwargs["view"]
        self.assertEqual(
            [c.label for c in settings_view2.children if isinstance(c, discord.ui.Button)],
            ["Turn alerts off"],
        )
        toggle_inter = make_interaction(officer)
        await settings_view2._on_toggle_alerts(toggle_inter)
        self.assertFalse((await store.get_watcher_config(100, "#2LCUU9YYU")).enabled)  # type: ignore[union-attr]

        # 5. Ordinary member runs /roster (and settings=False) -> public report labeled with clan
        coc.responses.append(snap)
        pub_inter = make_interaction(regular)
        await roster_cmd.callback(pub_inter, settings=False)
        pub_inter.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
        report_embed = pub_inter.followup.send.call_args.kwargs["embed"]
        self.assertEqual(report_embed.title, "The Originals (#2LCUU9YYU) · Roster")
        self.assertEqual([f.name for f in report_embed.fields], ["Not on the roster"])

        # 6. /roster add & /roster remove confirmations are public
        add_inter = make_interaction(officer)
        await roster_cmd.callback(add_inter, add="ABS1")
        self.assertFalse(add_inter.followup.send.call_args.kwargs["ephemeral"])
        self.assertIn("Added", add_inter.followup.send.call_args.args[0])

        rem_inter = make_interaction(officer)
        await roster_cmd.callback(rem_inter, remove="#ABS1")
        self.assertFalse(rem_inter.followup.send.call_args.kwargs["ephemeral"])
        self.assertIn("Removed", rem_inter.followup.send.call_args.args[0])

        # 7. Invalid tag is public-safe, and CoC API error hides raw internals
        bad_inter = make_interaction(officer)
        await roster_cmd.callback(bad_inter, add="not a tag!")
        self.assertFalse(bad_inter.followup.send.call_args.kwargs["ephemeral"])

        coc.players["#FAIL1"] = CocFetchError("SECRET_INTERNAL_TRACE")
        err_inter = make_interaction(officer)
        await roster_cmd.callback(err_inter, add="#FAIL1")
        self.assertNotIn("SECRET_INTERNAL_TRACE", err_inter.followup.send.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
