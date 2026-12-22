from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
import coc

from pi.bridge.coc_tools import register_coc_tools
from pi.bridge.config import PiBridgeConfig
from pi.bridge.runtime import BridgeRuntime, create_standalone_app
from pi.pak.coc_service import (
    CocFetchError,
    CocPrivateWarLogError,
    CocService,
    LiveCurrentWar,
    LiveWarAttack,
    LiveWarClan,
    LiveWarMember,
)
from pi.pak.config import AppConfig
from pi.profiles import PakClanProfile, PakGuildProfile
from pi.unified_bot import UnifiedConfig, UnifiedDiscordBot


def _make_raw_war(
    *,
    state: str = "inWar",
    status: str = "winning",
    team_size: int = 5,
    attacks_per_member: int = 2,
) -> SimpleNamespace:
    if state == "notInWar":
        return SimpleNamespace(state="notInWar")
    prep = SimpleNamespace(time=datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc))
    start = SimpleNamespace(time=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc))
    end = SimpleNamespace(time=datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc))

    m2 = SimpleNamespace(
        tag="#p2",
        name="Bravo",
        town_hall=16,
        map_position=2,
        defense_count=1,
        best_opponent_attack=SimpleNamespace(stars=2, destruction=78.456),
        attacks=[
            SimpleNamespace(order=4, defender_tag="#o2", stars=3, destruction=100.0, duration=110),
        ],
    )
    m1 = SimpleNamespace(
        tag="#P1",
        name="Alpha",
        town_hall=17,
        map_position=1,
        defense_count=0,
        best_opponent_attack=None,
        attacks=[
            SimpleNamespace(order=3, defender_tag="#o1", stars=2, destruction=88.5, duration=140),
            SimpleNamespace(order=1, defender_tag="#o2", stars=3, destruction=100.0, duration=95),
        ],
    )
    clan = SimpleNamespace(
        tag="#2lcuu9yyu",
        name="The Originals",
        level=25,
        stars=14,
        destruction=94.556,
        attacks_used=9,
        total_attacks=10,
        max_stars=15,
        members=[m2, m1],
    )
    opponent = SimpleNamespace(
        tag="#OPPTAG1",
        name="Rivals",
        level=22,
        stars=11,
        destruction=87.2,
        attacks_used=8,
        total_attacks=10,
        max_stars=15,
        members=[],
    )
    return SimpleNamespace(
        state=state,
        status=status,
        team_size=team_size,
        attacks_per_member=attacks_per_member,
        preparation_start_time=prep,
        start_time=start,
        end_time=end,
        clan=clan,
        opponent=opponent,
    )


class CocServiceCurrentWarTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_current_war_uses_get_clan_war_only_and_normalizes(self) -> None:
        svc = CocService(AppConfig(discord_token="tok", coc_tokens=("manual",)))
        fake_client = SimpleNamespace(
            get_clan_war=AsyncMock(return_value=_make_raw_war()),
            get_current_war=AsyncMock(side_effect=AssertionError("Must not call get_current_war (CWL lookup)")),
            close=AsyncMock(),
        )
        svc._client = fake_client

        war = await svc.fetch_current_war(" 2lcuu9yyu ")

        fake_client.get_clan_war.assert_awaited_once_with("#2LCUU9YYU")
        fake_client.get_current_war.assert_not_awaited()
        self.assertEqual(war.clan_tag, "#2LCUU9YYU")
        self.assertEqual(war.state, "inWar")
        self.assertEqual(war.status, "winning")
        self.assertEqual(war.team_size, 5)
        self.assertEqual(war.attacks_per_member, 2)
        self.assertEqual(war.preparation_start_time, "2026-12-20T12:00:00Z")
        self.assertEqual(war.start_time, "2026-12-21T12:00:00Z")
        self.assertEqual(war.end_time, "2026-12-22T12:00:00Z")
        assert war.clan is not None and war.opponent is not None
        self.assertEqual(war.clan.stars, 14)
        self.assertEqual(war.clan.destruction_percentage, 94.56)
        self.assertEqual(war.clan.attacks_used, 9)
        self.assertEqual(war.clan.total_attacks, 10)
        self.assertEqual(war.clan.max_stars, 15)
        # Members sorted by map_position; attacks sorted by order
        self.assertEqual([m.tag for m in war.clan.members], ["#P1", "#P2"])
        self.assertEqual([a.order for a in war.clan.members[0].attacks], [1, 3])
        self.assertEqual(war.clan.members[1].best_opponent_stars, 2)
        self.assertEqual(war.clan.members[1].best_opponent_destruction, 78.46)
        self.assertEqual(war.opponent.tag, "#OPPTAG1")

    async def test_fetch_current_war_not_in_war(self) -> None:
        svc = CocService(AppConfig(discord_token="tok", coc_tokens=("manual",)))
        svc._client = SimpleNamespace(
            get_clan_war=AsyncMock(return_value=_make_raw_war(state="notInWar")),
            close=AsyncMock(),
        )

        war = await svc.fetch_current_war("#9J2YLC98")
        self.assertEqual(war.clan_tag, "#9J2YLC98")
        self.assertEqual(war.state, "notInWar")
        self.assertIsNone(war.status)
        self.assertIsNone(war.clan)
        self.assertIsNone(war.opponent)

    async def test_fetch_current_war_maps_errors(self) -> None:
        svc = CocService(AppConfig(discord_token="tok", coc_tokens=("manual",)))
        priv_exc = coc.PrivateWarLog(SimpleNamespace(status=403, reason="accessDenied"), {"reason": "accessDenied"})
        svc._client = SimpleNamespace(get_clan_war=AsyncMock(side_effect=priv_exc), close=AsyncMock())
        with self.assertRaises(CocPrivateWarLogError):
            await svc.fetch_current_war("#ABC123")

        not_found_exc = coc.NotFound(SimpleNamespace(status=404, reason="notFound"), {"reason": "notFound"})
        svc._client = SimpleNamespace(get_clan_war=AsyncMock(side_effect=not_found_exc), close=AsyncMock())
        with self.assertRaises(CocFetchError):
            await svc.fetch_current_war("#NOPE")


