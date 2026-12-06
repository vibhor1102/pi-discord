from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from pi.pak.coc_service import LiveClanMember, LiveClanSnapshot
from pi.pak.commands import ClanSelectView, resolve_clan_target
from pi.pak.commands.average import build_average_command
from pi.pak.commands.roster import (
    AlertChannelSelect,
    ClanSettingsSelect,
    ConfirmAddCurrentMembersView,
    RosterSettingsView,
    autocomplete_add_player,
    autocomplete_remove_player,
    build_roster_command,
)
from pi.pak.commands.weights import build_weights_command
from pi.pak.database import Database, RosterWatcherConfig
from pi.pak.fwastats import ClanSummary, MemberWeight
from pi.pak.roster_watcher import RosterWatcherService
from pi.profiles import (
    PRODUCTION_PAK_CLANS,
    PRODUCTION_PAK_MANAGEMENT_GUILD_ID,
    PRODUCTION_PROFILE,
    TEST_PROFILE,
    PakClanProfile,
    PakGuildProfile,
)
from pi.unified_bot import UnifiedConfig, UnifiedDiscordBot, _ScopedRosterStore


def _make_member_user(user_id: int, *, manage_guild: bool = False, admin: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        guild_permissions=SimpleNamespace(manage_guild=manage_guild, administrator=admin),
    )


