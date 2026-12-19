from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import random
import re
from types import SimpleNamespace
from typing import Sequence
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from pi.pak.commands.giveaway import (
    RedrawWinnerSelect,
    RedrawWinnerSelectView,
    autocomplete_redraw_giveaway,
    autocomplete_redraw_winner,
    build_giveaway_command,
    can_redraw_giveaway,
    is_giveaway_organizer,
)
from pi.pak.giveaway_service import (
    GiveawayJoinButton,
    GiveawayJoinView,
    GiveawayLeaveButton,
    GiveawayLeaveView,
    GiveawayService,
    build_active_giveaway_embed,
    build_closed_giveaway_embed,
    format_required_roles,
    parse_duration,
)
from pi.pak.giveaway_store import (
    DrawResult,
    GiveawayRecord,
    GiveawaySummary,
    GiveawayWinner,
    JoinAttemptResult,
    LeaveAttemptResult,
    RedrawResult,
    normalize_required_role_ids,
)
from pi.profiles import (
    PRODUCTION_PAK_MANAGEMENT_GUILD_ID,
    PRODUCTION_PROFILE,
    PakGuildProfile,
)
from pi.unified_bot import UnifiedConfig, UnifiedDiscordBot


class _InMemoryGiveawayStore:
    """In-memory double enforcing the same invariants as pak_giveaway Postgres SQL."""

    connected = True

    def __init__(self) -> None:
        self._next_gid = 1
        self._next_wid = 1
        self.giveaways: dict[int, GiveawayRecord] = {}
        self.entries: dict[int, set[int]] = {}
        self.winners: dict[int, list[GiveawayWinner]] = {}
        self.now_fn = lambda: datetime.now(timezone.utc)

    async def create_giveaway(
        self,
        *,
        guild_id: int,
        channel_id: int,
        host_user_id: int,
        prize: str,
        duration_seconds: float,
        winner_count: int = 1,
        donor_user_id: int | None = None,
        required_role_id: int | None = None,
        required_role_ids: Sequence[int] | None = None,
        ends_at: datetime | None = None,
    ) -> GiveawayRecord:
        gid = self._next_gid
        self._next_gid += 1
        now = self.now_fn()
        role_ids = normalize_required_role_ids(
            required_role_ids,
            required_role_id=required_role_id,
        )
        rec = GiveawayRecord(
            id=gid,
            guild_id=guild_id,
            channel_id=channel_id,
            message_id=None,
            host_user_id=host_user_id,
            donor_user_id=donor_user_id,
            required_role_id=role_ids[0] if role_ids else None,
            required_role_ids=role_ids,
            prize=prize,
            winner_count=winner_count,
            ends_at=ends_at if ends_at is not None else now + timedelta(seconds=duration_seconds),
            status="active",
            closed_at=None,
            announced=False,
            created_at=now,
        )
        self.giveaways[gid] = rec
        self.entries[gid] = set()
        self.winners[gid] = []
        return rec

    async def set_giveaway_message_id(self, giveaway_id: int, message_id: int) -> None:
        g = self.giveaways[giveaway_id]
        self.giveaways[giveaway_id] = replace(g, message_id=message_id)

    async def delete_unposted_giveaway(self, giveaway_id: int) -> None:
        g = self.giveaways.get(giveaway_id)
        if g is not None and g.message_id is None:
            del self.giveaways[giveaway_id]

    async def get_giveaway(self, giveaway_id: int, *, guild_id: int | None = None) -> GiveawayRecord | None:
        g = self.giveaways.get(giveaway_id)
        if g is None:
            return None
        if guild_id is not None and g.guild_id != guild_id:
            return None
        return g

    async def get_giveaway_by_message(self, message_id: int, *, guild_id: int) -> GiveawayRecord | None:
        for g in self.giveaways.values():
            if g.guild_id == guild_id and g.message_id == message_id:
                return g
        return None

    async def join_giveaway(self, giveaway_id: int, guild_id: int, user_id: int) -> JoinAttemptResult:
        g = await self.get_giveaway(giveaway_id, guild_id=guild_id)
        if g is None:
            return JoinAttemptResult(outcome="not_found")
        if g.status != "active" or g.ends_at <= self.now_fn():
            return JoinAttemptResult(outcome="ended")
        bucket = self.entries[giveaway_id]
        if user_id in bucket:
            return JoinAttemptResult(outcome="already_entered", entry_count=len(bucket))
        bucket.add(user_id)
        return JoinAttemptResult(outcome="joined", entry_count=len(bucket))

    async def leave_giveaway(self, giveaway_id: int, guild_id: int, user_id: int) -> LeaveAttemptResult:
        g = await self.get_giveaway(giveaway_id, guild_id=guild_id)
        if g is None:
            return LeaveAttemptResult(outcome="not_found")
        if g.status != "active" or g.ends_at <= self.now_fn():
            return LeaveAttemptResult(outcome="ended")
        bucket = self.entries[giveaway_id]
        if user_id not in bucket:
            return LeaveAttemptResult(outcome="not_entered", entry_count=len(bucket))
        bucket.remove(user_id)
        return LeaveAttemptResult(outcome="left", entry_count=len(bucket))

    async def list_due_giveaways(self, *, guild_id: int | None = None) -> list[GiveawayRecord]:
        now = self.now_fn()
        return [
            g
            for g in sorted(self.giveaways.values(), key=lambda r: (r.ends_at, r.id))
            if (guild_id is None or g.guild_id == guild_id) and g.status == "active" and g.ends_at <= now
        ]

    async def list_unannounced_giveaways(self, *, guild_id: int | None = None) -> list[GiveawayRecord]:
        return [
            g
            for g in sorted(self.giveaways.values(), key=lambda r: r.id)
            if (guild_id is None or g.guild_id == guild_id) and g.status == "drawn" and not g.announced
        ]

    async def get_next_active_deadline(self, *, guild_id: int | None = None) -> tuple[datetime, float] | None:
        now = self.now_fn()
        active = [
            g
            for g in self.giveaways.values()
            if (guild_id is None or g.guild_id == guild_id) and g.status == "active"
        ]
        if not active:
            return None
        earliest = min(active, key=lambda g: (g.ends_at, g.id))
        return earliest.ends_at, (earliest.ends_at - now).total_seconds()

    async def close_and_draw_giveaway(
        self,
        giveaway_id: int,
        *,
        rng: random.Random | None = None,
    ) -> DrawResult | None:
        g = self.giveaways.get(giveaway_id)
        now = self.now_fn()
        if g is None or g.status != "active" or g.ends_at > now:
            return None

        updated = replace(g, status="drawn", closed_at=now)
        self.giveaways[giveaway_id] = updated

        entrants = sorted(self.entries[giveaway_id])
        chooser = rng or random.Random(42)
        chosen = chooser.sample(entrants, min(updated.winner_count, len(entrants))) if entrants else []
        for slot_idx, uid in enumerate(chosen, start=1):
            wid = self._next_wid
            self._next_wid += 1
            self.winners[giveaway_id].append(
                GiveawayWinner(
                    id=wid,
                    giveaway_id=giveaway_id,
                    slot=slot_idx,
                    user_id=uid,
                    is_active=True,
                    replaced_by_user_id=None,
                    selected_at=now,
                )
            )
        return DrawResult(
            giveaway=updated,
            active_winners=tuple(w for w in self.winners[giveaway_id] if w.is_active),
            entrant_count=len(entrants),
        )

    async def get_draw_result(self, giveaway_id: int, *, guild_id: int | None = None) -> DrawResult | None:
        g = await self.get_giveaway(giveaway_id, guild_id=guild_id)
        if g is None:
            return None
        active = tuple(sorted((w for w in self.winners[giveaway_id] if w.is_active), key=lambda w: w.slot))
        return DrawResult(giveaway=g, active_winners=active, entrant_count=len(self.entries[giveaway_id]))

    async def mark_giveaway_announced(self, giveaway_id: int) -> None:
        g = self.giveaways[giveaway_id]
        self.giveaways[giveaway_id] = replace(g, announced=True)

    async def list_redrawable_giveaways(
        self,
        guild_id: int,
        *,
        host_user_id: int | None = None,
        limit: int = 25,
    ) -> list[GiveawaySummary]:
        items: list[GiveawaySummary] = []
        for g in sorted(self.giveaways.values(), key=lambda r: r.id, reverse=True):
            if g.guild_id != guild_id or g.status != "drawn":
                continue
            if host_user_id is not None and g.host_user_id != host_user_id:
                continue
            active_count = sum(1 for w in self.winners[g.id] if w.is_active)
            if active_count == 0:
                continue
            items.append(
                GiveawaySummary(
                    id=g.id,
                    prize=g.prize,
                    host_user_id=g.host_user_id,
                    active_winner_count=active_count,
                    closed_at=g.closed_at,
                )
            )
        return items[:limit]

    async def redraw_giveaway_winner(
        self,
        giveaway_id: int,
        *,
        guild_id: int,
        replaced_user_id: int,
        rng: random.Random | None = None,
    ) -> RedrawResult:
        g = await self.get_giveaway(giveaway_id, guild_id=guild_id)
        if g is None:
            return RedrawResult(outcome="not_found")
        if g.status != "drawn":
            return RedrawResult(outcome="not_drawn", giveaway=g)

        entrants = sorted(self.entries[giveaway_id])
        all_winners = self.winners[giveaway_id]
        target_idx = next(
            (i for i, w in enumerate(all_winners) if w.user_id == replaced_user_id and w.is_active),
            None,
        )
        if target_idx is None:
            return RedrawResult(
                outcome="winner_not_active",
                giveaway=g,
                active_winners=tuple(sorted((w for w in all_winners if w.is_active), key=lambda w: w.slot)),
                entrant_count=len(entrants),
            )

        already_selected = {w.user_id for w in all_winners}
        eligible = [uid for uid in entrants if uid not in already_selected]
        if not eligible:
            return RedrawResult(
                outcome="no_eligible_entrants",
                giveaway=g,
                replaced_user_id=replaced_user_id,
                active_winners=tuple(sorted((w for w in all_winners if w.is_active), key=lambda w: w.slot)),
                entrant_count=len(entrants),
            )

        chooser = rng or random.Random(99)
        replacement_uid = chooser.choice(eligible)
        old = all_winners[target_idx]
        all_winners[target_idx] = GiveawayWinner(
            id=old.id,
            giveaway_id=old.giveaway_id,
            slot=old.slot,
            user_id=old.user_id,
            is_active=False,
            replaced_by_user_id=replacement_uid,
            selected_at=old.selected_at,
        )
        wid = self._next_wid
        self._next_wid += 1
        all_winners.append(
            GiveawayWinner(
                id=wid,
                giveaway_id=giveaway_id,
                slot=old.slot,
                user_id=replacement_uid,
                is_active=True,
                replaced_by_user_id=None,
                selected_at=self.now_fn(),
            )
        )
        active = tuple(sorted((w for w in all_winners if w.is_active), key=lambda w: w.slot))
        return RedrawResult(
            outcome="redrawn",
            giveaway=g,
            replaced_user_id=replaced_user_id,
            replacement_user_id=replacement_uid,
            active_winners=active,
            entrant_count=len(entrants),
        )


