from __future__ import annotations

import asyncio
from dataclasses import replace
import os
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import discord

from pi.host.app import HostManager
from pi.host.config import (
    BotSpec,
    HostConfig,
    build_macrion_env,
    build_pak_env,
    build_pi_env,
    build_pi_tunnel_env,
    build_unified_env,
)
from pi.host.supervisor import BotProcessSupervisor
from pi.profiles import BotProfile, MacrionTarget, PRODUCTION_PROFILE, PakGuildProfile
from pi.unified_bot import (
    UnifiedConfig,
    UnifiedConfigError,
    UnifiedDiscordBot,
    create_unified_web_app,
    resolve_unified_discord_token,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

from pi.bridge.config import PiBridgeConfig
from pi.bridge.mcp_server import PiMcpServer
from pi.bridge.storage import SqliteBridgeStore, SubscriptionRecord, canonical_json
from pi.bridge.webhook import WebhookDeliveryClient


class HostConfigAndIsolationTests(unittest.TestCase):
    def test_safe_defaults_keep_pi_disabled(self) -> None:
        cfg = HostConfig.from_env({}, load_env_file=False)
        unified = cfg.get_bot("unified")
        self.assertIsNotNone(unified)
        assert unified is not None
        self.assertTrue(unified.enabled)
        self.assertTrue(cfg.pak_enabled)
        self.assertTrue(cfg.macrion_enabled)
        self.assertFalse(cfg.pi_enabled)

    def test_pi_auto_enables_with_mcp_auth_token(self) -> None:
        creds = {"PI_MCP_AUTH_TOKEN": "auth"}
        self.assertTrue(HostConfig.from_env(creds, load_env_file=False).pi_enabled)

        for incomplete in ({}, {"PI_DISCORD_TOKEN": "tok"}, {"PI_MCP_AUTH_TOKEN": "   "}):
            self.assertFalse(HostConfig.from_env(incomplete, load_env_file=False).pi_enabled)

        override_env = {**creds, "ENABLE_PI": "false"}
        self.assertFalse(HostConfig.from_env(override_env, load_env_file=False).pi_enabled)

        unsafe_env = {"ENABLE_PI": "true", "PI_DISCORD_TOKEN": "tok"}
        self.assertFalse(HostConfig.from_env(unsafe_env, load_env_file=False).pi_enabled)

        explicit_ok = {**creds, "ENABLE_PI": "true"}
        self.assertTrue(HostConfig.from_env(explicit_ok, load_env_file=False).pi_enabled)

    def test_macrion_auto_enables_with_scoped_or_legacy_keys_and_fails_closed(self) -> None:
        empty_profile = BotProfile(name="production", macrion_targets=())
        with patch("pi.profiles.PRODUCTION_PROFILE", empty_profile):
            for incomplete in (
                {},
                {"MACRION_DISCORD_BOT_TOKEN": "tok", "MACRION_DISCORD_GUILD_ID": "111"},
                {"DISCORD_GUILD_ID": "111", "DISCORD_LOG_CHANNEL_ID": "   "},
            ):
                self.assertFalse(HostConfig.from_env(incomplete, load_env_file=False).macrion_enabled)
            self.assertFalse(
                HostConfig.from_env(
                    {"ENABLE_MACRION_JR": "true", "DISCORD_GUILD_ID": "111"},
                    load_env_file=False,
                ).macrion_enabled
            )

        scoped = {
            "MACRION_DISCORD_GUILD_ID": "1545719919642025984",
            "MACRION_DISCORD_LOG_CHANNEL_ID": "222",
        }
        self.assertTrue(HostConfig.from_env(scoped, load_env_file=False).macrion_enabled)

        # Configured profile pairs take precedence over env overrides
        prod_only_cfg = UnifiedConfig.from_env(
            {
                "DISCORD_TOKEN": "prod-tok",
                "DATABASE_URL": "postgresql://prod-db",
            }
        )
        self.assertTrue(prod_only_cfg.macrion_enabled)
        self.assertEqual(
            {(t.guild_id, t.log_channel_id) for t in prod_only_cfg.active_macrion_targets},
            {(1545719919642025984, 1572172971945238578), (1467409035824464038, 1578976060736016404)},
        )

        legacy = {
            "DISCORD_TOKEN": "pak-tok",
            "DISCORD_GUILD_ID": "1467409035824464038",
            "DISCORD_LOG_CHANNEL_ID": "444",
        }
        self.assertTrue(HostConfig.from_env(legacy, load_env_file=False).macrion_enabled)
        legacy_built = build_macrion_env(legacy, 18002)
        self.assertEqual(legacy_built["DISCORD_GUILD_ID"], "1467409035824464038")
        self.assertEqual(legacy_built["DISCORD_LOG_CHANNEL_ID"], "444")
        self.assertNotIn("DISCORD_TOKEN", legacy_built)

        self.assertFalse(
            HostConfig.from_env({**scoped, "ENABLE_MACRION_JR": "false"}, load_env_file=False).macrion_enabled
        )

    def test_unified_env_never_leaks_retired_bot_tokens(self) -> None:
        shared_env = {
            "PATH": "/usr/bin",
            "DISCORD_TOKEN": "canonical-secret",
            "PAK_DATABASE_URL": "postgres://pak",
            "PAK_COC_TOKENS": "coc-tok",
            "MACRION_DISCORD_BOT_TOKEN": "retired-mac-secret",
            "MACRION_DISCORD_GUILD_ID": "111",
            "MACRION_DISCORD_LOG_CHANNEL_ID": "222",
            "PI_DISCORD_TOKEN": "retired-pi-secret",
            "PI_MCP_AUTH_TOKEN": "pi-mcp-secret",
            "PI_DATABASE_URL": "postgres://pi",
            "PI_BRIDGE_COHOST": "true",
        }

        unified_env = build_unified_env(shared_env, 18001)
        self.assertEqual(unified_env["DISCORD_TOKEN"], "canonical-secret")
        self.assertEqual(unified_env["DISCORD_GUILD_ID"], "111")
        self.assertEqual(unified_env["DISCORD_LOG_CHANNEL_ID"], "222")
        self.assertEqual(unified_env["PI_MCP_AUTH_TOKEN"], "pi-mcp-secret")
        self.assertEqual(unified_env["PORT"], "18001")
        self.assertNotIn("PI_DISCORD_TOKEN", unified_env)
        self.assertNotIn("MACRION_DISCORD_BOT_TOKEN", unified_env)
        self.assertNotIn("DISCORD_BOT_TOKEN", unified_env)

    def test_build_pi_env_render_only_pak_dsn_fallback(self) -> None:
        base = {
            "PI_DISCORD_TOKEN": "pi-secret",
            "PI_MCP_AUTH_TOKEN": "pi-mcp-secret",
            "PAK_DATABASE_URL": "postgresql://pak-user:pass@host:5432/db",
            "DATABASE_URL": "postgresql://legacy-user:pass@host:5432/db",
        }

        # Laptop / non-Render: never share PAK DB
        local_env = build_pi_env(base, 18003)
        self.assertNotIn("PI_DATABASE_URL", local_env)
        self.assertEqual(local_env["PI_HOSTED_VOLATILE_STORAGE"], "1")

        # Render PR preview: never attach prod PAK DB
        pr_env = build_pi_env({**base, "RENDER": "true", "IS_PULL_REQUEST": "true"}, 18003)
        self.assertNotIn("PI_DATABASE_URL", pr_env)
        self.assertEqual(pr_env["PI_HOSTED_VOLATILE_STORAGE"], "1")

        # Render live: inherits PAK_DATABASE_URL (or DATABASE_URL fallback)
        render_env = build_pi_env({**base, "RENDER": "true"}, 18003)
        self.assertEqual(render_env["PI_DATABASE_URL"], "postgresql://pak-user:pass@host:5432/db")
        self.assertNotIn("PI_HOSTED_VOLATILE_STORAGE", render_env)

        legacy_render_env = build_pi_env(
            {
                "PI_DISCORD_TOKEN": "pi-secret",
                "PI_MCP_AUTH_TOKEN": "pi-mcp-secret",
                "DATABASE_URL": "postgresql://legacy-user:pass@host:5432/db",
                "RENDER": "true",
            },
            18003,
        )
        self.assertEqual(legacy_render_env["PI_DATABASE_URL"], "postgresql://legacy-user:pass@host:5432/db")

        # Explicit PI_DATABASE_URL always takes precedence
        explicit_env = build_pi_env(
            {**base, "RENDER": "true", "PI_DATABASE_URL": "postgresql://explicit-pi/db"},
            18003,
        )
        self.assertEqual(explicit_env["PI_DATABASE_URL"], "postgresql://explicit-pi/db")

    def test_pi_tunnel_config_and_env_isolation(self) -> None:
        base = {
            "PI_DISCORD_TOKEN": "pi-tok",
            "PI_MCP_AUTH_TOKEN": "pi-auth",
            "PI_TUNNEL_ID": "tunnel_123",
            "PI_TUNNEL_API_KEY": "sk-tunnel",
            "PAK_DISCORD_TOKEN": "pak-tok",
            "PAK_DATABASE_URL": "postgresql://pak/db",
            "MACRION_DISCORD_BOT_TOKEN": "mac-tok",
        }

        # Non-Render and Render PR preview never enable production tunnel
        self.assertFalse(HostConfig.from_env(base, load_env_file=False).get_bot("pi-tunnel").enabled)  # type: ignore[union-attr]
        self.assertFalse(
            HostConfig.from_env({**base, "RENDER": "true", "IS_PULL_REQUEST": "true"}, load_env_file=False).get_bot("pi-tunnel").enabled  # type: ignore[union-attr]
        )
        # Missing tunnel creds or ENABLE_PI=false -> disabled
        self.assertFalse(
            HostConfig.from_env({"RENDER": "true", "PI_DISCORD_TOKEN": "t", "PI_MCP_AUTH_TOKEN": "a"}, load_env_file=False).get_bot("pi-tunnel").enabled  # type: ignore[union-attr]
        )
        self.assertFalse(
            HostConfig.from_env({**base, "RENDER": "true", "ENABLE_PI": "false"}, load_env_file=False).get_bot("pi-tunnel").enabled  # type: ignore[union-attr]
        )

        # Render live with all creds -> enabled, targets loopback /mcp, isolated env
        cfg = HostConfig.from_env({**base, "RENDER": "true"}, load_env_file=False)
        tunnel_spec = cfg.get_bot("pi-tunnel")
        self.assertIsNotNone(tunnel_spec)
        assert tunnel_spec is not None
        self.assertTrue(tunnel_spec.enabled)
        self.assertEqual(tunnel_spec.ready_url, "http://127.0.0.1:18001/pi-health")
        assert tunnel_spec.command is not None
        self.assertIn("url=http://127.0.0.1:18001/mcp,channel=main", tunnel_spec.command)
        self.assertNotIn("sk-tunnel", " ".join(tunnel_spec.command))
        self.assertNotIn("pi-auth", " ".join(tunnel_spec.command))

        t_env = build_pi_tunnel_env(base, 18003)
        self.assertEqual(t_env["CONTROL_PLANE_TUNNEL_ID"], "tunnel_123")
        self.assertEqual(t_env["CONTROL_PLANE_API_KEY"], "sk-tunnel")
        self.assertEqual(t_env["PI_MCP_AUTH_HEADER"], "Bearer pi-auth")
        self.assertEqual(t_env["MCP_EXTRA_HEADERS"], "Authorization: env:PI_MCP_AUTH_HEADER")
        self.assertEqual(t_env["MCP_OAUTH_DISCOVERY"], "disabled")
        self.assertEqual(t_env["HEALTH_LISTEN_ADDR"], "127.0.0.1:0")
        for forbidden in (
            "PI_DISCORD_TOKEN",
            "PAK_DISCORD_TOKEN",
            "PAK_DATABASE_URL",
            "MACRION_DISCORD_BOT_TOKEN",
            "DISCORD_TOKEN",
            "DATABASE_URL",
        ):
            self.assertNotIn(forbidden, t_env)


class HostSupervisorIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_crashing_pi_hits_bounded_restarts_without_affecting_pak(self) -> None:
        pak_spec = BotSpec(
            name="pak",
            module="bot",
            working_dir=REPO_ROOT,
            internal_port=18101,
            enabled=True,
            env_builder=build_pak_env,
        )
        pi_spec = BotSpec(
            name="pi",
            module="pi_bridge",
            working_dir=REPO_ROOT,
            internal_port=18103,
            enabled=True,
            env_builder=build_pi_env,
        )
        host_cfg = HostConfig(
            max_restarts=2,
            restart_window_seconds=60.0,
            initial_backoff_seconds=0.05,
            max_backoff_seconds=0.1,
            shutdown_timeout_seconds=2.0,
            bots=(pak_spec, pi_spec),
        )
        pak_sup = BotProcessSupervisor(
            pak_spec,
            host_cfg,
            base_env={},
            command_override=(sys.executable, "-c", "import time; time.sleep(30)"),
        )
        pi_sup = BotProcessSupervisor(
            pi_spec,
            host_cfg,
            base_env={},
            command_override=(sys.executable, "-c", "import sys; sys.exit(1)"),
        )

        manager = HostManager(
            host_cfg,
            base_env={},
            supervisors={"pak": pak_sup, "pi": pi_sup},
        )
        await manager.start()
        try:
            for _ in range(40):
                if pi_sup.state == "failed":
                    break
                await asyncio.sleep(0.05)

            self.assertEqual(pi_sup.state, "failed")
            self.assertEqual(pi_sup.total_restarts, 2)
            self.assertEqual(pi_sup.last_exit_code, 1)

            self.assertEqual(pak_sup.state, "running")
            self.assertEqual(pak_sup.total_restarts, 0)
            self.assertIsNotNone(pak_sup.pid)
        finally:
            await manager.close()

    async def test_pi_tunnel_waits_for_pi_health_and_isolates_failures(self) -> None:
        ready_flag = {"ok": False}

        async def pi_health(_req: web.Request) -> web.Response:
            return web.json_response({"status": "ok"}, status=200 if ready_flag["ok"] else 503)

        health_app = web.Application()
        health_app.router.add_get("/health", pi_health)
        runner = web.AppRunner(health_app)
        await runner.setup()
        site = web.TCPSite(runner, host="127.0.0.1", port=0)
        await site.start()
        assert site._server is not None
        pi_port = int(site._server.sockets[0].getsockname()[1])

        tunnel_spec = BotSpec(
            name="pi-tunnel",
            module="tunnel-client",
            working_dir=REPO_ROOT,
            internal_port=pi_port,
            enabled=True,
            env_builder=build_pi_tunnel_env,
            ready_url=f"http://127.0.0.1:{pi_port}/health",
        )
        host_cfg = HostConfig(
            max_restarts=1,
            restart_window_seconds=60.0,
            initial_backoff_seconds=0.05,
            max_backoff_seconds=0.1,
            shutdown_timeout_seconds=2.0,
            bots=(tunnel_spec,),
        )
        sup = BotProcessSupervisor(
            tunnel_spec,
            host_cfg,
            base_env={},
            command_override=(sys.executable, "-c", "import sys; sys.exit(1)"),
        )
        sup.start()
        try:
            await asyncio.sleep(0.35)
            # Still waiting for 200 -> has not spawned/failed yet
            self.assertEqual(sup.state, "starting")
            self.assertEqual(sup.total_restarts, 0)

            ready_flag["ok"] = True
            for _ in range(40):
                if sup.state == "failed":
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(sup.state, "failed")
            self.assertEqual(sup.total_restarts, 1)
        finally:
            await sup.stop()
            await runner.cleanup()


class HostRoutingSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._runners: list[web.AppRunner] = []

        # 1. Mock PAK upstream
        pak_app = web.Application()
        pak_app.router.add_get("/", lambda _req: web.Response(text="PAK-Originals bot is awake."))
        pak_app.router.add_get(
            "/health",
            lambda _req: web.json_response(
                {
                    "status": "ok",
                    "discord_ready": True,
                    "database_connected": True,
                    "coc_configured": True,
                    "latency_ms": 42,
                }
            ),
        )
        # Unified upstream (PAK + Macrion Jr + Pi MCP)
        pi_cfg = PiBridgeConfig(
            discord_token="test-token",
            mcp_auth_token="super-secret-bearer",
            state_path=Path(self._tmpdir.name) / "pi.sqlite3",
        )
        self.pi_store = SqliteBridgeStore(pi_cfg.state_path)
        await self.pi_store.connect()
        self.pi_webhook = WebhookDeliveryClient()
        pi_mcp = PiMcpServer(
            pi_cfg,
            self.pi_store,
            self.pi_webhook,
            discord_ready_fn=lambda: True,
        )
        unified_app = web.Application()
        unified_app.router.add_get("/", lambda _req: web.Response(text="PAK-Originals bot is awake."))
        unified_app.router.add_get(
            "/health",
            lambda _req: web.json_response(
                {
                    "status": "ok",
                    "bot_ready": True,
                    "bot_user_id": "999999",
                    "pak_enabled": True,
                    "macrion_enabled": True,
                    "macrion_connected": True,
                    "pi_enabled": True,
                    "uptime_seconds": 1.2,
                }
            ),
        )
        unified_app.router.add_get("/healthz", lambda _req: web.json_response({"status": "ready"}))
        unified_app.router.add_get("/pi-health", pi_mcp.handle_health)
        unified_app.router.add_post("/mcp", pi_mcp.handle_mcp_post)
        unified_port = await self._start_upstream(unified_app)

        bots = (
            BotSpec("unified", "host.unified_bot", REPO_ROOT, unified_port, True, build_unified_env),
        )
        host_cfg = HostConfig(pak_enabled=True, macrion_enabled=True, pi_enabled=True, bots=bots)
        supervisors = {spec.name: BotProcessSupervisor(spec, host_cfg, base_env={}) for spec in bots}
        self.manager = HostManager(host_cfg, base_env={}, supervisors=supervisors)
        import aiohttp

        self.manager.client_session = aiohttp.ClientSession()
        self.client = TestClient(TestServer(self.manager.create_web_app()))
        await self.client.start_server()

    async def _start_upstream(self, app: web.Application) -> int:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host="127.0.0.1", port=0)
        await site.start()
        self._runners.append(runner)
        assert site._server is not None
        return int(site._server.sockets[0].getsockname()[1])

    async def asyncTearDown(self) -> None:
        await self.client.close()
        if self.manager.client_session is not None:
            await self.manager.client_session.close()
        for runner in self._runners:
            await runner.cleanup()
        await self.pi_webhook.close()
        await self.pi_store.close()
        self._tmpdir.cleanup()

    async def test_routes_preserve_pak_macrion_and_pi_auth_boundary(self) -> None:
        # PAK root and /health
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.text(), "PAK-Originals bot is awake.")

        health = await self.client.get("/health")
        self.assertEqual(health.status, 200)
        hdata = await health.json()
        self.assertEqual(hdata["status"], "ok")
        self.assertTrue(hdata["discord_ready"])
        self.assertEqual(hdata["bot_user_id"], "999999")
        self.assertIn("unified", hdata["bots"])

        # Macrion Jr /healthz and /macrion/healthz
        for path in ("/healthz", "/macrion/healthz"):
            mresp = await self.client.get(path)
            self.assertEqual(mresp.status, 200)
            self.assertEqual(await mresp.json(), {"status": "ready"})

        # Pi /pi-mcp/mcp rejects unauthenticated calls with 401 + Bearer challenge
        unauth = await self.client.post(
            "/pi-mcp/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        self.assertEqual(unauth.status, 401)
        self.assertIn("Bearer", unauth.headers.get("WWW-Authenticate", ""))

        # Pi /pi-mcp/mcp accepts authenticated initialize
        auth = await self.client.post(
            "/pi-mcp/mcp",
            headers={"Authorization": "Bearer super-secret-bearer"},
            json={"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
        )
        self.assertEqual(auth.status, 200)
        adata = await auth.json()
        self.assertEqual(adata["id"], 2)
        self.assertIn("result", adata)

        # Pi /pi-mcp/health
        phealth = await self.client.get("/pi-mcp/health")
        self.assertEqual(phealth.status, 200)

        # When production pi-tunnel is enabled, raw public /pi-mcp/* routes return 404 while / and /health stay 200
        tunnel_spec = BotSpec("pi-tunnel", "tunnel-client", REPO_ROOT, 18003, True, build_pi_tunnel_env)
        self.manager.supervisors["pi-tunnel"] = BotProcessSupervisor(tunnel_spec, self.manager.config, base_env={})
        self.assertEqual((await self.client.get("/pi-mcp/health")).status, 404)
        self.assertEqual((await self.client.post("/pi-mcp/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})).status, 404)
        self.assertEqual((await self.client.get("/health")).status, 200)

    async def test_pi_two_secret_offline_startup_and_ephemeral_sqlite_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "ephemeral_pi.sqlite3"
            env = {
                "PI_DISCORD_TOKEN": "two-secret-discord-token",
                "PI_MCP_AUTH_TOKEN": "two-secret-mcp-auth",
                "PI_STATE_PATH": str(state_file),
            }
            host_cfg = HostConfig.from_env(env, load_env_file=False)
            self.assertTrue(host_cfg.pi_enabled)

            with patch.dict(os.environ, env, clear=True):
                pi_cfg = PiBridgeConfig.from_env(load_dotenv=False)
            self.assertIsNone(pi_cfg.database_url)
            self.assertEqual(pi_cfg.state_path, state_file)

            store = SqliteBridgeStore(pi_cfg.state_path)
            await store.connect()
            self.assertTrue(state_file.is_file())
            await store.upsert_subscription(
                SubscriptionRecord(
                    id="sub_ephemeral",
                    principal="pi-owner",
                    event_name="discord.message.received",
                    arguments={},
                    arguments_json=canonical_json({}),
                    callback_url="https://example.com/hook",
                    signing_secret="whsec_MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
                    previous_secret=None,
                    previous_secret_expires_at=None,
                    expires_at=None,
                )
            )
            self.assertEqual(len(await store.list_active_subscriptions("discord.message.received")), 1)
            await store.close()

            # Simulate ephemeral filesystem loss on Render restart/redeploy
            state_file.unlink()
            reopened = SqliteBridgeStore(pi_cfg.state_path)
            await reopened.connect()
            self.assertEqual(await reopened.list_active_subscriptions("discord.message.received"), [])
            await reopened.close()


class UnifiedBotTests(unittest.IsolatedAsyncioTestCase):
    def test_token_precedence_and_fail_closed(self) -> None:
        self.assertEqual(resolve_unified_discord_token({"DISCORD_TOKEN": "canon"}), "canon")
        self.assertEqual(resolve_unified_discord_token({"PAK_DISCORD_TOKEN": "legacy"}), "legacy")
        self.assertEqual(
            resolve_unified_discord_token({"DISCORD_TOKEN": "same", "PAK_DISCORD_TOKEN": "same"}),
            "same",
        )
        with self.assertRaises(UnifiedConfigError):
            resolve_unified_discord_token({"DISCORD_TOKEN": "one", "PAK_DISCORD_TOKEN": "two"})
        with self.assertRaises(UnifiedConfigError):
            resolve_unified_discord_token(
                {"PI_DISCORD_TOKEN": "pi-only", "MACRION_DISCORD_BOT_TOKEN": "mac-only"}
            )

    def test_pak_requires_guild_id_fail_closed(self) -> None:
        empty_profile = BotProfile(name="production", pak_guilds=())
        with self.assertRaises(UnifiedConfigError):
            UnifiedConfig.from_env(
                {"DISCORD_TOKEN": "tok", "DATABASE_URL": "postgresql://db"},
                profile_override=empty_profile,
            )

    async def test_single_bot_guild_scoping_and_pi_delegation(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        with tempfile.TemporaryDirectory() as tmp:
            cfg = UnifiedConfig(
                discord_token="tok",
                host="127.0.0.1",
                port=8080,
                pak_enabled=True,
                pak_guilds=(PakGuildProfile(guild_id=1001),),
                database_url="postgresql://db",
                coc_email=None,
                coc_password=None,
                coc_tokens=(),
                macrion_enabled=True,
                macrion_targets=(MacrionTarget(guild_id=2002, log_channel_id=3003),),
                pi_enabled=True,
            )
            with patch.dict(
                os.environ,
                {
                    "PI_MCP_AUTH_TOKEN": "auth",
                    "PI_STATE_PATH": str(Path(tmp) / "pi_unified.sqlite3"),
                },
                clear=False,
            ):
                bot = UnifiedDiscordBot(cfg)

            self.assertIsNotNone(bot.pi_controller)
            self.assertIsNotNone(bot.roster_watcher)

            # setup_hook: guild-scoped sync only, never global sync
            assert bot.db is not None
            bot.db.connect = AsyncMock()  # type: ignore[method-assign]
            bot.db.close = AsyncMock()  # type: ignore[method-assign]
            bot.tree.copy_global_to = MagicMock()  # type: ignore[method-assign]
            bot.tree.sync = AsyncMock(return_value=[])  # type: ignore[method-assign]
            await bot.setup_hook()
            bot.tree.copy_global_to.assert_called_once()
            bot.tree.sync.assert_awaited_once()
            sync_kwargs = bot.tree.sync.await_args.kwargs
            self.assertEqual(sync_kwargs["guild"].id, 1001)
            self.assertEqual(len(bot.tree.get_commands()), 3)

            # Roster watcher store filters out non-PAK guilds
            bot.db.list_enabled_configs = AsyncMock(  # type: ignore[method-assign]
                return_value=[SimpleNamespace(guild_id=1001), SimpleNamespace(guild_id=9999)]
            )
            scoped_cfgs = await bot.roster_watcher.store.list_enabled_configs()  # type: ignore[union-attr]
            self.assertEqual([c.guild_id for c in scoped_cfgs], [1001])

            # Macrion Jr only logs for macrion_targets guild_id=2002
            dest_2002 = MagicMock()
            dest_2002.send = AsyncMock()
            bot.macrion_destinations[2002] = dest_2002
            await bot.on_member_join(SimpleNamespace(guild=SimpleNamespace(id=9999), id=1, bot=False))  # type: ignore[arg-type]
            dest_2002.send.assert_not_called()
            await bot.on_member_join(SimpleNamespace(guild=SimpleNamespace(id=2002), id=1, bot=False))  # type: ignore[arg-type]
            dest_2002.send.assert_awaited_once()

            # on_message delegates to pi_controller.handle_on_message
            assert bot.pi_controller is not None
            bot.pi_controller.handle_on_message = AsyncMock()  # type: ignore[method-assign]
            bot.process_commands = AsyncMock()  # type: ignore[method-assign]
            fake_msg = SimpleNamespace(id=55)
            await bot.on_message(fake_msg)  # type: ignore[arg-type]
            bot.pi_controller.handle_on_message.assert_awaited_once_with(fake_msg)

            # create_unified_web_app with bridge enabled: GET/POST /mcp auth + /pi-health + /health
            assert bot.pi_store is not None
            await bot.pi_store.connect()
            u_app = create_unified_web_app(bot)
            u_client = TestClient(TestServer(u_app))
            await u_client.start_server()
            try:
                self.assertEqual((await u_client.get("/health")).status, 200)
                self.assertEqual((await u_client.get("/pi-health")).status, 200)
                unauth_get = await u_client.get("/mcp")
                self.assertEqual(unauth_get.status, 401)
                self.assertIn("Bearer", unauth_get.headers.get("WWW-Authenticate", ""))
                auth_get = await u_client.get("/mcp", headers={"Authorization": "Bearer auth"})
                self.assertEqual(auth_get.status, 200)
                self.assertTrue((await auth_get.json())["eventsSupported"])
                unauth_post = await u_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                self.assertEqual(unauth_post.status, 401)
                auth_post = await u_client.post(
                    "/mcp",
                    headers={"Authorization": "Bearer auth"},
                    json={"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
                )
                self.assertEqual(auth_post.status, 200)
                self.assertIn("result", await auth_post.json())
            finally:
                await u_client.close()

            await bot.close()

    async def test_two_production_guilds_and_bidirectional_profile_isolation(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        from pi.pak.commands import resolve_guild_clan_config
        from pi.pak.commands.weights import build_weights_command

        # 1. Checked-in PRODUCTION_PROFILE has exact guild IDs and Macrion log channels
        self.assertEqual(
            {g.guild_id for g in PRODUCTION_PROFILE.pak_guilds},
            {1467409035824464038, 873498658946027552, 1575347712432279622},
        )
        self.assertEqual(
            {(t.guild_id, t.log_channel_id) for t in PRODUCTION_PROFILE.macrion_targets},
            {(1545719919642025984, 1572172971945238578), (1467409035824464038, 1578976060736016404)},
        )

        # Production ignores local_profile.py and never overrides explicit profile channel IDs from env
        prod_cfg = UnifiedConfig.from_env(
            {
                "DISCORD_TOKEN": "prod-tok",
                "DATABASE_URL": "postgresql://prod-db",
                "MACRION_DISCORD_GUILD_ID": "1545719919642025984",
                "MACRION_DISCORD_LOG_CHANNEL_ID": "999999999",
            }
        )
        self.assertNotIn(1509083380506165391, prod_cfg.pak_guild_ids)
        self.assertEqual(
            {(t.guild_id, t.log_channel_id) for t in prod_cfg.active_macrion_targets},
            {(1545719919642025984, 1572172971945238578), (1467409035824464038, 1578976060736016404)},
        )

        # Local test mode ignores PRODUCTION_PROFILE and production env, failing closed when no local mapping exists
        with patch("pi.profiles._load_local_test_profile", return_value=((), ())), patch(
            "pi.profiles.pak_settings._LOCAL_OVERRIDES_ACTIVE", False
        ):
            no_local_cfg = UnifiedConfig.from_env(
                {
                    "PI_TEST_MODE": "true",
                    "PAK_GUILD_ID": "1467409035824464038",
                    "MACRION_DISCORD_GUILD_ID": "1545719919642025984",
                    "MACRION_DISCORD_LOG_CHANNEL_ID": "7770001",
                    "DATABASE_URL": "postgresql://localhost/test",
                    "PI_DISCORD_TOKEN": "pi-test-tok",
                    "PI_MCP_AUTH_TOKEN": "auth",
                }
            )
            self.assertFalse(no_local_cfg.pak_enabled)
            self.assertFalse(no_local_cfg.macrion_enabled)
            self.assertTrue(no_local_cfg.pi_enabled)

        # 2. Two-production-guild PAK bot: independent clan configs, independent polling, Pi permissions untouched
        with tempfile.TemporaryDirectory() as tmp:
            two_guild_cfg = UnifiedConfig(
                discord_token="prod-tok",
                host="127.0.0.1",
                port=8080,
                pak_enabled=True,
                pak_guilds=(
                    PakGuildProfile(guild_id=1001, clan_tag="#CLAN1", clan_name="Clan One"),
                    PakGuildProfile(guild_id=2002, clan_tag="#CLAN2", clan_name="Clan Two"),
                ),
                database_url="postgresql://prod-db",
                coc_email=None,
                coc_password=None,
                coc_tokens=(),
                macrion_enabled=False,
                macrion_targets=(),
                pi_enabled=True,
            )
            with patch.dict(
                os.environ,
                {
                    "PI_MCP_AUTH_TOKEN": "auth",
                    "PI_STATE_PATH": str(Path(tmp) / "pi_two_guild.sqlite3"),
                },
                clear=False,
            ):
                bot = UnifiedDiscordBot(two_guild_cfg)

            assert bot.pi_config is not None
            self.assertEqual(bot.pi_config.allowed_guild_ids, frozenset())

            assert bot.db is not None
            bot.db.connect = AsyncMock()  # type: ignore[method-assign]
            bot.db.close = AsyncMock()  # type: ignore[method-assign]
            bot.tree.copy_global_to = MagicMock()  # type: ignore[method-assign]
            bot.tree.sync = AsyncMock(return_value=[])  # type: ignore[method-assign]
            await bot.setup_hook()
            self.assertEqual(bot.tree.sync.await_count, 2)
            synced_gids = [call.kwargs["guild"].id for call in bot.tree.sync.await_args_list]
            self.assertEqual(synced_gids, [1001, 2002])

            # Per-interaction clan resolution + fail-closed unconfigured guild
            self.assertEqual(resolve_guild_clan_config(bot, 1001), (True, "#CLAN1", "Clan One"))
            self.assertEqual(resolve_guild_clan_config(bot, 2002), (True, "#CLAN2", "Clan Two"))
            self.assertEqual(resolve_guild_clan_config(bot, 9999)[0], False)

            weights_cmd = build_weights_command()
            bad_interaction = SimpleNamespace(
                client=bot,
                guild_id=9999,
                user=SimpleNamespace(id=42),
                response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await weights_cmd.callback(bad_interaction)  # type: ignore[arg-type]
            bad_interaction.response.send_message.assert_awaited_once()
            bad_interaction.response.defer.assert_not_called()

            bot.db.list_enabled_configs = AsyncMock(  # type: ignore[method-assign]
                return_value=[
                    SimpleNamespace(guild_id=1001),
                    SimpleNamespace(guild_id=2002),
                    SimpleNamespace(guild_id=9999),
                ]
            )
            polled = await bot.roster_watcher.store.list_enabled_configs()  # type: ignore[union-attr]
            self.assertEqual([c.guild_id for c in polled], [1001, 2002])

            await bot.close()


    def test_unified_pi_test_mode_isolation_and_constraints(self) -> None:
        # 1. HostConfig in PI_TEST_MODE runs unified bot with PI_DISCORD_TOKEN only, blocking prod tokens/DB/Macrion channels
        env = {
            "PI_TEST_MODE": "true",
            "ENABLE_PAK": "true",
            "ENABLE_PI": "true",
            "DISCORD_TOKEN": "prod-token-must-not-be-used",
            "PAK_DISCORD_TOKEN": "legacy-pak-must-not-be-used",
            "DATABASE_URL": "postgresql://prod-db-must-not-be-used",
            "MACRION_DISCORD_GUILD_ID": "999111",
            "MACRION_DISCORD_LOG_CHANNEL_ID": "999222",
            "PI_DISCORD_TOKEN": "pi-test-token",
            "PI_MCP_AUTH_TOKEN": "pi-test-auth",
        }
        cfg = HostConfig.from_env(env, load_env_file=False)
        unified = cfg.get_bot("unified")
        self.assertIsNotNone(unified)
        assert unified is not None
        self.assertTrue(unified.enabled)
        self.assertFalse(cfg.macrion_enabled)  # prod MACRION_DISCORD_* ignored in test mode

        u_env = unified.env_builder(env, 18001)
        self.assertEqual(u_env["PI_TEST_MODE"], "true")
        self.assertEqual(u_env["PI_DISCORD_TOKEN"], "pi-test-token")
        self.assertNotIn("DISCORD_TOKEN", u_env)
        self.assertNotIn("PAK_DISCORD_TOKEN", u_env)
        self.assertNotIn("DATABASE_URL", u_env)
        self.assertNotIn("PI_DATABASE_URL", u_env)
        self.assertNotIn("DISCORD_GUILD_ID", u_env)
        self.assertNotIn("DISCORD_LOG_CHANNEL_ID", u_env)

        # 2. UnifiedConfig in PI_TEST_MODE rejects Render=true, token collision, and non-test DB when ENABLE_PAK=true
        with self.assertRaises(UnifiedConfigError):
            UnifiedConfig.from_env({**env, "RENDER": "true"})
        with self.assertRaises(UnifiedConfigError):
            UnifiedConfig.from_env({**env, "PI_DISCORD_TOKEN": "prod-token-must-not-be-used"})
        with self.assertRaises(UnifiedConfigError):
            UnifiedConfig.from_env(env)  # explicit ENABLE_PAK=true with non-test DATABASE_URL fails closed

        # 3. Default ENABLE_PAK unset with non-test DB disables PAK safely while keeping Pi active
        safe_pi_only = UnifiedConfig.from_env(
            {
                "PI_TEST_MODE": "true",
                "DATABASE_URL": "postgresql://prod-db-must-not-be-used",
                "PI_DISCORD_TOKEN": "pi-test-token",
                "PI_MCP_AUTH_TOKEN": "pi-test-auth",
            }
        )
        self.assertFalse(safe_pi_only.pak_enabled)
        self.assertIsNone(safe_pi_only.database_url)
        self.assertTrue(safe_pi_only.pi_enabled)
        self.assertEqual(safe_pi_only.discord_token, "pi-test-token")

        # 4. Known testing Supabase ref qnrmtfjxblaqrttszuxt + MACRION_TEST_* enables all 3 on one test Gateway
        all_test = UnifiedConfig.from_env(
            {
                "PI_TEST_MODE": "true",
                "PAK_TEST_GUILD_ID": "1509083380506165391",
                "DATABASE_URL": "postgresql://postgres.qnrmtfjxblaqrttszuxt:pw@aws-0-us-west-1.pooler.supabase.com:6543/postgres",
                "MACRION_TEST_GUILD_ID": "1509083380506165391",
                "MACRION_TEST_LOG_CHANNEL_ID": "1509083380506165392",
                "PI_DISCORD_TOKEN": "pi-test-token",
                "PI_MCP_AUTH_TOKEN": "pi-test-auth",
            }
        )
        self.assertTrue(all_test.pak_enabled)
        self.assertEqual(all_test.pak_guild_ids, frozenset({1509083380506165391}))
        self.assertTrue(all_test.macrion_enabled)
        self.assertEqual(all_test.active_macrion_targets[0].guild_id, 1509083380506165391)
        self.assertTrue(all_test.pi_enabled)
        self.assertEqual(all_test.discord_token, "pi-test-token")

    def test_root_dotenv_only_and_token_mixup_rejected(self) -> None:
        from pi.env import load_root_dotenv

        with tempfile.TemporaryDirectory() as tmp:
            root_env = Path(tmp) / ".env"
            root_env.write_text("TEST_ROOT_ONLY_KEY=from-root\nTEST_WIN_KEY=from-file\n", encoding="utf-8")
            with patch.dict(os.environ, {"TEST_WIN_KEY": "from-process"}, clear=True):
                load_root_dotenv(root_env)
                self.assertEqual(os.environ.get("TEST_ROOT_ONLY_KEY"), "from-root")
                self.assertEqual(os.environ.get("TEST_WIN_KEY"), "from-process")

        with self.assertRaises(RuntimeError):
            build_pi_env({"DISCORD_TOKEN": "same-tok", "PI_DISCORD_TOKEN": "same-tok"}, 18001)

        with patch.dict(
            os.environ,
            {"DISCORD_TOKEN": "same-tok", "PI_DISCORD_TOKEN": "same-tok", "PI_MCP_AUTH_TOKEN": "auth"},
            clear=True,
        ):
            with self.assertRaises(RuntimeError):
                PiBridgeConfig.from_env(load_dotenv=False)

    async def test_global_pak_slash_command_reconciliation(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        def make_cmd(
            name: str,
            *,
            cmd_type: discord.AppCommandType = discord.AppCommandType.chat_input,
            guild_id: int | None = None,
            delete_exc: Exception | None = None,
        ) -> SimpleNamespace:
            delete_mock = AsyncMock(side_effect=delete_exc) if delete_exc else AsyncMock()
            return SimpleNamespace(
                id=abs(hash((name, cmd_type, guild_id))) % 100000,
                name=name,
                type=cmd_type,
                guild_id=guild_id,
                delete=delete_mock,
            )

        def make_cfg(*, test_mode: bool = False) -> UnifiedConfig:
            return UnifiedConfig(
                discord_token="tok",
                host="127.0.0.1",
                port=0,
                pak_enabled=True,
                pak_guilds=(
                    PakGuildProfile(guild_id=1001, clan_tag="#CLAN1", clan_name="Clan One"),
                    PakGuildProfile(guild_id=2002, clan_tag="#CLAN2", clan_name="Clan Two"),
                ),
                database_url="postgresql://user:pw@localhost:5432/db",
                coc_email=None,
                coc_password=None,
                coc_tokens=("coc-tok",),
                macrion_enabled=False,
                macrion_targets=(),
                pi_enabled=False,
                test_mode=test_mode,
            )

        # 1. Production: deletes ONLY verified global slash average/roster/weights; preserves foreign, non-slash, guild-scoped
        bot = UnifiedDiscordBot(make_cfg(test_mode=False))
        assert bot.db is not None
        bot.db.connect = AsyncMock()  # type: ignore[method-assign]
        bot.db.close = AsyncMock()  # type: ignore[method-assign]
        bot.tree.copy_global_to = MagicMock()  # type: ignore[method-assign]
        bot.tree.clear_commands = MagicMock()  # type: ignore[method-assign]
        synced_guild_cmds = [make_cmd("weights"), make_cmd("average"), make_cmd("roster")]
        bot.tree.sync = AsyncMock(return_value=synced_guild_cmds)  # type: ignore[method-assign]

        g_avg = make_cmd("average")
        g_roster = make_cmd("roster")
        g_weights = make_cmd("weights")
        g_foreign = make_cmd("ask_pi")
        g_user_ctx = make_cmd("average", cmd_type=discord.AppCommandType.user)
        g_guild_scoped = make_cmd("roster", guild_id=1001)
        bot.tree.fetch_commands = AsyncMock(  # type: ignore[method-assign]
            return_value=[g_avg, g_roster, g_weights, g_foreign, g_user_ctx, g_guild_scoped]
        )

        with self.assertLogs("pi.unified_bot", level="INFO") as logs:
            await bot.setup_hook()

        self.assertEqual(bot.tree.sync.await_count, 2)
        bot.tree.clear_commands.assert_not_called()
        bot.tree.fetch_commands.assert_awaited_once_with()
        g_avg.delete.assert_awaited_once()
        g_roster.delete.assert_awaited_once()
        g_weights.delete.assert_awaited_once()
        g_foreign.delete.assert_not_called()
        g_user_ctx.delete.assert_not_called()
        g_guild_scoped.delete.assert_not_called()
        joined = "\n".join(logs.output)
        self.assertIn("Synced 3 slash commands to PAK guild 1001.", joined)
        self.assertIn("Synced 3 slash commands to PAK guild 2002.", joined)
        self.assertIn("matched=3 deleted=3 remaining=0", joined)
        await bot.close()

        # 2. Production with no stale global matches logs clearly
        bot_clean = UnifiedDiscordBot(make_cfg(test_mode=False))
        assert bot_clean.db is not None
        bot_clean.db.connect = AsyncMock()  # type: ignore[method-assign]
        bot_clean.db.close = AsyncMock()  # type: ignore[method-assign]
        bot_clean.tree.copy_global_to = MagicMock()  # type: ignore[method-assign]
        bot_clean.tree.sync = AsyncMock(return_value=synced_guild_cmds)  # type: ignore[method-assign]
        g_only_foreign = make_cmd("ask_pi")
        bot_clean.tree.fetch_commands = AsyncMock(return_value=[g_only_foreign])  # type: ignore[method-assign]
        with self.assertLogs("pi.unified_bot", level="INFO") as clean_logs:
            await bot_clean.setup_hook()
        g_only_foreign.delete.assert_not_called()
        self.assertIn("no matches", "\n".join(clean_logs.output))
        await bot_clean.close()

        # 3. Test mode: never fetches or deletes global commands
        bot_test = UnifiedDiscordBot(make_cfg(test_mode=True))
        assert bot_test.db is not None
        bot_test.db.connect = AsyncMock()  # type: ignore[method-assign]
        bot_test.db.close = AsyncMock()  # type: ignore[method-assign]
        bot_test.tree.copy_global_to = MagicMock()  # type: ignore[method-assign]
        bot_test.tree.sync = AsyncMock(return_value=synced_guild_cmds)  # type: ignore[method-assign]
        bot_test.tree.fetch_commands = AsyncMock()  # type: ignore[method-assign]
        await bot_test.setup_hook()
        bot_test.tree.fetch_commands.assert_not_called()
        await bot_test.close()

        # 4. Guild sync failure: never fetches or deletes global commands before all guilds succeed
        bot_fail = UnifiedDiscordBot(make_cfg(test_mode=False))
        assert bot_fail.db is not None
        bot_fail.db.connect = AsyncMock()  # type: ignore[method-assign]
        bot_fail.db.close = AsyncMock()  # type: ignore[method-assign]
        bot_fail.tree.copy_global_to = MagicMock()  # type: ignore[method-assign]
        bot_fail.tree.sync = AsyncMock(  # type: ignore[method-assign]
            side_effect=[synced_guild_cmds, discord.HTTPException(MagicMock(status=500), "boom")]
        )
        bot_fail.tree.fetch_commands = AsyncMock()  # type: ignore[method-assign]
        with self.assertRaises(discord.HTTPException):
            await bot_fail.setup_hook()
        bot_fail.tree.fetch_commands.assert_not_called()
        await bot_fail.close()

        # 5. Partial guild registration: only deletes commands verified in ALL configured PAK guilds
        bot_partial = UnifiedDiscordBot(make_cfg(test_mode=False))
        assert bot_partial.db is not None
        bot_partial.db.connect = AsyncMock()  # type: ignore[method-assign]
        bot_partial.db.close = AsyncMock()  # type: ignore[method-assign]
        bot_partial.tree.copy_global_to = MagicMock()  # type: ignore[method-assign]
        bot_partial.tree.sync = AsyncMock(  # type: ignore[method-assign]
            side_effect=[synced_guild_cmds, [make_cmd("weights"), make_cmd("average")]]
        )
        p_avg = make_cmd("average")
        p_roster = make_cmd("roster")
        p_weights = make_cmd("weights")
        bot_partial.tree.fetch_commands = AsyncMock(return_value=[p_avg, p_roster, p_weights])  # type: ignore[method-assign]
        await bot_partial.setup_hook()
        p_avg.delete.assert_awaited_once()
        p_weights.delete.assert_awaited_once()
        p_roster.delete.assert_not_called()
        await bot_partial.close()

        # 6. Discord API failure on fetch_commands or individual delete does not take bot down
        bot_api_err = UnifiedDiscordBot(make_cfg(test_mode=False))
        assert bot_api_err.db is not None
        bot_api_err.db.connect = AsyncMock()  # type: ignore[method-assign]
        bot_api_err.db.close = AsyncMock()  # type: ignore[method-assign]
        bot_api_err.tree.copy_global_to = MagicMock()  # type: ignore[method-assign]
        bot_api_err.tree.sync = AsyncMock(return_value=synced_guild_cmds)  # type: ignore[method-assign]
        bot_api_err.tree.fetch_commands = AsyncMock(  # type: ignore[method-assign]
            side_effect=discord.HTTPException(MagicMock(status=503), "fetch failed")
        )
        with self.assertLogs("pi.unified_bot", level="WARNING") as fetch_err_logs:
            await bot_api_err.setup_hook()
        self.assertIn("failed to fetch global commands", "\n".join(fetch_err_logs.output))
        await bot_api_err.close()

        # Individual delete failure leaves remaining=1 and still deletes others
        bot_del_err = UnifiedDiscordBot(make_cfg(test_mode=False))
        assert bot_del_err.db is not None
        bot_del_err.db.connect = AsyncMock()  # type: ignore[method-assign]
        bot_del_err.db.close = AsyncMock()  # type: ignore[method-assign]
        bot_del_err.tree.copy_global_to = MagicMock()  # type: ignore[method-assign]
        bot_del_err.tree.sync = AsyncMock(return_value=synced_guild_cmds)  # type: ignore[method-assign]
        d_avg = make_cmd("average", delete_exc=discord.HTTPException(MagicMock(status=500), "del failed"))
        d_roster = make_cmd("roster")
        bot_del_err.tree.fetch_commands = AsyncMock(return_value=[d_avg, d_roster])  # type: ignore[method-assign]
        with self.assertLogs("pi.unified_bot", level="INFO") as del_err_logs:
            await bot_del_err.setup_hook()
        d_roster.delete.assert_awaited_once()
        self.assertIn("matched=2 deleted=1 remaining=1", "\n".join(del_err_logs.output))
        await bot_del_err.close()


if __name__ == "__main__":
    unittest.main()
