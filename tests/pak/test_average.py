from __future__ import annotations

from datetime import datetime, timezone
import unittest

from pi.pak.commands.average import (
    adjust_medians_to_total,
    filter_recent_weighed_clans,
    format_average_embed,
)
from pi.pak.fwastats import ClanSummary, MemberWeight, parse_clan_summaries


class AverageCommandTests(unittest.TestCase):
    def test_parse_clan_summaries(self) -> None:
        payload = [
            {
                "tag": "#CLAN1",
                "name": "Clan One",
                "estimatedWeight": 8000,
                "weightSubmitDate": "2026-10-29T15:00:44Z",
                "th19Count": 10,
                "th18Count": 15,
            },
            {
                "tag": "#CLAN2",
                "name": "No Weight",
                "estimatedWeight": 0,
            },
        ]
        clans = parse_clan_summaries(payload)
        self.assertEqual(len(clans), 2)
        self.assertEqual(clans[0].estimated_weight, 8000)
        self.assertEqual(clans[0].th_counts["TH19"], 10)
        self.assertIsNone(clans[1].estimated_weight)

    def test_filter_recent_weighed_clans(self) -> None:
        now = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
        clans = [
            ClanSummary("#RECENT1", "R1", 8000, "2026-11-25T10:00:00Z", {"TH19": 12}),
            ClanSummary("#RECENT2", "R2", 8200, "2026-11-19T12:00:00Z", {"TH19": 14}),
            ClanSummary("#STALE", "Stale", 7000, "2026-11-10T10:00:00Z", {"TH19": 5}),
            ClanSummary("#NODATE", "NoDate", 7500, None, {"TH19": 8}),
        ]
        recent = filter_recent_weighed_clans(clans, days=7, now=now)
        self.assertEqual([c.tag for c in recent], ["#RECENT1", "#RECENT2"])

    def test_adjust_medians_to_total_scales_up_and_down_to_50(self) -> None:
        under = adjust_medians_to_total(
            {
                "TH19": [20, 20, 29],
                "TH18": [15, 15, 16],
                "TH17": [12, 12, 12],
            },
            target_total=50,
        )
        self.assertEqual(sum(under.values()), 50)
        self.assertGreater(under["TH19"], 20)

        over = adjust_medians_to_total(
            {
                "TH19": [20, 20, 20],
                "TH18": [20, 20, 20],
                "TH17": [1, 13, 13],
            },
            target_total=50,
        )
        self.assertEqual(sum(over.values()), 50)
        self.assertEqual(over["TH17"], 10)

    def test_compact_average_embed_full_vs_projected_and_no_clutter(self) -> None:
        now = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
        clans = [
            ClanSummary("#A", "A", 7800, "2026-11-24T10:00:00Z", {"TH19": 20, "TH18": 30}),
            ClanSummary("#B", "B", 8000, "2026-11-25T10:00:00Z", {"TH19": 20, "TH18": 30}),
            ClanSummary("#STALE", "Stale", 6000, "2026-10-01T10:00:00Z", {"TH19": 2, "TH18": 4}),
            ClanSummary("#2LCUU9YYU", "The Originals", 8400, "2026-10-25T10:00:00Z", {"TH19": 16, "TH18": 18}),
        ]
        members = [
            MemberWeight("#1", "P1", 19, 179000, True, 1, "Co-leader"),
            MemberWeight("#2", "P2", 19, 185000, True, 2, "Member"),
        ]

        # Full / no historical fills -> "Our player total", no footer
        embed = format_average_embed(clans, members, now=now)
        self.assertEqual(embed.title, "The Originals vs FWA · 7 days")
        self.assertEqual(embed.fields, [])
        self.assertIsNone(embed.footer.text)
        desc = embed.description or ""
        self.assertIn("FWA median: **7,900,000**", desc)
        self.assertIn("Range: 7,800,000–8,000,000", desc)
        self.assertIn("Our FWA estimate: **8,400,000** (+500,000 vs median)", desc)
        self.assertIn("Our player total: **364,000** (-7,536,000 vs median)", desc)
        self.assertNotIn("2/4 clans", desc)
        self.assertIn("TH    | FWA | Ours", desc)
        self.assertIn("TH19  |  20 |    1", desc)
        self.assertIn("TH18  |  30 |    1", desc)
        self.assertIn("Total |  50 |    2", desc)

        # With historical fill -> "Our projected total" + conditional footer
        departed = [MemberWeight("#D1", "Dep1", 17, 165000, False, None, None)]
        embed_fill = format_average_embed(clans, members, departed_members=departed, now=now)
        desc_fill = embed_fill.description or ""
        self.assertIn("Our projected total: **529,000** (-7,371,000 vs median)", desc_fill)
        self.assertEqual(embed_fill.footer.text, "Projected total includes 1 from previous war")


if __name__ == "__main__":
    unittest.main()
