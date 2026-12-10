from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hmac
import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable
import uuid

from aiohttp import web

from .attachments import McpToolResult
from .config import PiBridgeConfig
from .storage import (
    BridgeStore,
    SubscriptionRecord,
    canonical_json,
    compute_subscription_id,
    utc_now,
)
from .webhook import CallbackEndpointError, WebhookDeliveryClient, validate_whsec_secret

LOGGER = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MCP_2_0_VERSION = "2026-07-28"

ToolHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool = True
    destructive: bool = False


class ToolPermissionError(Exception):
    """Raised when a tool call violates allowlists or disabled write/admin gates."""


class McpJsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def load_event_catalog(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    events = raw.get("events")
    if not isinstance(events, list):
        raise RuntimeError(f"Invalid event config at {path}: 'events' must be a list.")
    return [item for item in events if isinstance(item, dict) and isinstance(item.get("name"), str)]


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> web.Response:
    return web.json_response({"jsonrpc": "2.0", "id": req_id, "result": result})


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    *,
    data: dict[str, Any] | None = None,
    status: int = 200,
) -> web.Response:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return web.json_response({"jsonrpc": "2.0", "id": req_id, "error": err}, status=status)


class PiMcpServer:
    """Authenticated Streamable HTTP MCP server with OpenAI MCP Events support."""

    def __init__(
        self,
        config: PiBridgeConfig,
        store: BridgeStore,
        webhook_client: WebhookDeliveryClient,
        *,
        discord_ready_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.webhook_client = webhook_client
        self._discord_ready_fn = discord_ready_fn or (lambda: False)
        self._tools: dict[str, tuple[ToolDefinition, ToolHandler]] = {}
        self._event_catalog = load_event_catalog(config.event_config_path)
        self._events_by_name = {item["name"]: item for item in self._event_catalog}

    def register_tool(self, definition: ToolDefinition, handler: ToolHandler) -> None:
        self._tools[definition.name] = (definition, handler)

    def _authenticate(self, request: web.Request) -> str | None:
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        token = auth[7:].strip()
        if not token or not hmac.compare_digest(token, self.config.mcp_auth_token):
            return None
        return "pi-owner"

    def _capabilities(self) -> dict[str, Any]:
        # T3 #41158 bridge: advertise both capabilities.events and the SEP-3415 extension key.
        return {
            "tools": {},
            "events": {},
            "extensions": {
                "io.modelcontextprotocol/events": {},
            },
        }

    async def handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "bridge": "pi_bridge",
                "discord_ready": bool(self._discord_ready_fn()),
                "writes_enabled": self.config.writes_enabled,
                "admin_enabled": self.config.admin_enabled,
            }
        )

    async def handle_mcp_get(self, request: web.Request) -> web.Response:
        if self._authenticate(request) is None:
            return web.json_response(
                {"error": "Unauthorized"},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return web.json_response(
            {
                "name": "pi-discord-bridge",
                "transport": "streamable-http",
                "eventsSupported": True,
            }
        )

    async def handle_mcp_post(self, request: web.Request) -> web.Response:
        principal = self._authenticate(request)
        if principal is None:
            return web.json_response(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Unauthorized"}},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        try:
            payload = await request.json()
        except Exception:
            return _jsonrpc_error(None, -32700, "Parse error", status=400)

        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, -32600, "Invalid Request", status=400)

        method = payload.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(payload.get("id"), -32600, "Invalid Request", status=400)

        # JSON-RPC notifications have no "id"
        if "id" not in payload:
            return web.Response(status=202)

        req_id = payload["id"]
        params = payload.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")

        try:
            result = await self._dispatch_method(
                method=method,
                params=params,
                principal=principal,
                mcp_name_header=request.headers.get("Mcp-Name"),
            )
        except McpJsonRpcError as exc:
            return _jsonrpc_error(req_id, exc.code, exc.message, data=exc.data)
        except Exception as exc:
            LOGGER.exception("Unhandled error in MCP method %s", method)
            return _jsonrpc_error(req_id, -32603, f"Internal error: {exc}")

        return _jsonrpc_result(req_id, result)

    async def _dispatch_method(
        self,
        *,
        method: str,
        params: dict[str, Any],
        principal: str,
        mcp_name_header: str | None,
    ) -> dict[str, Any]:
        if method == "initialize":
            requested_version = params.get("protocolVersion")
            version = (
                requested_version
                if isinstance(requested_version, str) and requested_version in SUPPORTED_PROTOCOL_VERSIONS
                else SUPPORTED_PROTOCOL_VERSIONS[0]
            )
            return {
                "protocolVersion": version,
                "capabilities": self._capabilities(),
                "serverInfo": {"name": "pi-discord-bridge", "version": "0.1.0"},
            }

        if method == "server/discover":
            return {
                "resultType": "complete",
                "supportedVersions": [MCP_2_0_VERSION],
                "capabilities": self._capabilities(),
                "serverInfo": {"name": "pi-discord-bridge", "version": "0.1.0"},
            }

        if method == "ping":
            return {}

        if method == "tools/list":
            tools = [
                {
                    "name": defn.name,
                    "description": defn.description,
                    "inputSchema": defn.input_schema,
                    "annotations": {
                        "readOnlyHint": defn.read_only,
                        "destructiveHint": defn.destructive,
                    },
                }
                for defn, _ in self._tools.values()
            ]
            return {"tools": tools}

        if method == "tools/call":
            return await self._handle_tool_call(params)

        if method == "events/list":
            return self._handle_events_list(params)

        if method == "events/subscribe":
            return await self._handle_events_subscribe(params, principal, mcp_name_header)

        if method == "events/unsubscribe":
            return await self._handle_events_unsubscribe(params, principal, mcp_name_header)

        raise McpJsonRpcError(-32601, f"Method not found: {method}")

    async def _handle_tool_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or name not in self._tools:
            raise McpJsonRpcError(-32602, f"Unknown tool: {name!r}")
        if not isinstance(arguments, dict):
            raise McpJsonRpcError(-32602, "Tool arguments must be an object.")

        _, handler = self._tools[name]
        try:
            payload = await handler(arguments)
        except ToolPermissionError as exc:
            return {
                "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                "isError": True,
            }
        except ValueError as exc:
            return {
                "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                "isError": True,
            }

        if isinstance(payload, McpToolResult):
            return {
                "content": payload.content,
                "isError": False,
            }

        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": False,
        }

    def _handle_events_list(self, params: dict[str, Any]) -> dict[str, Any]:
        cursor_raw = params.get("cursor")
        offset = 0
        if cursor_raw is not None:
            try:
                offset = int(cursor_raw)
                if offset < 0:
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise McpJsonRpcError(-32602, "Invalid cursor.") from exc
        page_size = 50
        page = self._event_catalog[offset : offset + page_size]
        next_offset = offset + page_size
        result: dict[str, Any] = {"events": page}
        if next_offset < len(self._event_catalog):
            result["nextCursor"] = str(next_offset)
        return result

    def _validate_event_arguments(self, event_name: str, arguments: Any) -> dict[str, Any]:
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise McpJsonRpcError(-32602, "Subscription arguments must be an object.")
        defn = self._events_by_name.get(event_name)
        if defn is None:
            raise McpJsonRpcError(-32602, f"Unknown event: {event_name!r}")

        schema = defn.get("inputSchema") or {}
        props = schema.get("properties") or {}
        if schema.get("additionalProperties") is False:
            unknown = set(arguments.keys()) - set(props.keys())
            if unknown:
                raise McpJsonRpcError(-32602, f"Unsupported filter argument(s): {sorted(unknown)}")

        for key in schema.get("required") or []:
            if key not in arguments:
                raise McpJsonRpcError(-32602, f"Missing required filter argument: {key}")

        # Enforce allowlists on guild_id / channel_id filters when configured
        if "guild_id" in arguments:
            raw_gid = arguments["guild_id"]
            if not isinstance(raw_gid, str) or not raw_gid.isdigit():
                raise McpJsonRpcError(-32602, "guild_id must be a numeric string.")
            if self.config.allowed_guild_ids and int(raw_gid) not in self.config.allowed_guild_ids:
                raise McpJsonRpcError(-32003, "Requested guild_id is outside bridge allowlist.")

        if "channel_id" in arguments:
            raw_cid = arguments["channel_id"]
            if not isinstance(raw_cid, str) or not raw_cid.isdigit():
                raise McpJsonRpcError(-32602, "channel_id must be a numeric string.")
            if self.config.allowed_channel_ids and int(raw_cid) not in self.config.allowed_channel_ids:
                raise McpJsonRpcError(-32003, "Requested channel_id is outside bridge allowlist.")

        if "trigger_type" in arguments:
            if arguments["trigger_type"] not in {"mention", "reply", "question", "owner_dm"}:
                raise McpJsonRpcError(-32602, "trigger_type must be one of mention, reply, question, owner_dm.")

        if "include_owner_dm" in arguments and not isinstance(arguments["include_owner_dm"], bool):
            raise McpJsonRpcError(-32602, "include_owner_dm must be a boolean.")

        return arguments

    @staticmethod
    def _check_mcp_name_header(mcp_name_header: str | None, event_name: str) -> None:
        # Per T3 #41158: accept omitted Mcp-Name header, reject mismatched header.
        if mcp_name_header is not None and mcp_name_header != event_name:
            raise McpJsonRpcError(-32602, "Mcp-Name header does not match params.name.")

    async def _handle_events_subscribe(
        self,
        params: dict[str, Any],
        principal: str,
        mcp_name_header: str | None,
    ) -> dict[str, Any]:
        event_name = params.get("name")
        if not isinstance(event_name, str) or not event_name:
            raise McpJsonRpcError(-32602, "params.name must be a non-empty string.")
        self._check_mcp_name_header(mcp_name_header, event_name)

        arguments = self._validate_event_arguments(event_name, params.get("arguments"))

        delivery = params.get("delivery")
        if not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
            raise McpJsonRpcError(-32602, "delivery.mode must be 'webhook'.")

        callback_url = delivery.get("url")
        secret = delivery.get("secret")
        if not isinstance(callback_url, str) or not isinstance(secret, str):
            raise McpJsonRpcError(-32602, "delivery.url and delivery.secret are required.")

        try:
            validate_whsec_secret(secret)
        except ValueError as exc:
            raise McpJsonRpcError(-32602, str(exc)) from exc

        sub_id = compute_subscription_id(principal, callback_url, event_name, arguments)
        now = utc_now()

        if not await self.store.is_callback_verified(principal, callback_url, now=now):
            try:
                await self.webhook_client.verify_callback(
                    subscription_id=sub_id,
                    callback_url=callback_url,
                    secret=secret,
                )
            except CallbackEndpointError as exc:
                raise McpJsonRpcError(
                    -32015,
                    exc.message,
                    data={"reason": exc.reason},
                ) from exc
            await self.store.mark_callback_verified(
                principal,
                callback_url,
                now + timedelta(seconds=self.config.verification_cache_ttl_seconds),
            )

        volatile_cap = (
            self.config.volatile_max_subscription_ttl_ms
            if self.config.database_url is None
            else None
        )
        expires_at: datetime | None
        if "ttlMs" in params and params["ttlMs"] is None:
            if volatile_cap is not None:
                granted_ms = max(self.config.min_subscription_ttl_ms, volatile_cap)
                expires_at = now + timedelta(milliseconds=granted_ms)
            else:
                expires_at = None
        else:
            raw_ttl = params.get("ttlMs", self.config.default_subscription_ttl_ms)
            if not isinstance(raw_ttl, int) or raw_ttl <= 0:
                raise McpJsonRpcError(-32602, "ttlMs must be a positive integer or null.")
            max_allowed_ms = (
                min(self.config.max_subscription_ttl_ms, volatile_cap)
                if volatile_cap is not None
                else self.config.max_subscription_ttl_ms
            )
            granted_ms = max(
                self.config.min_subscription_ttl_ms,
                min(raw_ttl, max_allowed_ms),
            )
            expires_at = now + timedelta(milliseconds=granted_ms)

        existing = await self.store.get_subscription(sub_id)
        previous_secret: str | None = None
        previous_secret_expires_at: datetime | None = None
        if (
            existing is not None
            and existing.signing_secret != secret
            and self.config.secret_rotation_grace_seconds > 0
        ):
            previous_secret = existing.signing_secret
            previous_secret_expires_at = now + timedelta(
                seconds=self.config.secret_rotation_grace_seconds
            )

        record = SubscriptionRecord(
            id=sub_id,
            principal=principal,
            event_name=event_name,
            arguments=arguments,
            arguments_json=canonical_json(arguments),
            callback_url=callback_url,
            signing_secret=secret,
            previous_secret=previous_secret,
            previous_secret_expires_at=previous_secret_expires_at,
            expires_at=expires_at,
        )
        await self.store.upsert_subscription(record)

        return {
            "id": sub_id,
            "refreshBefore": _iso_utc(expires_at),
            "cursor": None,
            "truncated": False,
        }

    async def _handle_events_unsubscribe(
        self,
        params: dict[str, Any],
        principal: str,
        mcp_name_header: str | None,
    ) -> dict[str, Any]:
        event_name = params.get("name")
        if not isinstance(event_name, str) or not event_name:
            raise McpJsonRpcError(-32602, "params.name must be a non-empty string.")
        self._check_mcp_name_header(mcp_name_header, event_name)

        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise McpJsonRpcError(-32602, "params.arguments must be an object.")

        delivery = params.get("delivery")
        if not isinstance(delivery, dict) or not isinstance(delivery.get("url"), str):
            raise McpJsonRpcError(-32602, "params.delivery.url is required.")

        await self.store.delete_subscription(
            principal=principal,
            event_name=event_name,
            arguments_json=canonical_json(arguments),
            callback_url=delivery["url"],
        )
        return {}

    async def dispatch_event(
        self,
        *,
        event_name: str,
        data: dict[str, Any],
        guild_id: str | None,
        channel_id: str,
        author_id: str,
        trigger_type: str,
        is_dm: bool,
    ) -> int:
        """Deliver matching Discord event to all active subscribed webhooks."""
        is_owner = author_id in {str(owner_id) for owner_id in self.config.owner_user_ids}
        if not is_owner and await self.store.is_muted(author_id, guild_id=guild_id, channel_id=channel_id):
            LOGGER.debug("Skipping muted sender %s in channel %s", author_id, channel_id)
            return 0

        if not await self.store.check_and_record_rate_limit(f"sender:{author_id}"):
            LOGGER.debug("Skipping rate-limited sender %s", author_id)
            return 0

        allowed_dispatch, suppress_reason = await self.store.check_and_record_dispatch(
            author_id,
            channel_id,
            is_dm=is_dm,
            bypass_sender_cooldown=is_owner,
        )
        if not allowed_dispatch:
            LOGGER.debug("Debounced/throttled event (%s) for sender %s in channel %s", suppress_reason, author_id, channel_id)
            return 0

        subs = await self.store.list_active_subscriptions(event_name)
        if not subs:
            return 0

        event_id = f"evt_{uuid.uuid4().hex}"
        event_payload = {
            "eventId": event_id,
            "name": event_name,
            "timestamp": _iso_utc(utc_now()),
            "data": data,
            "cursor": None,
        }

        delivered = 0
        for sub in subs:
            if not self._matches_subscription(
                sub.arguments,
                guild_id=guild_id,
                channel_id=channel_id,
                trigger_type=trigger_type,
                is_dm=is_dm,
            ):
                continue
            try:
                res = await self.webhook_client.deliver_event(
                    subscription_id=sub.id,
                    callback_url=sub.callback_url,
                    signing_secret=sub.signing_secret,
                    event=event_payload,
                    previous_secret=sub.previous_secret,
                    previous_secret_expires_at=sub.previous_secret_expires_at,
                )
                if res.accepted:
                    delivered += 1
                else:
                    LOGGER.warning(
                        "Webhook delivery for %s returned HTTP %s",
                        sub.id,
                        res.status,
                    )
            except Exception as exc:
                LOGGER.warning("Webhook delivery failed for %s: %s", sub.id, exc)
        return delivered

    @staticmethod
    def _matches_subscription(
        args: dict[str, Any],
        *,
        guild_id: str | None,
        channel_id: str,
        trigger_type: str,
        is_dm: bool,
    ) -> bool:
        if "guild_id" in args and args["guild_id"] != guild_id:
            return False
        if "channel_id" in args and args["channel_id"] != channel_id:
            return False
        if "trigger_type" in args and args["trigger_type"] != trigger_type:
            return False
        if is_dm and args.get("include_owner_dm") is False:
            return False
        return True

    def register_routes(self, app: web.Application, *, prefix: str = "") -> None:
        base = prefix.rstrip("/")
        mcp_path = f"{base}/mcp" if base else "/mcp"
        health_path = f"{base}/health" if base else "/health"
        app.router.add_get(mcp_path, self.handle_mcp_get)
        app.router.add_post(mcp_path, self.handle_mcp_post)
        app.router.add_get(health_path, self.handle_health)
