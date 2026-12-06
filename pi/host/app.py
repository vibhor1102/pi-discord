from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping

import aiohttp
from aiohttp import web

from .config import HostConfig
from .supervisor import BotProcessSupervisor

LOGGER = logging.getLogger(__name__)

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)


def _filtered_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in HOP_BY_HOP_HEADERS}


class HostManager:
    """Coordinates bot subprocesses and the single-PORT HTTP router."""

    def __init__(
        self,
        config: HostConfig,
        *,
        base_env: Mapping[str, str],
        supervisors: dict[str, BotProcessSupervisor] | None = None,
    ) -> None:
        self.config = config
        self.base_env = base_env
        if supervisors is not None:
            self.supervisors = supervisors
        else:
            self.supervisors = {
                spec.name: BotProcessSupervisor(spec, config, base_env=base_env)
                for spec in config.bots
            }
        self.client_session: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        if self.client_session is None or self.client_session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self.client_session = aiohttp.ClientSession(timeout=timeout)
        for sup in self.supervisors.values():
            sup.start()

    async def close(self) -> None:
        await asyncio.gather(*(sup.stop() for sup in self.supervisors.values()), return_exceptions=True)
        if self.client_session is not None and not self.client_session.closed:
            await self.client_session.close()

    def _bot_url(self, name: str, path: str) -> str | None:
        sup = self.supervisors.get(name)
        if sup is None or not sup.spec.enabled:
            return None
        return f"http://127.0.0.1:{sup.spec.internal_port}{path}"

    async def _proxy_request(
        self,
        request: web.Request,
        target_url: str,
        *,
        unavailable_status: int = 503,
        unavailable_body: dict[str, Any] | None = None,
    ) -> web.StreamResponse:
        assert self.client_session is not None
        body = await request.read()
        headers = _filtered_headers(request.headers)
        try:
            async with self.client_session.request(
                request.method,
                target_url,
                params=request.query,
                headers=headers,
                data=body if body else None,
            ) as upstream:
                resp_headers = _filtered_headers(upstream.headers)
                content_type = upstream.headers.get("Content-Type", "")
                if content_type.lower().startswith("text/event-stream"):
                    stream_resp = web.StreamResponse(status=upstream.status, headers=resp_headers)
                    await stream_resp.prepare(request)
                    async for chunk in upstream.content.iter_any():
                        await stream_resp.write(chunk)
                    await stream_resp.write_eof()
                    return stream_resp

                payload = await upstream.read()
                return web.Response(status=upstream.status, headers=resp_headers, body=payload)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return web.json_response(
                unavailable_body or {"error": "upstream_unavailable"},
                status=unavailable_status,
            )

    def create_web_app(self) -> web.Application:
        app = web.Application(client_max_size=1024 * 1024)

        async def handle_index(request: web.Request) -> web.StreamResponse:
            unified_sup = self.supervisors.get("unified")
            if unified_sup is None or not unified_sup.spec.enabled:
                return web.Response(text="Pi host is awake (unified bot disabled).")
            url = self._bot_url("unified", "/")
            assert url is not None
            return await self._proxy_request(
                request,
                url,
                unavailable_status=503,
                unavailable_body={"status": "starting", "bot": "unified"},
            )

        async def handle_health(_request: web.Request) -> web.Response:
            payload: dict[str, Any] = {
                "status": "ok",
                "host": "ok",
                "bots": {name: sup.status_dict() for name, sup in self.supervisors.items()},
            }
            unified_sup = self.supervisors.get("unified")
            if unified_sup is not None and unified_sup.spec.enabled and self.client_session is not None:
                url = self._bot_url("unified", "/health")
                if url is not None:
                    try:
                        async with self.client_session.get(
                            url, timeout=aiohttp.ClientTimeout(total=1.5)
                        ) as resp:
                            if resp.status == 200:
                                u_health = await resp.json()
                                if isinstance(u_health, dict):
                                    for key in (
                                        "status",
                                        "bot_ready",
                                        "bot_user_id",
                                        "database_connected",
                                        "coc_configured",
                                        "latency_ms",
                                        "pak_enabled",
                                        "macrion_enabled",
                                        "macrion_connected",
                                        "pi_enabled",
                                        "pi_store_connected",
                                        "uptime_seconds",
                                    ):
                                        if key in u_health:
                                            payload[key] = u_health[key]
                                    if "bot_ready" in u_health:
                                        payload["discord_ready"] = u_health["bot_ready"]
                    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                        payload["discord_ready"] = False
            return web.json_response(payload)

        async def handle_macrion_healthz(request: web.Request) -> web.StreamResponse:
            unified_sup = self.supervisors.get("unified")
            if not self.config.macrion_enabled or unified_sup is None or not unified_sup.spec.enabled:
                return web.json_response({"status": "disabled"}, status=503)
            url = self._bot_url("unified", "/healthz")
            assert url is not None
            return await self._proxy_request(
                request,
                url,
                unavailable_status=503,
                unavailable_body={"status": "starting"},
            )

        async def handle_pi_proxy(request: web.Request) -> web.StreamResponse:
            pi_tunnel_sup = self.supervisors.get("pi-tunnel")
            if pi_tunnel_sup is not None and pi_tunnel_sup.spec.enabled:
                return web.json_response({"error": "not_found"}, status=404)
            subpath = request.match_info["subpath"]
            pi_sup = self.supervisors.get("pi")
            if pi_sup is not None and pi_sup.spec.enabled:
                url = self._bot_url("pi", f"/{subpath}")
            else:
                unified_sup = self.supervisors.get("unified")
                if not self.config.pi_enabled or unified_sup is None or not unified_sup.spec.enabled:
                    return web.json_response({"error": "pi_bridge_disabled"}, status=503)
                upstream_path = "/pi-health" if subpath == "health" else f"/{subpath}"
                url = self._bot_url("unified", upstream_path)
            assert url is not None
            return await self._proxy_request(
                request,
                url,
                unavailable_status=503,
                unavailable_body={"error": "pi_bridge_unavailable"},
            )

        app.router.add_get("/", handle_index)
        app.router.add_get("/health", handle_health)
        app.router.add_get("/healthz", handle_macrion_healthz)
        app.router.add_get("/macrion/healthz", handle_macrion_healthz)
        app.router.add_get("/pi-mcp/{subpath:mcp|health}", handle_pi_proxy)
        app.router.add_post("/pi-mcp/{subpath:mcp}", handle_pi_proxy)
        return app