def _sample_live_war(clan_tag: str, clan_name: str, state: str = "inWar") -> LiveCurrentWar:
    if state == "notInWar":
        return LiveCurrentWar(
            clan_tag=clan_tag,
            state="notInWar",
            status=None,
            team_size=None,
            attacks_per_member=None,
            preparation_start_time=None,
            start_time=None,
            end_time=None,
            clan=None,
            opponent=None,
        )
    return LiveCurrentWar(
        clan_tag=clan_tag,
        state=state,
        status="winning",
        team_size=5,
        attacks_per_member=2,
        preparation_start_time="2026-12-20T12:00:00Z",
        start_time="2026-12-21T12:00:00Z",
        end_time="2026-12-22T12:00:00Z",
        clan=LiveWarClan(
            tag=clan_tag,
            name=clan_name,
            level=20,
            stars=13,
            destruction_percentage=91.2,
            attacks_used=8,
            total_attacks=10,
            max_stars=15,
            members=(
                LiveWarMember(
                    tag="#P1",
                    name="Alpha",
                    town_hall=17,
                    map_position=1,
                    attacks=(
                        LiveWarAttack(order=1, defender_tag="#O1", stars=3, destruction_percentage=100.0, duration_seconds=90),
                    ),
                ),
            ),
        ),
        opponent=LiveWarClan(
            tag="#OPP",
            name="Opponent",
            level=19,
            stars=10,
            destruction_percentage=84.0,
            attacks_used=7,
            total_attacks=10,
            max_stars=15,
            members=(),
        ),
    )


class CocMcpToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.config = PiBridgeConfig(
            discord_token="fake-pi-token",
            mcp_auth_token="test-mcp-secret",
            state_path=Path(self._tmpdir.name) / "pi_state.sqlite3",
        )
        self.runtime = BridgeRuntime(self.config)
        await self.runtime.start_store()
        self.fake_coc = SimpleNamespace(
            configured=True,
            fetch_current_war=AsyncMock(),
        )
        self.default_clans = (
            PakClanProfile(clan_tag="#9J2YLC98", clan_name="Pak"),
            PakClanProfile(clan_tag="#2LCUU9YYU", clan_name="The Originals"),
            PakClanProfile(clan_tag="#2QR0Q8QYL", clan_name="The Order"),
        )
        register_coc_tools(
            self.runtime.mcp_server,
            coc_service=self.fake_coc,
            get_default_clans=lambda: self.default_clans,
        )
        app = create_standalone_app(self.runtime)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.runtime.close()
        self._tmpdir.cleanup()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.config.mcp_auth_token}"}

    async def _call_tool(self, arguments: dict) -> dict:
        resp = await self.client.post(
            "/mcp",
            headers=self._headers(),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "coc_get_current_war", "arguments": arguments},
            },
        )
        self.assertEqual(resp.status, 200)
        return (await resp.json())["result"]

    async def test_tool_listed_read_only_and_checks_arbitrary_clan_tag(self) -> None:
        list_resp = await self.client.post(
            "/mcp",
            headers=self._headers(),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        tools = {t["name"]: t for t in (await list_resp.json())["result"]["tools"]}
        self.assertIn("coc_get_current_war", tools)
        self.assertTrue(tools["coc_get_current_war"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["coc_get_current_war"]["annotations"]["destructiveHint"])

        self.fake_coc.fetch_current_war.return_value = _sample_live_war("#OTHER99", "Other Clan")
        res = await self._call_tool({"clan_tag": "other99"})
        self.assertFalse(res["isError"])
        self.fake_coc.fetch_current_war.assert_awaited_once_with("#OTHER99")
        body = json.loads(res["content"][0]["text"])
        self.assertEqual(body["clan_tag"], "#OTHER99")
        self.assertEqual(body["state"], "inWar")
        self.assertNotIn("members", body["clan"])

        res_members = await self._call_tool({"clan_tag": "#OTHER99", "include_members": True})
        self.assertFalse(res_members["isError"])
        body_members = json.loads(res_members["content"][0]["text"])
        self.assertEqual(len(body_members["clan"]["members"]), 1)
        self.assertEqual(body_members["clan"]["members"][0]["attacks_used"], 1)

    async def test_omitted_clan_tag_checks_all_managed_clans_and_isolates_errors(self) -> None:
        async def fake_fetch(tag: str) -> LiveCurrentWar:
            if tag == "#9J2YLC98":
                return _sample_live_war(tag, "Pak", state="inWar")
            if tag == "#2LCUU9YYU":
                raise CocPrivateWarLogError(f"Clan {tag} has a private war log.")
            return _sample_live_war(tag, "The Order", state="notInWar")

        self.fake_coc.fetch_current_war.side_effect = fake_fetch
        res = await self._call_tool({})
        self.assertFalse(res["isError"])
        wars = json.loads(res["content"][0]["text"])["wars"]
        self.assertEqual(len(wars), 3)
        self.assertEqual(wars[0]["state"], "inWar")
        self.assertEqual(wars[1]["error"], "private_war_log")
        self.assertEqual(wars[2]["state"], "notInWar")

    async def test_validation_and_private_war_log_errors(self) -> None:
        bad_bool = await self._call_tool({"include_members": "yes"})
        self.assertTrue(bad_bool["isError"])

        bad_tag = await self._call_tool({"clan_tag": "   "})
        self.assertTrue(bad_tag["isError"])

        self.fake_coc.fetch_current_war.side_effect = CocPrivateWarLogError("Private war log.")
        priv = await self._call_tool({"clan_tag": "#PRIV1"})
        self.assertTrue(priv["isError"])
        self.assertIn("Private war log", json.loads(priv["content"][0]["text"])["error"])

    async def test_unconfigured_coc_service_returns_error(self) -> None:
        self.runtime.mcp_server._tools.clear()
        register_coc_tools(
            self.runtime.mcp_server,
            coc_service=None,
            get_default_clans=lambda: self.default_clans,
        )
        res = await self._call_tool({"clan_tag": "#2LCUU9YYU"})
        self.assertTrue(res["isError"])
        self.assertIn("not configured", json.loads(res["content"][0]["text"])["error"])


class UnifiedBotCocMcpWiringTests(unittest.TestCase):
    def test_pi_only_initializes_lazy_coc_service_when_creds_present(self) -> None:
        cfg = UnifiedConfig(
            discord_token="test-token",
            host="127.0.0.1",
            port=8080,
            pak_enabled=False,
            pak_guilds=(),
            pak_clans=(PakClanProfile(clan_tag="#2LCUU9YYU", clan_name="The Originals"),),
            database_url=None,
            coc_email=None,
            coc_password=None,
            coc_tokens=("tok-1",),
            macrion_enabled=False,
            macrion_targets=(),
            pi_enabled=True,
        )
        with patch.dict(
            os.environ,
            {"PI_DISCORD_TOKEN": "test-token", "PI_MCP_AUTH_TOKEN": "mcp-secret"},
            clear=False,
        ):
            bot = UnifiedDiscordBot(cfg)
        self.assertIsNotNone(bot.coc_service)
        assert bot.coc_service is not None
        self.assertTrue(bot.coc_service.configured)
        assert bot.pi_mcp_server is not None
        self.assertIn("coc_get_current_war", bot.pi_mcp_server._tools)

    def test_pak_and_pi_share_single_coc_service_instance(self) -> None:
        cfg = UnifiedConfig(
            discord_token="test-token",
            host="127.0.0.1",
            port=8080,
            pak_enabled=True,
            pak_guilds=(PakGuildProfile(guild_id=123),),
            pak_clans=(PakClanProfile(clan_tag="#2LCUU9YYU", clan_name="The Originals"),),
            database_url="postgresql://user:pass@localhost:5432/test",
            coc_email=None,
            coc_password=None,
            coc_tokens=("tok-1",),
            macrion_enabled=False,
            macrion_targets=(),
            pi_enabled=True,
        )
        with patch.dict(
            os.environ,
            {"PI_DISCORD_TOKEN": "test-token", "PI_MCP_AUTH_TOKEN": "mcp-secret"},
            clear=False,
        ):
            bot = UnifiedDiscordBot(cfg)
        self.assertIsNotNone(bot.coc_service)
        assert bot.pi_mcp_server is not None
        self.assertIn("coc_get_current_war", bot.pi_mcp_server._tools)


if __name__ == "__main__":
    unittest.main()
