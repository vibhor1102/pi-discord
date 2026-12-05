from __future__ import annotations

import asyncio
import logging
import math
from typing import Any

import discord
from aiohttp import web
from discord.ext import commands

from .coc_service import CocService
from .commands.average import build_average_command
from .commands.roster import build_roster_command
from .commands.weights import build_weights_command
from .config import AppConfig
from .database import Database
from .fwastats import FwaStatsClient
from .roster_watcher import RosterWatcherService

LOGGER = logging.getLogger(__name__)


class PakOriginalsBot(commands.Bot):
    """Discord bot for The Originals clan."""

    def __init__(self, config: AppConfig, db: Database | None = None) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.config = config
        self.db = db if db is not None else Database(None)
        self.fwastats = FwaStatsClient()
        self.coc_service = CocService(config)
        self.roster_watcher = RosterWatcherService(
            self.db,
            self.coc_service,
            self._send_roster_alert,
            interval_seconds=config.roster_watch_interval_seconds,
        )
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._startup_tasks_scheduled = False

    async def setup_hook(self) -> None:
        self.tree.add_command(build_weights_command())
        self.tree.add_command(build_average_command())
        self.tree.add_command(build_roster_command())

        if self.config.discord_guild_id is not None:
            guild = discord.Object(id=self.config.discord_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            LOGGER.info("Synced %d command(s) to guild %s.", len(synced), self.config.discord_guild_id)
        else:
            synced = await self.tree.sync()
            LOGGER.info("Synced %d global command(s).", len(synced))

    async def on_ready(self) -> None:
        if self.user is not None:
            LOGGER.info("Logged in as %s (%s).", self.user, self.user.id)
        if not self._startup_tasks_scheduled:
            self._startup_tasks_scheduled = True
            if self.coc_service.configured and self.db.connected:
                task = asyncio.create_task(self.roster_watcher.run_forever())
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

    async def _send_roster_alert(self, channel_id: int, message: str) -> None:
        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except discord.DiscordException:
                LOGGER.warning("Could not resolve alert channel %s.", channel_id)
                return
        if isinstance(channel, discord.abc.Messageable):
            await channel.send(content=message, allowed_mentions=discord.AllowedMentions.none())

    async def close(self) -> None:
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        await self.coc_service.close()
        await self.fwastats.close()
        await super().close()


def create_web_app(bot: PakOriginalsBot) -> web.Application:
    """Create the HTTP app used by Render health checks and UptimeRobot."""
    app = web.Application()

    async def index(_request: web.Request) -> web.Response:
        return web.Response(text="PAK-Originals bot is awake.")

    async def health(_request: web.Request) -> web.Response:
        latency = bot.latency
        latency_ms = round(latency * 1000) if latency is not None and math.isfinite(latency) else None
        return web.json_response(
            {
                "status": "ok",
                "discord_ready": bot.is_ready(),
                "database_connected": bot.db.connected,
                "coc_configured": bot.coc_service.configured,
                "latency_ms": latency_ms,
            }
        )

    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    return app


async def start_web_server(bot: PakOriginalsBot, port: int) -> web.AppRunner:
    runner = web.AppRunner(create_web_app(bot))
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    LOGGER.info("Health server listening on port %d.", port)
    return runner


async def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = AppConfig.from_env()
    db = Database(config.database_url)
    await db.connect()
    bot = PakOriginalsBot(config, db=db)
    runner = await start_web_server(bot, config.port)
    try:
        await bot.start(config.discord_token)
    finally:
        await bot.close()
        await db.close()
        await runner.cleanup()


def main() -> None:
    asyncio.run(run())
