from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from pi.pak.commands.weights import (
    WeightsPaginatorView,
    build_provisional_roster,
    format_compact_weight,
    format_weights_embed,
    sort_members_by_weight,
)
from pi.pak.fwastats import (
    FwaStatsError,
    MemberWeight,
    normalize_tag,
    parse_member_weights,
    parse_war_members,
    weight_to_th_band,
)


class FwaStatsParsingTests(unittest.TestCase):
    def test_normalize_tag(self) -> None:
        self.assertEqual(normalize_tag("2lcuu9yyu"), "#2LCUU9YYU")
        self.assertEqual(normalize_tag(" #2LCUU9YYU "), "#2LCUU9YYU")
        with self.assertRaises(ValueError):
            normalize_tag("   ")

    def test_weight_to_th_band_boundaries(self) -> None:
        self.assertIsNone(weight_to_th_band(None))
        self.assertIsNone(weight_to_th_band(0))
        self.assertEqual(weight_to_th_band(170_000), 17)
        self.assertEqual(weight_to_th_band(170_001), 18)
        self.assertEqual(weight_to_th_band(180_000), 18)
        self.assertEqual(weight_to_th_band(180_001), 19)
        self.assertEqual(weight_to_th_band(190_000), 19)

    def test_format_compact_weight_preserves_exact_values(self) -> None:
        self.assertEqual(format_compact_weight(None), "N/A")
        self.assertEqual(format_compact_weight(187000), "187k")
        self.assertEqual(format_compact_weight(179500), "179,500")

    def test_parse_member_weights_valid_payload(self) -> None:
        payload = [
            {
                "tag": "#LPCUP8LL",
                "name": "Tom7363",
                "role": "Co-leader",
                "rank": 1,
                "townHall": 19,
                "weight": 179000,
                "inWar": True,
            },
            {
                "tag": "#ABC",
                "name": "Alt",
                "townHall": 15,
                "weight": None,
                "inWar": False,
            },
        ]
        members = parse_member_weights(payload)
        self.assertEqual(len(members), 2)
        self.assertEqual(members[0].name, "Tom7363")
        self.assertEqual(members[0].weight, 179000)
        self.assertTrue(members[0].in_war)
        self.assertIsNone(members[1].weight)
        self.assertFalse(members[1].in_war)

    def test_parse_member_weights_rejects_non_list(self) -> None:
        with self.assertRaises(FwaStatsError):
            parse_member_weights({"error": "bad"})

    def test_parse_war_members_valid_payload(self) -> None:
        payload = [
            {
                "position": 1,
                "tag": "#LPCUP8LL",
                "name": "Tom7363",
                "townHall": 19,
                "weight": 179000,
            }
        ]
        members = parse_war_members(payload)
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0].tag, "#LPCUP8LL")
        self.assertEqual(members[0].weight, 179000)
        self.assertEqual(members[0].rank, 1)


class WeightsFormattingTests(unittest.TestCase):
    def test_build_provisional_roster_fills_from_departed(self) -> None:
        current = [
            MemberWeight("#1", "War1", 19, 185000, True, 1, "Co-leader"),
            MemberWeight("#2", "Bench", 17, 165000, False, 2, "Member"),
        ]
        departed = [
            MemberWeight("#3", "Left1", 18, 175000, False, None, None),
            MemberWeight("#4", "Left2", 16, 155000, False, None, None),
        ]
        entries, current_count, prov_count = build_provisional_roster(
            current, departed, target_size=3
        )
        self.assertEqual(len(entries), 3)
        self.assertEqual(current_count, 2)
        self.assertEqual(prov_count, 1)
        self.assertEqual([e.member.name for e in entries], ["War1", "Left1", "Bench"])

    def test_compact_layout_full_vs_provisional_and_sanitization(self) -> None:
        # Full current (no provisional) -> single total line, no footer, no fields
        full_members = [
            MemberWeight("#1", "Tom`7363", 19, 187000, True, 1, "Co-leader"),
            MemberWeight("#2", "Exact", 18, 179500, True, 2, "Member"),
        ]
        embed_full = format_weights_embed(full_members)
        self.assertEqual(embed_full.title, "The Originals · War weights")
        self.assertEqual(embed_full.fields, [])
        self.assertIsNone(embed_full.footer.text)
        self.assertIn("**366,500** · 2 players", embed_full.description or "")
        self.assertIn("1. 187k | TH19 | Tom'7363", embed_full.description or "")
        self.assertIn("2. 179,500 | TH18 | Exact", embed_full.description or "")

        # With provisional fill -> Current + Projected lines, actual TH only where different, ~ footer
        members = [
            MemberWeight("#2", "Lower", 16, 150000, False, 2, "Member"),
            MemberWeight("#1", "Top", 19, 179000, True, 1, "Co-leader"),
            MemberWeight("#3", "Unweighed", 14, None, False, 3, "Member"),
        ]
        departed = [MemberWeight("#4", "Left", 18, 175000, False, None, None)]
        sorted_members = sort_members_by_weight(members)
        self.assertEqual([m.name for m in sorted_members], ["Top", "Lower", "Unweighed"])

        embed = format_weights_embed(members, departed_members=departed)
        desc = embed.description or ""
        self.assertIn("Current: **329,000** · 3 players", desc)
        self.assertIn("Projected: **504,000** · 4 players (1 from previous war)", desc)
        self.assertIn("1. 179k | TH18 (actual TH19) | Top", desc)
        self.assertIn("2.~ 175k | TH18 | Left", desc)
        self.assertIn("3. 150k | TH15 (actual TH16) | Lower", desc)
        self.assertIn("4. N/A | TH? | Unweighed", desc)
        self.assertEqual(embed.footer.text, "~ = from the previous war")


class WeightsPaginatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_pagination_boundaries_25_26_50_and_author_lock(self) -> None:
        # 25 members -> 1 page
        m25 = [MemberWeight(f"#{i}", f"P{i:02d}", 19, 185000 - i, True, i, "Member") for i in range(25)]
        entries25, c25, p25 = build_provisional_roster(m25)
        view25 = WeightsPaginatorView(
            author_id=1,
            entries=entries25,
            current_count=c25,
            provisional_count=p25,
            current_weight=sum(m.weight or 0 for m in m25),
            projected_weight=sum(m.weight or 0 for m in m25),
        )
        self.assertEqual(view25.total_pages, 1)

        # 26 members -> 2 pages
        m26 = [MemberWeight(f"#{i}", f"P{i:02d}", 19, 185000 - i, True, i, "Member") for i in range(26)]
        entries26, c26, p26 = build_provisional_roster(m26)
        view26 = WeightsPaginatorView(
            author_id=1,
            entries=entries26,
            current_count=c26,
            provisional_count=p26,
            current_weight=sum(m.weight or 0 for m in m26),
            projected_weight=sum(m.weight or 0 for m in m26),
        )
        self.assertEqual(view26.total_pages, 2)

        # 48 current + 2 provisional = 50 -> page 1 has NO ~ footer, page 2 HAS ~ footer
        m48 = [MemberWeight(f"#{i}", f"Cur{i:02d}", 19, 189000 - i * 100, True, i, "Member") for i in range(48)]
        d2 = [
            MemberWeight("#D1", "Dep1", 17, 165000, False, None, None),
            MemberWeight("#D2", "Dep2", 16, 155000, False, None, None),
        ]
        entries50, c50, p50 = build_provisional_roster(m48, d2)
        view50 = WeightsPaginatorView(
            author_id=111,
            entries=entries50,
            current_count=c50,
            provisional_count=p50,
            current_weight=sum(e.member.weight or 0 for e in entries50 if not e.provisional),
            projected_weight=sum(e.member.weight or 0 for e in entries50),
        )
        self.assertEqual(view50.total_pages, 2)
        page1 = view50.build_embed()
        self.assertIsNone(page1.footer.text)
        self.assertIn("1. 189k | TH19 | Cur00", page1.description or "")

        # Other user cannot flip page
        other_inter = SimpleNamespace(
            client=SimpleNamespace(),
            user=SimpleNamespace(id=222),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        )
        await view50.next_button.callback(other_inter)
        other_inter.response.send_message.assert_awaited_once()
        self.assertTrue(other_inter.response.send_message.call_args.kwargs["ephemeral"])
        self.assertEqual(view50.page, 0)

        # Invoking author flips to page 2 -> shows ranks 26..50 and ~ footer
        author_inter = SimpleNamespace(
            user=SimpleNamespace(id=111),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        )
        await view50.next_button.callback(author_inter)
        self.assertEqual(view50.page, 1)
        page2 = author_inter.response.edit_message.call_args.kwargs["embed"]
        self.assertIn("26. ", page2.description or "")
        self.assertIn("49.~ 165k | TH17 | Dep1", page2.description or "")
        self.assertEqual(page2.footer.text, "~ = from the previous war")

        owner_inter = SimpleNamespace(
            client=SimpleNamespace(get_owner_user_ids=lambda: frozenset({333})),
            user=SimpleNamespace(id=333),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        )
        await view50.prev_button.callback(owner_inter)
        owner_inter.response.edit_message.assert_awaited_once()
        self.assertEqual(view50.page, 0)


if __name__ == "__main__":
    unittest.main()
