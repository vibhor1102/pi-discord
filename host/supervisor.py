from __future__ import annotations

import asyncio
from collections import deque
import logging
import sys
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.request

from .config import BotSpec, HostConfig

LOGGER = logging.getLogger(__name__)


class BotProcessSupervisor:
    """Supervises one bot subprocess with isolated env and bounded restarts."""

    def __init__(
        self,
        spec: BotSpec,
        host_config: HostConfig,
        *,
        base_env: Mapping[str, str],
        python_executable: str = sys.executable,
        command_override: tuple[str, ...] | None = None,
    ) -> None:
        self.spec = spec
        self.host_config = host_config
        self.base_env = base_env
        self.python_executable = python_executable
        self.command_override = command_override

        self.state: str = "disabled" if not spec.enabled else "stopped"
        self.pid: int | None = None
        self.last_exit_code: int | None = None
        self.total_restarts: int = 0
        self._restart_timestamps: deque[float] = deque()
        self._process: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    def start(self) -> asyncio.Task[None] | None:
        if not self.spec.enabled:
            self.state = "disabled"
            return None
        if self._task is not None and not self._task.done():
            return self._task
        self._stopping = False
        self._task = asyncio.create_task(self._run_loop(), name=f"supervisor-{self.spec.name}")
        return self._task

    async def stop(self) -> None:
        self._stopping = True
        proc = self._process
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=self.host_config.shutdown_timeout_seconds)
            except asyncio.TimeoutError:
                LOGGER.warning("Bot %s did not exit in time; killing.", self.spec.name)
                proc.kill()
                await proc.wait()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._process = None
        self.pid = None
        self.state = "disabled" if not self.spec.enabled else "stopped"

    def status_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.spec.enabled,
            "state": self.state,
            "pid": self.pid,
            "total_restarts": self.total_restarts,
            "last_exit_code": self.last_exit_code,
            "internal_port": self.spec.internal_port if self.spec.enabled else None,
        }

    def _build_command(self) -> tuple[str, ...]:
        if self.command_override is not None:
            return self.command_override
        if self.spec.command is not None:
            return self.spec.command
        return (self.python_executable, "-m", self.spec.module)

    @staticmethod
    def _probe_http_ok(url: str) -> bool:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                return int(resp.status) == 200
        except (urllib.error.URLError, OSError, ValueError):
            return False

    async def _wait_for_ready_url(self, url: str) -> bool:
        while not self._stopping:
            if await asyncio.to_thread(self._probe_http_ok, url):
                return True
            try:
                await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                return False
        return False

    def _prune_restart_window(self, now: float) -> None:
        cutoff = now - self.host_config.restart_window_seconds
        while self._restart_timestamps and self._restart_timestamps[0] < cutoff:
            self._restart_timestamps.popleft()

    async def _run_loop(self) -> None:
        while not self._stopping:
            self.state = "starting"
            if self.spec.ready_url:
                ready = await self._wait_for_ready_url(self.spec.ready_url)
                if not ready or self._stopping:
                    self.state = "stopped"
                    return
            cmd = self._build_command()
            env = self.spec.env_builder(self.base_env, self.spec.internal_port)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(self.spec.working_dir),
                    env=env,
                )
            except Exception:
                LOGGER.exception("Failed to spawn bot %s.", self.spec.name)
                self.state = "failed"
                return

            self._process = proc
            self.pid = proc.pid
            self.state = "running"
            LOGGER.info("Started bot %s (pid=%s, port=%s).", self.spec.name, proc.pid, self.spec.internal_port)

            returncode = await proc.wait()
            self._process = None
            self.pid = None
            self.last_exit_code = returncode

            if self._stopping:
                self.state = "stopped"
                return

            now = time.monotonic()
            self._prune_restart_window(now)
            if len(self._restart_timestamps) >= self.host_config.max_restarts:
                LOGGER.error(
                    "Bot %s exited (code=%s) and reached restart limit (%d in %.0fs); stopping restarts.",
                    self.spec.name,
                    returncode,
                    self.host_config.max_restarts,
                    self.host_config.restart_window_seconds,
                )
                self.state = "failed"
                return

            self._restart_timestamps.append(now)
            self.total_restarts += 1
            attempt = len(self._restart_timestamps) - 1
            delay = min(
                self.host_config.max_backoff_seconds,
                self.host_config.initial_backoff_seconds * (2**attempt),
            )
            LOGGER.warning(
                "Bot %s exited (code=%s); restarting in %.1fs (restart %d/%d in window).",
                self.spec.name,
                returncode,
                delay,
                len(self._restart_timestamps),
                self.host_config.max_restarts,
            )
            self.state = "backing_off"
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                self.state = "stopped"
                return