def _make_interaction(
    bot: object,
    *,
    guild_id: int,
    user: object,
    channel: object = None,
    namespace: object = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        client=bot,
        guild_id=guild_id,
        guild=SimpleNamespace(id=guild_id),
        user=user,
        channel=channel,
        namespace=namespace,
        response=SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
            edit_message=AsyncMock(),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


class _InMemoryThreeClanStore:
    connected = True

    def __init__(self) -> None:
        self.configs: dict[tuple[int, str], RosterWatcherConfig] = {}
        self.members: dict[tuple[int, str], list[SimpleNamespace]] = {}
        self.allowlist: dict[tuple[int, str], dict[str, SimpleNamespace]] = {}

    async def get_watcher_config(self, guild_id: int, clan_tag: str | None = None) -> RosterWatcherConfig | None:
        if clan_tag is not None:
            return self.configs.get((guild_id, clan_tag))
        for (gid, _), cfg in self.configs.items():
            if gid == guild_id:
                return cfg
        return None

    async def list_enabled_configs(self) -> list[RosterWatcherConfig]:
        return [c for c in self.configs.values() if c.is_active]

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
        assert clan_tag is not None
        existing = self.configs.get((guild_id, clan_tag))
        cfg = RosterWatcherConfig(
            guild_id=guild_id,
            clan_tag=clan_tag,
            clan_name=clan_name if clan_name is not None else (existing.clan_name if existing else None),
            alert_channel_id=(
                alert_channel_id
                if alert_channel_id is not None
                else (existing.alert_channel_id if existing else None)
            ),
            enabled=enabled if enabled is not None else (existing.enabled if existing else False),
            seeded_at=existing.seeded_at if existing else None,
            last_polled_at=existing.last_polled_at if existing else None,
            updated_by=updated_by,
            setup_completed=(
                setup_completed
                if setup_completed is not None
                else (existing.setup_completed if existing else False)
            ),
        )
        self.configs[(guild_id, clan_tag)] = cfg
        return cfg

    async def get_clan_roster(self, guild_id: int, clan_tag: str) -> list[SimpleNamespace]:
        return list(self.members.get((guild_id, clan_tag), []))

    async def save_clan_roster_snapshot(
        self,
        guild_id: int,
        clan_tag: str,
        clan_name: str,
        members: list[LiveClanMember] | tuple[LiveClanMember, ...],
    ) -> None:
        self.members[(guild_id, clan_tag)] = [
            SimpleNamespace(player_tag=m.tag, player_name=m.name, town_hall=m.town_hall, role=m.role)
            for m in members
        ]
        existing = self.configs.get((guild_id, clan_tag))
        if existing is not None:
            self.configs[(guild_id, clan_tag)] = RosterWatcherConfig(
                guild_id=existing.guild_id,
                clan_tag=existing.clan_tag,
                clan_name=clan_name,
                alert_channel_id=existing.alert_channel_id,
                enabled=existing.enabled,
                seeded_at=existing.seeded_at or datetime.now(timezone.utc),
                last_polled_at=datetime.now(timezone.utc),
                updated_by=existing.updated_by,
                setup_completed=existing.setup_completed,
            )

    async def get_allowlist(self, guild_id: int, clan_tag: str) -> list[SimpleNamespace]:
        return list(self.allowlist.get((guild_id, clan_tag), {}).values())

    async def add_allowlist_entries(
        self,
        guild_id: int,
        clan_tag: str,
        entries: list[tuple[str, str | None]],
        *,
        added_by: int | None = None,
    ) -> tuple[int, int]:
        bucket = self.allowlist.setdefault((guild_id, clan_tag), {})
        added = 0
        for tag, name in entries:
            if tag not in bucket:
                added += 1
            bucket[tag] = SimpleNamespace(player_tag=tag, player_name=name, added_by=added_by)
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
        bucket = self.allowlist.setdefault((guild_id, clan_tag), {})
        if player_tag in bucket:
            return False
        bucket[player_tag] = SimpleNamespace(player_tag=player_tag, player_name=player_name, added_by=added_by)
        return True

    async def remove_allowlist_player(self, guild_id: int, clan_tag: str, player_tag: str) -> bool:
        bucket = self.allowlist.setdefault((guild_id, clan_tag), {})
        return bucket.pop(player_tag, None) is not None


class ThreeClanProfileAndResolutionTests(unittest.TestCase):
    def test_production_profile_and_test_isolation(self) -> None:
        self.assertEqual(PRODUCTION_PROFILE.pak_management_guild_id, 873498658946027552)
        self.assertEqual(
            [(c.clan_tag, c.clan_name, c.category_id) for c in PRODUCTION_PROFILE.pak_clans],
            [
                ("#9J2YLC98", "Pak", 873504563561394226),
                ("#2LCUU9YYU", "The Originals", 1207650267697381427),
                ("#2QR0Q8QYL", "The Order", 1203309544621608980),
            ],
        )
        self.assertIsNone(TEST_PROFILE.pak_management_guild_id)
        self.assertEqual(TEST_PROFILE.pak_clans, ())

        test_cfg = UnifiedConfig.from_env(
            {
                "PI_TEST_MODE": "true",
                "PAK_TEST_GUILD_ID": "999000111",
                "DATABASE_URL": "postgresql://localhost:5432/testdb",
                "PI_DISCORD_TOKEN": "test-tok",
            }
        )
        self.assertEqual(test_cfg.pak_management_guild_id, 999000111)
        self.assertEqual([c.clan_tag for c in test_cfg.pak_clans], ["#9J2YLC98", "#2LCUU9YYU", "#2QR0Q8QYL"])
        self.assertTrue(all(c.category_id is None for c in test_cfg.pak_clans))

    def test_category_thread_explicit_override_and_ambiguity(self) -> None:
        fake_bot = SimpleNamespace(
            get_pak_guild_profile=lambda gid: PakGuildProfile(guild_id=gid) if gid in {873498658946027552, 1467409035824464038} else None,
            get_pak_clans=lambda: PRODUCTION_PAK_CLANS,
        )
        mgmt_gid = PRODUCTION_PAK_MANAGEMENT_GUILD_ID

        # Category inference
        res_pak = resolve_clan_target(fake_bot, mgmt_gid, channel=SimpleNamespace(category_id=873504563561394226))
        self.assertEqual((res_pak.clan_tag, res_pak.clan_name, res_pak.ambiguous), ("#9J2YLC98", "Pak", False))

        # Thread inherits parent category
        thread_ch = SimpleNamespace(category_id=None, parent=SimpleNamespace(category_id=1207650267697381427))
        res_thread = resolve_clan_target(fake_bot, mgmt_gid, channel=thread_ch)
        self.assertEqual((res_thread.clan_tag, res_thread.clan_name), ("#2LCUU9YYU", "The Originals"))

        # Explicit clan overrides category
        res_override = resolve_clan_target(
            fake_bot,
            mgmt_gid,
            channel=SimpleNamespace(category_id=873504563561394226),
            explicit_clan="#2QR0Q8QYL",
        )
        self.assertEqual((res_override.clan_tag, res_override.clan_name), ("#2QR0Q8QYL", "The Order"))

        # Unmapped category -> ambiguous
        res_amb = resolve_clan_target(fake_bot, mgmt_gid, channel=SimpleNamespace(category_id=111111))
        self.assertTrue(res_amb.allowed)
        self.assertTrue(res_amb.ambiguous)


class ThreeClanCommandAndSetupTests(unittest.IsolatedAsyncioTestCase):
    def _make_bot(self, store: _InMemoryThreeClanStore) -> SimpleNamespace:
        mgmt_gid = 873498658946027552
        other_gid = 1467409035824464038
        return SimpleNamespace(
            db=store,
            coc_service=SimpleNamespace(
                configured=True,
                fetch_clan_snapshot=AsyncMock(),
                fetch_player=AsyncMock(),
            ),
            fwastats=SimpleNamespace(
                fetch_clan_members=AsyncMock(return_value=[MemberWeight("#P1", "Alpha", 18, 160000, True, 1, "leader")]),
                fetch_war_members=AsyncMock(return_value=[]),
                fetch_all_clans=AsyncMock(
                    return_value=[ClanSummary("#2QR0Q8QYL", "The Order", 8000000, "2026-12-05T00:00:00Z", {"TH18": 50})]
                ),
            ),
            get_pak_guild_profile=lambda gid: PakGuildProfile(guild_id=gid) if gid in {mgmt_gid, other_gid} else None,
            get_pak_management_guild_id=lambda: mgmt_gid,
            get_pak_clans=lambda: PRODUCTION_PAK_CLANS,
        )

    async def test_cross_guild_reads_and_write_isolation(self) -> None:
        store = _InMemoryThreeClanStore()
        mgmt_gid = 873498658946027552
        other_gid = 1467409035824464038
        await store.upsert_watcher_config(
            mgmt_gid,
            clan_tag="#2QR0Q8QYL",
            clan_name="The Order",
            alert_channel_id=555,
            enabled=True,
            setup_completed=True,
        )
        await store.add_allowlist_player(mgmt_gid, "#2QR0Q8QYL", "#P1", "Alpha")

        bot = self._make_bot(store)
        bot.coc_service.fetch_clan_snapshot = AsyncMock(
            return_value=LiveClanSnapshot("#2QR0Q8QYL", "The Order", (LiveClanMember("#P1", "Alpha", 18),))
        )

        roster_cmd = build_roster_command()
        weights_cmd = build_weights_command()
        average_cmd = build_average_command()

        # Other PAK guild admin CANNOT run /roster settings:True or /roster add
        other_admin = _make_member_user(10, manage_guild=True, admin=True)
        deny_settings = _make_interaction(bot, guild_id=other_gid, user=other_admin)
        await roster_cmd.callback(deny_settings, settings=True)
        self.assertTrue(deny_settings.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("shared PAK", deny_settings.response.send_message.call_args.args[0])

        deny_add = _make_interaction(bot, guild_id=other_gid, user=other_admin)
        await roster_cmd.callback(deny_add, clan="#2QR0Q8QYL", add="#P2")
        self.assertTrue(deny_add.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("shared PAK", deny_add.response.send_message.call_args.args[0])

        # Other PAK guild member CAN read /roster, /weights, /average for The Order from authoritative roster
        other_member = _make_member_user(11)
        read_roster = _make_interaction(bot, guild_id=other_gid, user=other_member)
        await roster_cmd.callback(read_roster, clan="#2QR0Q8QYL")
        embed = read_roster.followup.send.call_args.kwargs["embed"]
        self.assertEqual(embed.title, "The Order (#2QR0Q8QYL) · Roster")

        read_weights = _make_interaction(bot, guild_id=other_gid, user=other_member)
        await weights_cmd.callback(read_weights, clan="#2QR0Q8QYL")
        self.assertEqual(read_weights.followup.send.call_args.kwargs["embed"].title, "The Order · War weights")

        read_avg = _make_interaction(bot, guild_id=other_gid, user=other_member)
        await average_cmd.callback(read_avg, clan="#2QR0Q8QYL")
        self.assertEqual(read_avg.followup.send.call_args.kwargs["embed"].title, "The Order vs FWA · 7 days")

        # Ambiguous /weights prompts simple ClanSelectView
        amb_weights = _make_interaction(bot, guild_id=other_gid, user=other_member)
        await weights_cmd.callback(amb_weights)
        self.assertIsInstance(amb_weights.response.send_message.call_args.kwargs["view"], ClanSelectView)

    async def test_first_setup_add_current_members_confirmation_and_shared_channel_alerts(self) -> None:
        store = _InMemoryThreeClanStore()
        mgmt_gid = 873498658946027552
        bot = self._make_bot(store)
        snap_pak = LiveClanSnapshot(
            "#9J2YLC98",
            "Pak",
            (LiveClanMember("#A1", "One", 18), LiveClanMember("#A2", "Two", 17)),
        )
        bot.coc_service.fetch_clan_snapshot = AsyncMock(return_value=snap_pak)

        officer = _make_member_user(1, manage_guild=True)
        roster_cmd = build_roster_command()

        # Open settings in ambiguous channel -> ClanSettingsSelect shown
        s_inter = _make_interaction(bot, guild_id=mgmt_gid, user=officer)
        await roster_cmd.callback(s_inter, settings=True)
        view: RosterSettingsView = s_inter.followup.send.call_args.kwargs["view"]
        clan_sel = next(c for c in view.children if isinstance(c, ClanSettingsSelect))
        clan_sel._values = ["#9J2YLC98"]
        await clan_sel.callback(_make_interaction(bot, guild_id=mgmt_gid, user=officer))

        ch_sel = next(c for c in view.children if isinstance(c, AlertChannelSelect))
        ch_sel._values = [SimpleNamespace(id=777)]
        await ch_sel.callback(_make_interaction(bot, guild_id=mgmt_gid, user=officer))

        # Click "Add current members" -> shows confirmation with exact count, NOT auto-approved yet
        await view._on_add_current_members(_make_interaction(bot, guild_id=mgmt_gid, user=officer))
        confirm_view: ConfirmAddCurrentMembersView = (
            view._on_add_current_members  # type: ignore[assignment]
        )
        # Inspect the view passed to edit_message
        last_edit_inter = _make_interaction(bot, guild_id=mgmt_gid, user=officer)
        await view._on_add_current_members(last_edit_inter)
        confirm_view = last_edit_inter.response.edit_message.call_args.kwargs["view"]
        self.assertIsInstance(confirm_view, ConfirmAddCurrentMembersView)
        self.assertEqual(await store.get_allowlist(mgmt_gid, "#9J2YLC98"), [])

        # Confirm -> adds 2 members, marks setup_completed=True, enables watcher
        confirm_inter = _make_interaction(bot, guild_id=mgmt_gid, user=officer)
        await confirm_view._on_confirm(confirm_inter)
        self.assertEqual(len(await store.get_allowlist(mgmt_gid, "#9J2YLC98")), 2)
        pak_cfg = await store.get_watcher_config(mgmt_gid, "#9J2YLC98")
        assert pak_cfg is not None
        self.assertTrue(pak_cfg.setup_completed)
        self.assertTrue(pak_cfg.enabled)

        # Re-opening settings after setup_completed=True has NO Add current members button
        s_inter2 = _make_interaction(bot, guild_id=mgmt_gid, user=officer)
        await roster_cmd.callback(s_inter2, clan="#9J2YLC98", settings=True)
        view2: RosterSettingsView = s_inter2.followup.send.call_args.kwargs["view"]
        self.assertEqual(
            [c.label for c in view2.children if isinstance(c, discord.ui.Button)],
            ["Turn alerts off"],
        )

        # Configure The Order on the SAME shared alert channel 777 and verify alerts label clan
        await store.upsert_watcher_config(
            mgmt_gid,
            clan_tag="#2QR0Q8QYL",
            clan_name="The Order",
            alert_channel_id=777,
            enabled=True,
            setup_completed=True,
        )
        await store.save_clan_roster_snapshot(mgmt_gid, "#2QR0Q8QYL", "The Order", [])
        alerts: list[tuple[int, str]] = []
        watcher = RosterWatcherService(
            store,
            SimpleNamespace(
                configured=True,
                fetch_clan_snapshot=AsyncMock(
                    return_value=LiveClanSnapshot("#2QR0Q8QYL", "The Order", (LiveClanMember("#X9", "Visitor", 16),))
                ),
            ),
            lambda cid, msg: _async_append(alerts, cid, msg),
        )
        order_cfg = await store.get_watcher_config(mgmt_gid, "#2QR0Q8QYL")
        assert order_cfg is not None
        self.assertEqual(await watcher.poll_guild_once(order_cfg), "alerted")
        self.assertEqual(alerts[0][0], 777)
        self.assertIn("**The Order** (`#2QR0Q8QYL`)", alerts[0][1])

    async def test_autocomplete_scoped_to_clan_and_ambiguous_prompts(self) -> None:
        store = _InMemoryThreeClanStore()
        mgmt_gid = 873498658946027552
        await store.upsert_watcher_config(mgmt_gid, clan_tag="#9J2YLC98", clan_name="Pak", alert_channel_id=777, enabled=True)
        await store.upsert_watcher_config(mgmt_gid, clan_tag="#2QR0Q8QYL", clan_name="The Order", alert_channel_id=777, enabled=True)
        await store.save_clan_roster_snapshot(mgmt_gid, "#9J2YLC98", "Pak", [LiveClanMember("#P1", "PakPlayer", 18)])
        await store.save_clan_roster_snapshot(mgmt_gid, "#2QR0Q8QYL", "The Order", [LiveClanMember("#O1", "OrderPlayer", 18)])
        await store.add_allowlist_player(mgmt_gid, "#9J2YLC98", "#PA1", "PakApproved")

        bot = self._make_bot(store)
        officer = _make_member_user(1, manage_guild=True)

        # Ambiguous channel without clan -> autocomplete returns []
        amb_inter = _make_interaction(bot, guild_id=mgmt_gid, user=officer, channel=SimpleNamespace(category_id=999))
        self.assertEqual(await autocomplete_add_player(amb_inter, ""), [])

        # Explicit clan in namespace -> scoped to Pak only
        pak_inter = _make_interaction(
            bot,
            guild_id=mgmt_gid,
            user=officer,
            namespace=SimpleNamespace(clan="#9J2YLC98"),
        )
        add_choices = await autocomplete_add_player(pak_inter, "")
        self.assertEqual([c.value for c in add_choices], ["#P1"])
        rem_choices = await autocomplete_remove_player(pak_inter, "")
        self.assertEqual([c.value for c in rem_choices], ["#PA1"])

    async def test_stale_count_and_skipped_import_guards(self) -> None:
        from pi.pak.commands.roster import RosterManageView, apply_add_current_members

        store = _InMemoryThreeClanStore()
        mgmt_gid = 873498658946027552
        bot = self._make_bot(store)
        officer = _make_member_user(1, manage_guild=True)
        roster_cmd = build_roster_command()

        # 1. Alert channel selection does not foreclose Add current members
        s_inter = _make_interaction(bot, guild_id=mgmt_gid, user=officer)
        await roster_cmd.callback(s_inter, clan="#9J2YLC98", settings=True)
        view: RosterSettingsView = s_inter.followup.send.call_args.kwargs["view"]
        ch_sel = next(c for c in view.children if isinstance(c, AlertChannelSelect))
        ch_sel._values = [SimpleNamespace(id=777)]
        await ch_sel.callback(_make_interaction(bot, guild_id=mgmt_gid, user=officer))
        self.assertIn(
            "Add current members",
            [c.label for c in view.children if isinstance(c, discord.ui.Button)],
        )

        # 2. Stale count: snapshot has 1 member (#A1) when clicked; even if CoC now has #SURPRISE,
        # confirming only approves #A1, and if allowlist changed concurrently it refuses!
        snap1 = LiveClanSnapshot("#9J2YLC98", "Pak", (LiveClanMember("#A1", "One", 18),))
        snap_later = LiveClanSnapshot(
            "#9J2YLC98",
            "Pak",
            (LiveClanMember("#A1", "One", 18), LiveClanMember("#SURPRISE", "Surprise", 18)),
        )
        bot.coc_service.fetch_clan_snapshot = AsyncMock(side_effect=[snap1, snap_later])
        open_confirm_inter = _make_interaction(bot, guild_id=mgmt_gid, user=officer)
        await view._on_add_current_members(open_confirm_inter)
        confirm_view: ConfirmAddCurrentMembersView = open_confirm_inter.response.edit_message.call_args.kwargs["view"]
        # Concurrent allowlist edit makes stale confirm fail safely
        await store.add_allowlist_player(mgmt_gid, "#9J2YLC98", "#CONCURRENT", "Concurrent")
        stale_inter = _make_interaction(bot, guild_id=mgmt_gid, user=officer)
        await confirm_view._on_confirm(stale_inter)
        self.assertIn("changed", stale_inter.response.edit_message.call_args.kwargs["content"].lower())
        allow_tags = {e.player_tag for e in await store.get_allowlist(mgmt_gid, "#9J2YLC98")}
        self.assertNotIn("#SURPRISE", allow_tags)
        self.assertNotIn("#A1", allow_tags)

        # 3. Skipping Add current members via Choose players -> Save marks setup_completed=True
        # and prevents any repeat bulk add
        bot.coc_service.fetch_clan_snapshot = AsyncMock(return_value=snap1)
        choose_inter = _make_interaction(bot, guild_id=mgmt_gid, user=officer)
        await view._on_choose_players(choose_inter)
        picker: RosterManageView = choose_inter.response.edit_message.call_args.kwargs["view"]
        picker.selected_tags.add("#A1")
        await picker._on_save(_make_interaction(bot, guild_id=mgmt_gid, user=officer))

        ok, _cfg, msg = await apply_add_current_members(
            store,  # type: ignore[arg-type]
            guild_id=mgmt_gid,
            clan_tag="#9J2YLC98",
            clan_name="Pak",
            live_members=[LiveClanMember("#SURPRISE", "Surprise", 18)],
            actor_id=1,
        )
        self.assertFalse(ok)
        self.assertIn("already completed", msg.lower())


async def _async_append(target: list[tuple[int, str]], cid: int, msg: str) -> None:
    target.append((cid, msg))


class FakeMigrationConnection:
    """In-memory relational double for testing Database.migrate_legacy_roster_data."""

    def __init__(self) -> None:
        self.config_rows: list[dict[str, object]] = []
        self.member_rows: list[dict[str, object]] = []
        self.allowlist_rows: list[dict[str, object]] = []

    def _rows_for(self, table: str) -> list[dict[str, object]]:
        if table == "roster_watcher_config":
            return self.config_rows
        if table == "roster_watcher_members":
            return self.member_rows
        if table == "roster_watcher_allowlist":
            return self.allowlist_rows
        raise AssertionError(table)

    def transaction(self) -> "_FakeTx":
        return _FakeTx()

    async def fetch(self, sql: str, *args: object) -> list[dict[str, object]]:
        for tbl in ("roster_watcher_config", "roster_watcher_members", "roster_watcher_allowlist"):
            if tbl in sql:
                rows = self._rows_for(tbl)
                if "DISTINCT clan_tag" in sql:
                    tags = sorted({r["clan_tag"] for r in rows if r.get("clan_tag")})
                    return [{"clan_tag": t} for t in tags]
                if "DISTINCT guild_id" in sql:
                    clan_tag = args[0]
                    gids = sorted({r["guild_id"] for r in rows if r.get("clan_tag") == clan_tag})
                    return [{"guild_id": g} for g in gids]
        return []

    async def execute(self, sql: str, *args: object) -> str:
        new_gid, old_gid, clan_tag = args
        for tbl in ("roster_watcher_config", "roster_watcher_members", "roster_watcher_allowlist"):
            if tbl in sql:
                for row in self._rows_for(tbl):
                    if row.get("guild_id") == old_gid and row.get("clan_tag") == clan_tag:
                        row["guild_id"] = new_gid
                break
        return "UPDATE 1"


class _FakeTx:
    async def __aenter__(self) -> "_FakeTx":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _FakeAcquire:
    def __init__(self, conn: FakeMigrationConnection) -> None:
        self._conn = conn

    async def __aenter__(self) -> FakeMigrationConnection:
        return self._conn

    async def __aexit__(self, *_args: object) -> None:
        return None


class _FakePool:
    def __init__(self, conn: FakeMigrationConnection) -> None:
        self._conn = conn

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self._conn)


class ThreeClanMigrationTests(unittest.IsolatedAsyncioTestCase):
    def test_migration_sql_is_idempotent(self) -> None:
        sql = Path("pi/pak/migrations/002_three_clan_management.sql").read_text(encoding="utf-8")
        self.assertIn("IF pk_cols = 1 THEN", sql)
        self.assertIn("ADD PRIMARY KEY (guild_id, clan_tag)", sql)

    async def test_unambiguous_legacy_originals_migration_is_idempotent_and_preserves_routing(self) -> None:
        conn = FakeMigrationConnection()
        legacy_gid = 1467409035824464038
        mgmt_gid = 873498658946027552
        conn.config_rows.append(
            {
                "guild_id": legacy_gid,
                "clan_tag": "#2LCUU9YYU",
                "clan_name": "The Originals",
                "alert_channel_id": 1578976060736016404,
                "enabled": True,
                "setup_completed": True,
            }
        )
        conn.member_rows.append({"guild_id": legacy_gid, "clan_tag": "#2LCUU9YYU", "player_tag": "#M1"})
        conn.allowlist_rows.append({"guild_id": legacy_gid, "clan_tag": "#2LCUU9YYU", "player_tag": "#A1"})

        db = Database("postgresql://unused")
        db._pool = _FakePool(conn)  # type: ignore[assignment]

        report1 = await db.migrate_legacy_roster_data(mgmt_gid, ["#9J2YLC98", "#2LCUU9YYU", "#2QR0Q8QYL"])
        self.assertFalse(report1.has_conflicts)
        self.assertEqual(report1.migrated_clans, ("#2LCUU9YYU",))
        self.assertEqual(conn.config_rows[0]["guild_id"], mgmt_gid)
        self.assertEqual(conn.config_rows[0]["alert_channel_id"], 1578976060736016404)
        self.assertEqual(conn.member_rows[0]["guild_id"], mgmt_gid)
        self.assertEqual(conn.allowlist_rows[0]["guild_id"], mgmt_gid)

        # Second run is idempotent no-op
        report2 = await db.migrate_legacy_roster_data(mgmt_gid, ["#9J2YLC98", "#2LCUU9YYU", "#2QR0Q8QYL"])
        self.assertFalse(report2.has_conflicts)
        self.assertEqual(report2.migrated_clans, ())
        self.assertEqual(report2.already_authoritative, ("#2LCUU9YYU",))

    async def test_competing_data_reports_conflict_without_union_or_discard(self) -> None:
        conn = FakeMigrationConnection()
        legacy_gid = 1467409035824464038
        mgmt_gid = 873498658946027552
        conn.allowlist_rows.append({"guild_id": legacy_gid, "clan_tag": "#2LCUU9YYU", "player_tag": "#A1"})
        conn.allowlist_rows.append({"guild_id": mgmt_gid, "clan_tag": "#2LCUU9YYU", "player_tag": "#A2"})

        db = Database("postgresql://unused")
        db._pool = _FakePool(conn)  # type: ignore[assignment]

        with self.assertLogs("pi.pak.database", level="ERROR"):
            report = await db.migrate_legacy_roster_data(mgmt_gid, ["#2LCUU9YYU"])
        self.assertTrue(report.has_conflicts)
        self.assertEqual(report.conflicts[0].clan_tag, "#2LCUU9YYU")
        self.assertEqual(report.conflicts[0].guild_ids, (mgmt_gid, legacy_gid))
        # Neither row was unioned or discarded
        self.assertEqual(
            [(r["guild_id"], r["player_tag"]) for r in conn.allowlist_rows],
            [(legacy_gid, "#A1"), (mgmt_gid, "#A2")],
        )

    async def test_scoped_roster_store_only_polls_management_guild(self) -> None:
        mgmt_gid = 873498658946027552
        other_gid = 1467409035824464038
        fake_db = SimpleNamespace(
            list_enabled_configs=AsyncMock(
                return_value=[
                    RosterWatcherConfig(mgmt_gid, "#2LCUU9YYU", "The Originals", 111, True, None, None),
                    RosterWatcherConfig(other_gid, "#2LCUU9YYU", "The Originals", 111, True, None, None),
                ]
            )
        )
        scoped = _ScopedRosterStore(fake_db, frozenset({mgmt_gid, other_gid}), management_guild_id=mgmt_gid)  # type: ignore[arg-type]
        polled = await scoped.list_enabled_configs()
        self.assertEqual([c.guild_id for c in polled], [mgmt_gid])