def _make_user(
    user_id: int,
    *,
    admin: bool = False,
    manage_guild: bool = False,
    manage_events: bool = False,
    role_ids: tuple[int, ...] = (),
    name: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        name=name or f"user{user_id}",
        display_name=name or f"User {user_id}",
        bot=False,
        roles=[SimpleNamespace(id=rid) for rid in role_ids],
        guild_permissions=SimpleNamespace(
            administrator=admin,
            manage_guild=manage_guild,
            manage_events=manage_events,
        ),
    )


def _make_fake_channel(channel_id: int = 555000) -> SimpleNamespace:
    sent_messages: list[dict[str, object]] = []
    edited_messages: list[tuple[int, dict[str, object]]] = []
    next_mid = 9000

    async def _send(**kwargs: object) -> SimpleNamespace:
        nonlocal next_mid
        next_mid += 1
        mid = next_mid
        sent_messages.append({"id": mid, **kwargs})
        return SimpleNamespace(id=mid)

    def _get_partial(message_id: int) -> SimpleNamespace:
        async def _edit(**kwargs: object) -> None:
            edited_messages.append((message_id, kwargs))

        return SimpleNamespace(edit=_edit)

    return SimpleNamespace(
        id=channel_id,
        send=AsyncMock(side_effect=_send),
        get_partial_message=_get_partial,
        sent_messages=sent_messages,
        edited_messages=edited_messages,
    )


