from __future__ import annotations

from pathlib import Path
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pi.pak import settings
from pi.pak.coc_service import CocConfigurationError, CocService
from pi.pak.config import AppConfig, load_dotenv
from pi.pak.main import PakOriginalsBot, create_web_app


class ConfigSettingsTests(unittest.TestCase):
    def test_non_secret_env_vars_do_not_override_code_settings(self) -> None:
        env = {
            "DISCORD_TOKEN": "test-token",
            "DATABASE_URL": "postgresql://user:pass@localhost:5432/db",
            "COC_EMAIL": "dev@example.com",
            "COC_PASSWORD": "secret",
            "PORT": "4567",
            # Legacy / non-secret env vars that must be ignored
            "BOT_RUNTIME": "production",
            "DISCORD_GUILD_ID": "999999999999999999",
            "COC_KEY_NAME": "EnvOverrideName",
            "COC_KEY_COUNT": "9",
            "COC_KEY_SCOPES": "clash",
            "COC_THROTTLE_LIMIT": "99",
            "ROSTER_WATCH_INTERVAL_SECONDS": "999",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = AppConfig.from_env()

        self.assertEqual(cfg.discord_token, "test-token")
        self.assertEqual(cfg.database_url, "postgresql://user:pass@localhost:5432/db")
        self.assertEqual(cfg.coc_email, "dev@example.com")
        self.assertEqual(cfg.coc_password, "secret")
        self.assertEqual(cfg.port, 4567)

        self.assertEqual(cfg.discord_guild_id, settings.DISCORD_GUILD_ID)
        self.assertEqual(cfg.coc_key_names, settings.COC_KEY_NAME)
        self.assertEqual(cfg.coc_key_count, settings.COC_KEY_COUNT)
        self.assertEqual(cfg.coc_throttle_limit, settings.COC_THROTTLE_LIMIT)
        self.assertEqual(cfg.roster_watch_interval_seconds, settings.ROSTER_WATCH_INTERVAL_SECONDS)

    def test_entrypoint_wires_config_and_web_app(self) -> None:
        with patch.dict(os.environ, {"DISCORD_TOKEN": "test-token"}, clear=True):
            cfg = AppConfig.from_env()
        self.assertEqual(cfg.port, settings.DEFAULT_PORT)
        bot = PakOriginalsBot(cfg)
        self.assertEqual(bot.roster_watcher.interval_seconds, settings.ROSTER_WATCH_INTERVAL_SECONDS)
        app = create_web_app(bot)
        self.assertIsNotNone(app)

    def test_local_settings_override_supports_guild_id_and_poll_interval(self) -> None:
        fake_local = SimpleNamespace(
            DISCORD_GUILD_ID=123456789012345678,
            ROSTER_WATCH_INTERVAL_SECONDS=15,
        )
        orig_guild = settings.DISCORD_GUILD_ID
        orig_interval = settings.ROSTER_WATCH_INTERVAL_SECONDS
        try:
            with patch("pi.pak.local_settings", fake_local, create=True):
                settings._apply_local_overrides()
                self.assertEqual(settings.DISCORD_GUILD_ID, 123456789012345678)
                self.assertEqual(settings.ROSTER_WATCH_INTERVAL_SECONDS, 15)
        finally:
            settings.DISCORD_GUILD_ID = orig_guild
            settings.ROSTER_WATCH_INTERVAL_SECONDS = orig_interval
            settings._apply_local_overrides()

    def test_local_settings_coc_key_name_override_and_fail_closed(self) -> None:
        orig_guild = settings.DISCORD_GUILD_ID
        orig_interval = settings.ROSTER_WATCH_INTERVAL_SECONDS
        orig_key = settings.COC_KEY_NAME
        orig_active = settings._LOCAL_OVERRIDES_ACTIVE
        try:
            fake_local = SimpleNamespace(
                DISCORD_GUILD_ID=1509083380506165391,
                COC_KEY_NAME="PAK FWA Bot Local - Testing Time",
            )
            with patch("pi.pak.local_settings", fake_local, create=True):
                settings._apply_local_overrides()
                self.assertEqual(settings.COC_KEY_NAME, "PAK FWA Bot Local - Testing Time")
                self.assertTrue(settings._LOCAL_OVERRIDES_ACTIVE)

            with patch.dict(os.environ, {"RENDER": "true"}, clear=False):
                settings.DISCORD_GUILD_ID = None
                settings.COC_KEY_NAME = settings.DEFAULT_COC_KEY_NAME
                with patch("pi.pak.local_settings", fake_local, create=True):
                    settings._apply_local_overrides()
                    self.assertIsNone(settings.DISCORD_GUILD_ID)
                    self.assertEqual(settings.COC_KEY_NAME, settings.DEFAULT_COC_KEY_NAME)
                    self.assertFalse(settings._LOCAL_OVERRIDES_ACTIVE)

            # Empty COC_KEY_NAME fails closed
            bad_local = SimpleNamespace(COC_KEY_NAME="   ")
            with patch("pi.pak.local_settings", bad_local, create=True):
                with self.assertRaises(RuntimeError):
                    settings._apply_local_overrides()

            # Default/production COC_KEY_NAME with email+password in local override mode fails closed
            default_local = SimpleNamespace(DISCORD_GUILD_ID=1509083380506165391)
            with patch("pi.pak.local_settings", default_local, create=True):
                settings.COC_KEY_NAME = settings.DEFAULT_COC_KEY_NAME
                settings._apply_local_overrides()
                cfg = AppConfig(
                    discord_token="test-token",
                    coc_email="dev@example.com",
                    coc_password="secret",
                    coc_key_names=settings.COC_KEY_NAME,
                )
                svc = CocService(cfg)
                import asyncio
                with self.assertRaises(CocConfigurationError):
                    asyncio.run(svc.get_client())
        finally:
            settings.DISCORD_GUILD_ID = orig_guild
            settings.ROSTER_WATCH_INTERVAL_SECONDS = orig_interval
            settings.COC_KEY_NAME = orig_key
            settings._LOCAL_OVERRIDES_ACTIVE = orig_active

    def test_env_example_matches_config_keys_and_core_startup(self) -> None:
        example_path = Path(__file__).resolve().parents[2] / ".env.example"
        with patch.dict(os.environ, {}, clear=True):
            load_dotenv(example_path)
            self.assertEqual(os.environ.get("DISCORD_TOKEN"), "")
            self.assertEqual(os.environ.get("DATABASE_URL"), "")
            self.assertEqual(os.environ.get("COC_TOKENS"), "")
            os.environ["DISCORD_TOKEN"] = "test-token"
            cfg = AppConfig.from_env()
            self.assertEqual(cfg.discord_token, "test-token")
            self.assertIsNone(cfg.database_url)
            self.assertEqual(cfg.coc_tokens, ())


if __name__ == "__main__":
    unittest.main()