def _make_interaction(
    bot: object,
    *,
    guild_id: int,
    user: object,
    channel: object = None,
    guild_owner_id: int | None = None,
    members: dict[int, object] | None = None,
    namespace: object = None,
) -> SimpleNamespace:
    member_map = members or {}
    guild = SimpleNamespace(
        id=guild_id,
        owner_id=guild_owner_id,
        get_member=lambda uid: member_map.get(uid),
    )
    return SimpleNamespace(
        client=bot,
        guild_id=guild_id,
        guild=guild,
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


def _make_bot(
    store: _InMemoryGiveawayStore,
    *,
    mgmt_gid: int = PRODUCTION_PAK_MANAGEMENT_GUILD_ID,
    channel: object | None = None,
    owner_ids: frozenset[int] = frozenset({1230848174218940416}),
) -> SimpleNamespace:
    channels = {channel.id: channel} if channel is not None else {}

    def _get_channel(cid: int) -> object | None:
        return channels.get(cid)

    bot = SimpleNamespace(
        giveaway_store=store,
        get_pak_management_guild_id=lambda: mgmt_gid,
        get_pak_guild_profile=lambda gid: PakGuildProfile(guild_id=gid) if gid == mgmt_gid else None,
        get_owner_user_ids=lambda: owner_ids,
        get_channel=_get_channel,
        fetch_channel=AsyncMock(side_effect=lambda cid: channels[cid]),
    )
    bot.giveaway_service = GiveawayService(bot, store)  # type: ignore[arg-type]
    return bot


class GiveawayParsingAndMigrationTests(unittest.TestCase):
    def test_duration_parser(self) -> None:
        self.assertEqual(parse_duration("3d"), timedelta(days=3))
        self.assertEqual(parse_duration("12h"), timedelta(hours=12))
        self.assertEqual(parse_duration("1d 12h 30m"), timedelta(days=1, hours=12, minutes=30))
        self.assertEqual(parse_duration("1w"), timedelta(weeks=1))
        self.assertEqual(parse_duration("10s"), timedelta(seconds=10))

        for bad in ("", "   ", "0s", "4s", "91d", "abc", "-5h", "3x"):
            with self.assertRaises(ValueError):
                parse_duration(bad)

    def test_migration_sql_is_additive_idempotent_and_private(self) -> None:
        sql = Path("pi/pak/migrations/003_giveaways.sql").read_text(encoding="utf-8")
        self.assertIn("CREATE SCHEMA IF NOT EXISTS pak_giveaway;", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS pak_giveaway.giveaways", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS pak_giveaway.entries", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS pak_giveaway.winners", sql)
        self.assertIn("PRIMARY KEY (giveaway_id, user_id)", sql)
        self.assertIn("UNIQUE (giveaway_id, user_id)", sql)
        self.assertIn("uq_pak_giveaway_active_slot", sql)

        sql_004 = Path("pi/pak/migrations/004_giveaway_multiple_roles.sql").read_text(encoding="utf-8")
        self.assertIn("ADD COLUMN IF NOT EXISTS required_role_ids BIGINT[]", sql_004)
        self.assertIn("ARRAY[required_role_id]", sql_004)
        self.assertIn("chk_pak_giveaway_required_role_ids_len", sql_004)
        self.assertIn("cardinality(required_role_ids) <= 3", sql_004)

    def test_format_and_normalize_required_roles(self) -> None:
        self.assertEqual(format_required_roles(()), "")
        self.assertEqual(format_required_roles((1,)), "<@&1>")
        self.assertEqual(format_required_roles((1, 2)), "<@&1> or <@&2>")
        self.assertEqual(format_required_roles((1, 2, 3)), "<@&1>, <@&2>, or <@&3>")
        self.assertEqual(normalize_required_role_ids([1, 2, 1, 3]), (1, 2, 3))
        self.assertEqual(normalize_required_role_ids(None, required_role_id=9), (9,))
        with self.assertRaises(ValueError):
            normalize_required_role_ids([1, 2, 3, 4])


class GiveawayScopingAndAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_slash_command_scoped_to_primary_pak_in_prod_and_test_guild_in_test_mode(self) -> None:
        # Production: synced ONLY to primary PAK (873498658946027552), NOT secondary PAK guilds
        prod_cfg = UnifiedConfig.from_env(
            {
                "DISCORD_TOKEN": "prod-tok",
                "DATABASE_URL": "postgresql://localhost:5432/prod_mock",
            }
        )
        prod_bot = UnifiedDiscordBot(prod_cfg)
        assert prod_bot.db is not None
        prod_bot.db.connect = AsyncMock()  # type: ignore[method-assign]
        prod_bot.db.close = AsyncMock()  # type: ignore[method-assign]
        prod_bot.tree.sync = AsyncMock(return_value=[])  # type: ignore[method-assign]
        prod_bot.tree.fetch_commands = AsyncMock(return_value=[])  # type: ignore[method-assign]
        await prod_bot.setup_hook()

        # Global commands remain 3 (weights, average, roster)
        self.assertEqual(len(prod_bot.tree.get_commands()), 3)
        primary_cmds = {
            c.name for c in prod_bot.tree.get_commands(guild=discord.Object(id=PRODUCTION_PAK_MANAGEMENT_GUILD_ID))
        }
        self.assertEqual(primary_cmds, {"weights", "average", "roster", "giveaway"})
        for g in PRODUCTION_PROFILE.pak_guilds:
            if g.guild_id != PRODUCTION_PAK_MANAGEMENT_GUILD_ID:
                other_cmds = {c.name for c in prod_bot.tree.get_commands(guild=discord.Object(id=g.guild_id))}
                self.assertEqual(other_cmds, {"weights", "average", "roster"})
        await prod_bot.close()

        # Local Pi Test: synced ONLY to its configured test guild
        test_cfg = UnifiedConfig.from_env(
            {
                "PI_TEST_MODE": "true",
                "PAK_TEST_GUILD_ID": "1509083380506165391",
                "DATABASE_URL": "postgresql://localhost:5432/testdb",
                "PI_DISCORD_TOKEN": "test-tok",
            }
        )
        test_bot = UnifiedDiscordBot(test_cfg)
        assert test_bot.db is not None
        test_bot.db.connect = AsyncMock()  # type: ignore[method-assign]
        test_bot.db.close = AsyncMock()  # type: ignore[method-assign]
        test_bot.tree.sync = AsyncMock(return_value=[])  # type: ignore[method-assign]
        await test_bot.setup_hook()

        test_cmds = {c.name for c in test_bot.tree.get_commands(guild=discord.Object(id=1509083380506165391))}
        self.assertEqual(test_cmds, {"weights", "average", "roster", "giveaway"})
        prod_on_test = test_bot.tree.get_commands(guild=discord.Object(id=PRODUCTION_PAK_MANAGEMENT_GUILD_ID))
        self.assertEqual(prod_on_test, [])
        await test_bot.close()

    def test_owner_and_trusted_organizer_permissions(self) -> None:
        store = _InMemoryGiveawayStore()
        bot = _make_bot(store)
        guild = SimpleNamespace(id=PRODUCTION_PAK_MANAGEMENT_GUILD_ID, owner_id=999)

        # Configured owner (Vibhor) allowed WITHOUT Manage Server or Admin
        vibhor = _make_user(1230848174218940416, admin=False, manage_guild=False, manage_events=False)
        self.assertTrue(is_giveaway_organizer(bot, vibhor, guild))

        # Trusted organizer permissions
        self.assertTrue(is_giveaway_organizer(bot, _make_user(10, manage_guild=True), guild))
        self.assertTrue(is_giveaway_organizer(bot, _make_user(11, admin=True), guild))
        self.assertTrue(is_giveaway_organizer(bot, _make_user(12, manage_events=True), guild))
        self.assertTrue(is_giveaway_organizer(bot, _make_user(999), guild))  # guild owner

        # Regular member denied organizer rights
        plain = _make_user(55)
        self.assertFalse(is_giveaway_organizer(bot, plain, guild))

        # Host of giveaway can redraw even without organizer perms
        rec = GiveawayRecord(
            id=1,
            guild_id=PRODUCTION_PAK_MANAGEMENT_GUILD_ID,
            channel_id=100,
            message_id=200,
            host_user_id=55,
            donor_user_id=None,
            required_role_id=None,
            prize="Gold Pass",
            winner_count=1,
            ends_at=datetime.now(timezone.utc),
            status="drawn",
            closed_at=datetime.now(timezone.utc),
            announced=True,
            created_at=datetime.now(timezone.utc),
        )
        self.assertTrue(can_redraw_giveaway(bot, plain, guild, rec))
        self.assertFalse(can_redraw_giveaway(bot, _make_user(56), guild, rec))


class GiveawayCoreBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_duplicate_join_role_check_cutoff_and_draw(self) -> None:
        store = _InMemoryGiveawayStore()
        channel = _make_fake_channel(555000)
        mgmt_gid = PRODUCTION_PAK_MANAGEMENT_GUILD_ID
        bot = _make_bot(store, mgmt_gid=mgmt_gid, channel=channel)

        group = build_giveaway_command()
        start_cmd = group.get_command("start")
        assert start_cmd is not None

        # Non-primary PAK guild fails closed
        wrong_guild_inter = _make_interaction(
            bot,
            guild_id=1467409035824464038,
            user=_make_user(1230848174218940416),
            channel=channel,
        )
        await start_cmd.callback(wrong_guild_inter, prize="Pass", duration="1h")  # type: ignore[arg-type]
        self.assertTrue(wrong_guild_inter.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("primary PAK", wrong_guild_inter.response.send_message.call_args.args[0])

        # Vibhor starts giveaway with required role and donor (no Manage Server needed)
        vibhor = _make_user(1230848174218940416)
        donor = _make_user(777, name="Donor")
        req_role = SimpleNamespace(id=8888, guild=SimpleNamespace(id=mgmt_gid), is_default=lambda: False)
        start_inter = _make_interaction(bot, guild_id=mgmt_gid, user=vibhor, channel=channel)
        await start_cmd.callback(  # type: ignore[arg-type]
            start_inter,
            prize="Gold Pass",
            duration="12h",
            winners=1,
            donor=donor,
            required_role=req_role,
        )
        self.assertEqual(len(channel.sent_messages), 1)
        posted = channel.sent_messages[0]
        view: GiveawayJoinView = posted["view"]  # type: ignore[assignment]
        btn = next(iter(view.children))
        self.assertIsInstance(btn, GiveawayJoinButton)
        assert isinstance(btn, GiveawayJoinButton)
        self.assertEqual(btn.custom_id, "pak_giveaway:join:1")

        # Simulated restart: DynamicItem parses custom_id cleanly
        match = re.match(r"pak_giveaway:join:(?P<id>\d+)", btn.custom_id)
        assert match is not None
        restored_btn = await GiveawayJoinButton.from_custom_id(
            SimpleNamespace(),  # type: ignore[arg-type]
            btn.item,
            match,
        )
        self.assertEqual(restored_btn.giveaway_id, 1)

        # Missing required role -> rejected privately, not entered
        no_role_user = _make_user(201, role_ids=(9999,))
        join_no_role = _make_interaction(bot, guild_id=mgmt_gid, user=no_role_user, channel=channel)
        await restored_btn.callback(join_no_role)
        self.assertTrue(join_no_role.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("<@&8888>", join_no_role.response.send_message.call_args.args[0])
        self.assertEqual(store.entries[1], set())

        owner_join = _make_interaction(bot, guild_id=mgmt_gid, user=vibhor, channel=channel)
        await restored_btn.callback(owner_join)
        self.assertEqual(store.entries[1], {vibhor.id})
        await store.leave_giveaway(1, mgmt_gid, vibhor.id)

        # Has required role -> joined with private confirmation
        eligible_1 = _make_user(202, role_ids=(8888,))
        join_ok = _make_interaction(bot, guild_id=mgmt_gid, user=eligible_1, channel=channel)
        await restored_btn.callback(join_ok)
        self.assertTrue(join_ok.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("entered", join_ok.response.send_message.call_args.args[0].lower())
        self.assertEqual(store.entries[1], {202})

        # Duplicate join -> rejected privately, count stays 1
        join_dup = _make_interaction(bot, guild_id=mgmt_gid, user=eligible_1, channel=channel)
        await restored_btn.callback(join_dup)
        self.assertTrue(join_dup.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("already entered", join_dup.response.send_message.call_args.args[0].lower())
        self.assertEqual(store.entries[1], {202})

        # Never draws before closing
        self.assertIsNone(await store.close_and_draw_giveaway(1))
        self.assertEqual(await bot.giveaway_service.process_pending_once(), 0)

        # Advance past deadline: new join blocked by cutoff even before close runs!
        g = store.giveaways[1]
        store.giveaways[1] = replace(g, ends_at=datetime.now(timezone.utc) - timedelta(seconds=2))
        late_user = _make_user(203, role_ids=(8888,))
        join_late = _make_interaction(bot, guild_id=mgmt_gid, user=late_user, channel=channel)
        await restored_btn.callback(join_late)
        self.assertIn("already ended", join_late.response.send_message.call_args.args[0].lower())
        self.assertEqual(store.entries[1], {202})

        # Close when due -> disables Join, saves once, sends new reply naming winner & entrant count
        processed = await bot.giveaway_service.process_pending_once()
        self.assertEqual(processed, 1)
        self.assertTrue(store.giveaways[1].announced)
        self.assertEqual(store.giveaways[1].status, "drawn")

        # Original message edited with disabled Join button
        self.assertEqual(len(channel.edited_messages), 1)
        edited_mid, edit_kwargs = channel.edited_messages[0]
        self.assertEqual(edited_mid, posted["id"])
        edited_view: GiveawayJoinView = edit_kwargs["view"]  # type: ignore[assignment]
        self.assertTrue(next(iter(edited_view.children)).item.disabled)  # type: ignore[attr-defined]

        # New reply sent referencing original message, naming winner & entrant count
        self.assertEqual(len(channel.sent_messages), 2)
        reply = channel.sent_messages[1]
        self.assertEqual(reply["reference"].message_id, posted["id"])  # type: ignore[union-attr]
        self.assertIn("<@202>", str(reply["content"]))
        self.assertIn("Entrants: **1**", str(reply["content"]))

        # Running process_pending_once again is a no-op
        self.assertEqual(await bot.giveaway_service.process_pending_once(), 0)

    async def test_restart_overdue_and_crash_before_announced_recovery(self) -> None:
        store = _InMemoryGiveawayStore()
        channel = _make_fake_channel(555001)
        mgmt_gid = PRODUCTION_PAK_MANAGEMENT_GUILD_ID

        # 1. Overdue active giveaway created before restart (with pre-deadline entry)
        g1 = await store.create_giveaway(
            guild_id=mgmt_gid,
            channel_id=channel.id,
            host_user_id=1,
            prize="Overdue Prize",
            duration_seconds=60,
            ends_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        await store.set_giveaway_message_id(g1.id, 1001)
        await store.join_giveaway(g1.id, mgmt_gid, 301)
        store.giveaways[g1.id] = replace(
            store.giveaways[g1.id],
            ends_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )

        # 2. Giveaway drawn before crash, but process died before setting announced=True
        g2 = await store.create_giveaway(
            guild_id=mgmt_gid,
            channel_id=channel.id,
            host_user_id=1,
            prize="Crash Mid-Announce Prize",
            duration_seconds=60,
            ends_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        await store.set_giveaway_message_id(g2.id, 1002)
        await store.join_giveaway(g2.id, mgmt_gid, 401)
        await store.join_giveaway(g2.id, mgmt_gid, 402)
        store.giveaways[g2.id] = replace(
            store.giveaways[g2.id],
            ends_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        )
        draw2 = await store.close_and_draw_giveaway(g2.id, rng=random.Random(7))
        assert draw2 is not None
        saved_winner_id = draw2.active_winners[0].user_id
        self.assertFalse(store.giveaways[g2.id].announced)

        # Fresh bot/service after restart recovers both
        restarted_bot = _make_bot(store, mgmt_gid=mgmt_gid, channel=channel)
        processed = await restarted_bot.giveaway_service.process_pending_once()
        self.assertEqual(processed, 2)
        self.assertTrue(store.giveaways[g1.id].announced)
        self.assertTrue(store.giveaways[g2.id].announced)

        # Verify crash recovery announced the EXACT SAME saved winner (never re-drawn)
        self.assertEqual(len(channel.sent_messages), 2)
        # g2 was unannounced (processed first), g1 was due (processed second)
        self.assertIn(f"<@{saved_winner_id}>", str(channel.sent_messages[0]["content"]))
        self.assertIn("<@301>", str(channel.sent_messages[1]["content"]))

    async def test_no_entries_and_insufficient_entries(self) -> None:
        store = _InMemoryGiveawayStore()
        channel = _make_fake_channel(555002)
        mgmt_gid = PRODUCTION_PAK_MANAGEMENT_GUILD_ID
        bot = _make_bot(store, mgmt_gid=mgmt_gid, channel=channel)

        # Zero entries
        g_empty = await store.create_giveaway(
            guild_id=mgmt_gid,
            channel_id=channel.id,
            host_user_id=1,
            prize="Empty Prize",
            duration_seconds=60,
            winner_count=2,
            ends_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        await store.set_giveaway_message_id(g_empty.id, 2001)

        # Insufficient entries: 3 winners requested, 2 entrants
        g_short = await store.create_giveaway(
            guild_id=mgmt_gid,
            channel_id=channel.id,
            host_user_id=1,
            prize="Shortfall Prize",
            duration_seconds=60,
            winner_count=3,
            ends_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        await store.set_giveaway_message_id(g_short.id, 2002)
        await store.join_giveaway(g_short.id, mgmt_gid, 501)
        await store.join_giveaway(g_short.id, mgmt_gid, 502)
        store.giveaways[g_short.id] = replace(
            store.giveaways[g_short.id],
            ends_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )

        processed = await bot.giveaway_service.process_pending_once()
        self.assertEqual(processed, 2)

        empty_msg = str(channel.sent_messages[0]["content"])
        self.assertIn("**0** entries", empty_msg)
        self.assertIn("no winner", empty_msg.lower())

        short_msg = str(channel.sent_messages[1]["content"])
        self.assertIn("<@501>", short_msg)
        self.assertIn("<@502>", short_msg)
        self.assertIn("2 of 3 winner slots filled", short_msg)
        self.assertIn("Entrants: **2**", short_msg)

    async def test_redraw_single_multi_selector_exclusion_and_exhaustion(self) -> None:
        store = _InMemoryGiveawayStore()
        channel = _make_fake_channel(555003)
        mgmt_gid = PRODUCTION_PAK_MANAGEMENT_GUILD_ID
        bot = _make_bot(store, mgmt_gid=mgmt_gid, channel=channel)

        host = _make_user(700)  # plain member host
        other = _make_user(701)
        organizer = _make_user(702, manage_events=True)

        # 2 winners, 3 entrants (601, 602, 603)
        g = await store.create_giveaway(
            guild_id=mgmt_gid,
            channel_id=channel.id,
            host_user_id=host.id,
            prize="Multi Prize",
            duration_seconds=60,
            winner_count=2,
            ends_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        await store.set_giveaway_message_id(g.id, 3001)
        for uid in (601, 602, 603):
            await store.join_giveaway(g.id, mgmt_gid, uid)
        store.giveaways[g.id] = replace(
            store.giveaways[g.id],
            ends_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )

        draw_res = await store.close_and_draw_giveaway(g.id, rng=random.Random(1))
        assert draw_res is not None
        await store.mark_giveaway_announced(g.id)
        initial_winners = [w.user_id for w in draw_res.active_winners]
        self.assertEqual(len(initial_winners), 2)
        remaining_entrant = next(uid for uid in (601, 602, 603) if uid not in initial_winners)

        group = build_giveaway_command()
        redraw_cmd = group.get_command("redraw")
        assert redraw_cmd is not None

        # Autocomplete: host sees their giveaway; non-host plain member sees none; organizer sees it
        ac_host = await autocomplete_redraw_giveaway(
            _make_interaction(bot, guild_id=mgmt_gid, user=host),
            "",
        )
        self.assertEqual([c.value for c in ac_host], [str(g.id)])
        ac_other = await autocomplete_redraw_giveaway(
            _make_interaction(bot, guild_id=mgmt_gid, user=other),
            "",
        )
        self.assertEqual(ac_other, [])
        ac_org = await autocomplete_redraw_giveaway(
            _make_interaction(bot, guild_id=mgmt_gid, user=organizer),
            "",
        )
        self.assertEqual([c.value for c in ac_org], [str(g.id)])

        # Winner autocomplete lists active winners
        ac_winners = await autocomplete_redraw_winner(
            _make_interaction(bot, guild_id=mgmt_gid, user=host, namespace=SimpleNamespace(giveaway=str(g.id))),
            "",
        )
        self.assertEqual({int(c.value) for c in ac_winners}, set(initial_winners))

        # Unauthorized member cannot redraw
        deny_inter = _make_interaction(bot, guild_id=mgmt_gid, user=other)
        await redraw_cmd.callback(deny_inter, giveaway=str(g.id))  # type: ignore[arg-type]
        self.assertTrue(deny_inter.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("host or an organizer", deny_inter.response.send_message.call_args.args[0].lower())

        # Host runs /giveaway redraw without winner on 2-winner giveaway -> shows RedrawWinnerSelectView
        members_map = {uid: _make_user(uid, name=f"Player{uid}") for uid in (601, 602, 603)}
        pick_prompt = _make_interaction(bot, guild_id=mgmt_gid, user=host, members=members_map)
        await redraw_cmd.callback(pick_prompt, giveaway=str(g.id))  # type: ignore[arg-type]
        sel_view = pick_prompt.response.send_message.call_args.kwargs["view"]
        self.assertIsInstance(sel_view, RedrawWinnerSelectView)

        # Select first winner to replace -> replaces ONLY that winner with remaining_entrant
        replaced_uid = initial_winners[0]
        select_item = next(c for c in sel_view.children if isinstance(c, RedrawWinnerSelect))
        select_item._values = [str(replaced_uid)]
        pick_cb_inter = _make_interaction(bot, guild_id=mgmt_gid, user=host)
        await select_item.callback(pick_cb_inter)

        # Verify NEW "Redraw" reply sent naming replacement and replaced winner
        self.assertEqual(len(channel.sent_messages), 1)
        redraw_reply = str(channel.sent_messages[0]["content"])
        self.assertIn("Redraw", redraw_reply)
        self.assertIn(f"<@{remaining_entrant}>", redraw_reply)
        self.assertIn(f"<@{replaced_uid}>", redraw_reply)

        # Verify current active winners: initial_winners[1] + remaining_entrant
        updated_res = await store.get_draw_result(g.id, guild_id=mgmt_gid)
        assert updated_res is not None
        self.assertEqual({w.user_id for w in updated_res.active_winners}, {initial_winners[1], remaining_entrant})

        # Second redraw attempt: ALL 3 entrants (2 active + 1 replaced) were already selected -> refused!
        exhaust_inter = _make_interaction(bot, guild_id=mgmt_gid, user=organizer)
        await redraw_cmd.callback(exhaust_inter, giveaway=str(g.id), winner=str(remaining_entrant))  # type: ignore[arg-type]
        exhaust_msg = exhaust_inter.followup.send.call_args.args[0]
        self.assertIn("No eligible entrants remain", exhaust_msg)
        # Active winners remain unchanged
        final_res = await store.get_draw_result(g.id, guild_id=mgmt_gid)
        assert final_res is not None
        self.assertEqual({w.user_id for w in final_res.active_winners}, {initial_winners[1], remaining_entrant})

    async def test_single_winner_redraw_without_winner_arg_and_everyone_role_normalized(self) -> None:
        store = _InMemoryGiveawayStore()
        channel = _make_fake_channel(555004)
        mgmt_gid = PRODUCTION_PAK_MANAGEMENT_GUILD_ID
        bot = _make_bot(store, mgmt_gid=mgmt_gid, channel=channel)

        group = build_giveaway_command()
        start_cmd = group.get_command("start")
        redraw_cmd = group.get_command("redraw")
        assert start_cmd is not None and redraw_cmd is not None

        organizer = _make_user(800, manage_guild=True)
        everyone_role = SimpleNamespace(id=mgmt_gid, guild=SimpleNamespace(id=mgmt_gid), is_default=lambda: True)
        start_inter = _make_interaction(bot, guild_id=mgmt_gid, user=organizer, channel=channel)
        await start_cmd.callback(  # type: ignore[arg-type]
            start_inter,
            prize="Single Winner Prize",
            duration="3d",
            required_role=everyone_role,
        )
        # @everyone normalized to None (any server member)
        self.assertIsNone(store.giveaways[1].required_role_id)

        # Two entrants join
        await store.join_giveaway(1, mgmt_gid, 801)
        await store.join_giveaway(1, mgmt_gid, 802)
        store.giveaways[1] = replace(
            store.giveaways[1],
            ends_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        await bot.giveaway_service.process_pending_once()
        draw_res = await store.get_draw_result(1, guild_id=mgmt_gid)
        assert draw_res is not None
        first_winner = draw_res.active_winners[0].user_id
        other_entrant = 802 if first_winner == 801 else 801

        # Concurrent close_and_draw calls cannot double-draw
        self.assertIsNone(await store.close_and_draw_giveaway(1))

        # Single-winner /giveaway redraw without specifying `winner` auto-targets the single winner
        redraw_inter = _make_interaction(bot, guild_id=mgmt_gid, user=organizer)
        await redraw_cmd.callback(redraw_inter, giveaway="#1")  # type: ignore[arg-type]
        self.assertIn(f"<@{other_entrant}> replaces <@{first_winner}>", redraw_inter.followup.send.call_args.args[0])

    async def test_scheduler_loop_wakes_on_notify_and_closes_due_giveaway(self) -> None:
        store = _InMemoryGiveawayStore()
        channel = _make_fake_channel(555005)
        mgmt_gid = PRODUCTION_PAK_MANAGEMENT_GUILD_ID
        bot = _make_bot(store, mgmt_gid=mgmt_gid, channel=channel)

        g = await store.create_giveaway(
            guild_id=mgmt_gid,
            channel_id=channel.id,
            host_user_id=1,
            prize="Scheduled Prize",
            duration_seconds=60,
            ends_at=datetime.now(timezone.utc) + timedelta(milliseconds=50),
        )
        await store.set_giveaway_message_id(g.id, 4001)
        await store.join_giveaway(g.id, mgmt_gid, 901)

        task = asyncio.create_task(bot.giveaway_service.run_forever())
        try:
            bot.giveaway_service.notify()
            for _ in range(40):
                if store.giveaways[g.id].announced:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(store.giveaways[g.id].status, "drawn")
            self.assertTrue(store.giveaways[g.id].announced)
            self.assertEqual(len(channel.sent_messages), 1)
            self.assertIn("<@901>", str(channel.sent_messages[0]["content"]))
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def test_leave_giveaway_cutoff_and_rejoin(self) -> None:
        store = _InMemoryGiveawayStore()
        channel = _make_fake_channel(555006)
        mgmt_gid = PRODUCTION_PAK_MANAGEMENT_GUILD_ID
        bot = _make_bot(store, mgmt_gid=mgmt_gid, channel=channel)

        group = build_giveaway_command()
        start_cmd = group.get_command("start")
        assert start_cmd is not None

        organizer = _make_user(850, manage_guild=True)
        req_role = SimpleNamespace(id=7777, guild=SimpleNamespace(id=mgmt_gid), is_default=lambda: False)
        start_inter = _make_interaction(bot, guild_id=mgmt_gid, user=organizer, channel=channel)
        await start_cmd.callback(  # type: ignore[arg-type]
            start_inter,
            prize="Leaveable Prize",
            duration="1h",
            required_role=req_role,
        )

        # Public post remains unchanged: only the single Join button
        public_view: GiveawayJoinView = channel.sent_messages[0]["view"]  # type: ignore[assignment]
        self.assertEqual(len(public_view.children), 1)
        join_btn = next(iter(public_view.children))
        self.assertIsInstance(join_btn, GiveawayJoinButton)
        assert isinstance(join_btn, GiveawayJoinButton)

        # Two users join (u1 and u2)
        u1 = _make_user(901, role_ids=(7777,))
        u2 = _make_user(902, role_ids=(7777,))
        j1 = _make_interaction(bot, guild_id=mgmt_gid, user=u1, channel=channel)
        await join_btn.callback(j1)
        leave_view_1 = j1.response.send_message.call_args.kwargs["view"]
        self.assertIsInstance(leave_view_1, GiveawayLeaveView)
        leave_btn_1 = next(iter(leave_view_1.children))
        self.assertIsInstance(leave_btn_1, GiveawayLeaveButton)
        self.assertEqual(leave_btn_1.custom_id, "pak_giveaway:leave:1")

        # DynamicItem round-trip for Leave button across restart
        leave_match = re.match(r"pak_giveaway:leave:(?P<id>\d+)", leave_btn_1.custom_id)
        assert leave_match is not None
        restored_leave = await GiveawayLeaveButton.from_custom_id(
            SimpleNamespace(),  # type: ignore[arg-type]
            leave_btn_1.item,
            leave_match,
        )
        self.assertEqual(restored_leave.giveaway_id, 1)

        j2 = _make_interaction(bot, guild_id=mgmt_gid, user=u2, channel=channel)
        await join_btn.callback(j2)
        self.assertEqual(store.entries[1], {901, 902})

        # Already-entered reply ALSO includes Leave giveaway button
        j1_dup = _make_interaction(bot, guild_id=mgmt_gid, user=u1, channel=channel)
        await join_btn.callback(j1_dup)
        self.assertIn("already entered", j1_dup.response.send_message.call_args.args[0].lower())
        self.assertIsInstance(j1_dup.response.send_message.call_args.kwargs["view"], GiveawayLeaveView)

        # u1 taps Leave giveaway -> removes ONLY u1, updates private message without active buttons
        leave_u1 = _make_interaction(bot, guild_id=mgmt_gid, user=u1, channel=channel)
        await restored_leave.callback(leave_u1)
        leave_u1.response.edit_message.assert_awaited_once_with(
            content="You left the giveaway.",
            view=None,
        )
        self.assertEqual(store.entries[1], {902})

        # u1 can tap public Join again before close and re-enter (role check still enforced)
        u1_lost_role = _make_user(901, role_ids=())
        rejoin_denied = _make_interaction(bot, guild_id=mgmt_gid, user=u1_lost_role, channel=channel)
        await join_btn.callback(rejoin_denied)
        self.assertEqual(store.entries[1], {902})

        rejoin_ok = _make_interaction(bot, guild_id=mgmt_gid, user=u1, channel=channel)
        await join_btn.callback(rejoin_ok)
        self.assertIn("entered", rejoin_ok.response.send_message.call_args.args[0].lower())
        self.assertIsInstance(rejoin_ok.response.send_message.call_args.kwargs["view"], GiveawayLeaveView)
        self.assertEqual(store.entries[1], {901, 902})

        # u2 leaves and does NOT rejoin -> u2 is excluded from draw
        leave_u2 = _make_interaction(bot, guild_id=mgmt_gid, user=u2, channel=channel)
        await restored_leave.callback(leave_u2)
        self.assertEqual(store.entries[1], {901})

        # Cutoff passes before close -> tapping Leave giveaway is rejected and entry stays intact
        store.giveaways[1] = replace(
            store.giveaways[1],
            ends_at=datetime.now(timezone.utc) - timedelta(seconds=2),
        )
        leave_late = _make_interaction(bot, guild_id=mgmt_gid, user=u1, channel=channel)
        await restored_leave.callback(leave_late)
        leave_late.response.edit_message.assert_not_called()
        self.assertTrue(leave_late.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("already ended", leave_late.response.send_message.call_args.args[0].lower())
        self.assertEqual(store.entries[1], {901})

        # Close giveaway -> only remaining entrant u1 is eligible & wins; entrant count is 1
        await bot.giveaway_service.process_pending_once()
        reply = str(channel.sent_messages[1]["content"])
        self.assertIn("<@901>", reply)
        self.assertNotIn("<@902>", reply)
        self.assertIn("Entrants: **1**", reply)

        # Leave after drawn status is also rejected
        leave_after_draw = _make_interaction(bot, guild_id=mgmt_gid, user=u1, channel=channel)
        await restored_leave.callback(leave_after_draw)
        self.assertIn("already ended", leave_after_draw.response.send_message.call_args.args[0].lower())

    async def test_multiple_or_required_roles_validation_ui_and_legacy_fallback(self) -> None:
        store = _InMemoryGiveawayStore()
        channel = _make_fake_channel(555007)
        mgmt_gid = PRODUCTION_PAK_MANAGEMENT_GUILD_ID
        bot = _make_bot(store, mgmt_gid=mgmt_gid, channel=channel)

        group = build_giveaway_command()
        start_cmd = group.get_command("start")
        assert start_cmd is not None

        organizer = _make_user(860, manage_guild=True)
        r1 = SimpleNamespace(id=101, guild=SimpleNamespace(id=mgmt_gid), is_default=lambda: False)
        r2 = SimpleNamespace(id=102, guild=SimpleNamespace(id=mgmt_gid), is_default=lambda: False)
        r3 = SimpleNamespace(id=103, guild=SimpleNamespace(id=mgmt_gid), is_default=lambda: False)
        everyone = SimpleNamespace(id=mgmt_gid, guild=SimpleNamespace(id=mgmt_gid), is_default=lambda: True)
        foreign_role = SimpleNamespace(id=999, guild=SimpleNamespace(id=999999), is_default=lambda: False)

        # Foreign role in required_role_2 is rejected
        bad_inter = _make_interaction(bot, guild_id=mgmt_gid, user=organizer, channel=channel)
        await start_cmd.callback(  # type: ignore[arg-type]
            bad_inter,
            prize="Bad Role Prize",
            duration="1h",
            required_role=r1,
            required_role_2=foreign_role,
        )
        self.assertTrue(bad_inter.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIn("this server", bad_inter.response.send_message.call_args.args[0].lower())
        self.assertEqual(len(store.giveaways), 0)

        # Start with 2 roles + @everyone (ignored) -> 2 unique roles stored and shown with "or"
        two_inter = _make_interaction(bot, guild_id=mgmt_gid, user=organizer, channel=channel)
        await start_cmd.callback(  # type: ignore[arg-type]
            two_inter,
            prize="Two Role Prize",
            duration="1h",
            required_role=r1,
            required_role_2=everyone,
            required_role_3=r2,
        )
        self.assertEqual(store.giveaways[1].required_role_ids, (101, 102))
        self.assertEqual(store.giveaways[1].required_role_id, 101)
        confirm_2 = two_inter.followup.send.call_args.args[0]
        self.assertIn("<@&101> or <@&102>", confirm_2)
        embed_2 = channel.sent_messages[0]["embed"]
        role_field_2 = next(f for f in embed_2.fields if f.name == "Required Roles (any one)")  # type: ignore[attr-defined]
        self.assertEqual(role_field_2.value, "<@&101> or <@&102>")

        # Start with 3 roles (also test dedupe when r1 appears twice)
        dup_inter = _make_interaction(bot, guild_id=mgmt_gid, user=organizer, channel=channel)
        await start_cmd.callback(  # type: ignore[arg-type]
            dup_inter,
            prize="Deduped Role Prize",
            duration="1h",
            required_role=r1,
            required_role_2=r1,
            required_role_3=r2,
        )
        self.assertEqual(store.giveaways[2].required_role_ids, (101, 102))

        three_inter = _make_interaction(bot, guild_id=mgmt_gid, user=organizer, channel=channel)
        await start_cmd.callback(  # type: ignore[arg-type]
            three_inter,
            prize="Three Role Prize",
            duration="1h",
            required_role=r1,
            required_role_2=r2,
            required_role_3=r3,
        )
        g3 = store.giveaways[3]
        self.assertEqual(g3.required_role_ids, (101, 102, 103))
        confirm_3 = three_inter.followup.send.call_args.args[0]
        self.assertIn("<@&101>, <@&102>, or <@&103>", confirm_3)
        embed_3 = build_active_giveaway_embed(g3)
        role_field_3 = next(f for f in embed_3.fields if f.name == "Required Roles (any one)")
        self.assertEqual(role_field_3.value, "<@&101>, <@&102>, or <@&103>")

        # Join check for g3: OR semantics
        view_3: GiveawayJoinView = channel.sent_messages[2]["view"]  # type: ignore[assignment]
        join_btn_3 = next(iter(view_3.children))
        assert isinstance(join_btn_3, GiveawayJoinButton)

        # Missing all 3 roles -> rejected with OR message
        none_user = _make_user(910, role_ids=(999,))
        j_none = _make_interaction(bot, guild_id=mgmt_gid, user=none_user, channel=channel)
        await join_btn_3.callback(j_none)
        self.assertTrue(j_none.response.send_message.call_args.kwargs["ephemeral"])
        self.assertEqual(
            j_none.response.send_message.call_args.args[0],
            "You need one of these roles to enter this giveaway: <@&101>, <@&102>, or <@&103>.",
        )
        self.assertEqual(store.entries[3], set())

        # Holding only role 2 or only role 3 qualifies
        only_r2 = _make_user(911, role_ids=(102,))
        only_r3 = _make_user(912, role_ids=(103,))
        await join_btn_3.callback(_make_interaction(bot, guild_id=mgmt_gid, user=only_r2, channel=channel))
        await join_btn_3.callback(_make_interaction(bot, guild_id=mgmt_gid, user=only_r3, channel=channel))
        self.assertEqual(store.entries[3], {911, 912})

        # Closed embed preserves the Required Roles (any one) field
        store.giveaways[3] = replace(g3, ends_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        draw_3 = await store.close_and_draw_giveaway(3, rng=random.Random(1))
        assert draw_3 is not None
        closed_embed = build_closed_giveaway_embed(draw_3)
        closed_role_field = next(f for f in closed_embed.fields if f.name == "Required Roles (any one)")
        self.assertEqual(closed_role_field.value, "<@&101>, <@&102>, or <@&103>")

        # Legacy record with only required_role_id populated still renders single-role label
        legacy = replace(g3, required_role_id=555, required_role_ids=())
        legacy_embed = build_active_giveaway_embed(legacy)
        legacy_field = next(f for f in legacy_embed.fields if f.name == "Required Role")
        self.assertEqual(legacy_field.value, "<@&555>")


if __name__ == "__main__":
    unittest.main()
