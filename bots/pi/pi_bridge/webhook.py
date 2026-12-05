from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import time
from typing import Any
from urllib.parse import SplitResult, urlsplit
import uuid

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

MAX_EVENT_BYTES = 256 * 1024

_BLOCKED_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.88.99.0/24"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("2001::/23"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("2002::/16"),
    ipaddress.ip_network("3fff::/20"),
)


class CallbackEndpointError(Exception):
    """Raised when callback URL validation, SSRF check, or challenge verification fails."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    accepted: bool
    status: int


def validate_whsec_secret(secret: str) -> bytes:
    """Validate OpenAI MCP Events signing secret (`whsec_` + 24..64 decoded bytes)."""
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError("Signing secret must start with 'whsec_'.")
    encoded = secret.removeprefix("whsec_")
    try:
        key = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise ValueError("Signing secret must be valid base64.") from exc
    if not (24 <= len(key) <= 64):
        raise ValueError("Signing secret must decode to 24-64 bytes.")
    return key


def is_public_ip(raw_ip: str) -> bool:
    """Return True only if raw_ip is a globally routable public IP address."""
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        return False
    for net in _BLOCKED_NETS:
        if addr in net:
            return False
    return True


def validate_callback_url(url: str, *, allow_insecure_local: bool = False) -> SplitResult:
    target = urlsplit(url)
    allowed_schemes = {"https", "http"} if allow_insecure_local else {"https"}
    if target.scheme not in allowed_schemes or not target.hostname:
        raise CallbackEndpointError("invalid_destination", "Subscription URL must be an absolute HTTPS URL.")
    if target.username is not None or target.password is not None or target.fragment:
        raise CallbackEndpointError(
            "invalid_destination",
            "Subscription URL must not contain credentials or a fragment.",
        )
    return target


class ValidatedPublicResolver(AbstractResolver):
    """aiohttp DNS resolver that enforces public-IP checks at connection time."""

    def __init__(self, *, allow_insecure_local: bool = False) -> None:
        self._allow_insecure_local = allow_insecure_local

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: int = socket.AF_UNSPEC,
    ) -> list[ResolveResult]:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise CallbackEndpointError("dns_error", f"Failed to resolve callback host: {exc}") from exc

        if not infos:
            raise CallbackEndpointError("invalid_destination", "Callback hostname resolved to no addresses.")

        results: list[ResolveResult] = []
        for addr_family, _, proto, _, sockaddr in infos:
            ip = sockaddr[0]
            if not self._allow_insecure_local and not is_public_ip(ip):
                raise CallbackEndpointError("invalid_destination", "Callback destination resolves to non-public IP.")
            results.append(
                {
                    "hostname": host,
                    "host": ip,
                    "port": sockaddr[1],
                    "family": addr_family,
                    "proto": proto,
                    "flags": socket.AI_NUMERICHOST,
                }
            )
        return results

    async def close(self) -> None:
        return None


def encode_json_payload(payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(body) > MAX_EVENT_BYTES:
        raise ValueError("Event payload exceeds 256 KiB.")
    return body


def sign_webhook_body(
    webhook_id: str,
    timestamp: str,
    body: bytes,
    secrets_list: list[str],
) -> str:
    signed = f"{webhook_id}.{timestamp}.".encode("utf-8") + body
    signatures: list[str] = []
    for secret in secrets_list:
        key = validate_whsec_secret(secret)
        digest = base64.b64encode(hmac.digest(key, signed, hashlib.sha256)).decode("ascii")
        signatures.append(f"v1,{digest}")
    return " ".join(signatures)


class WebhookDeliveryClient:
    """Handles callback verification challenges and signed event deliveries."""

    def __init__(
        self,
        *,
        allow_insecure_local: bool = False,
        timeout_seconds: float = 10.0,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._allow_insecure_local = allow_insecure_local
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._external_session = session
        self._session: aiohttp.ClientSession | None = session

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                resolver=ValidatedPublicResolver(allow_insecure_local=self._allow_insecure_local)
            )
            self._session = aiohttp.ClientSession(connector=connector, timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._external_session is None and self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    async def verify_callback(
        self,
        *,
        subscription_id: str,
        callback_url: str,
        secret: str,
    ) -> None:
        validate_callback_url(callback_url, allow_insecure_local=self._allow_insecure_local)
        validate_whsec_secret(secret)

        challenge = secrets.token_urlsafe(24)
        webhook_id = f"msg_verification_{uuid.uuid4().hex}"
        body = encode_json_payload({"type": "verification", "challenge": challenge})
        timestamp = str(int(time.time()))
        signature = sign_webhook_body(webhook_id, timestamp, body, [secret])

        headers = {
            "Content-Type": "application/json",
            "webhook-id": webhook_id,
            "webhook-timestamp": timestamp,
            "webhook-signature": signature,
            "X-MCP-Subscription-Id": subscription_id,
        }

        session = await self._get_session()
        try:
            async with session.post(
                callback_url,
                data=body,
                headers=headers,
                allow_redirects=False,
            ) as resp:
                if 300 <= resp.status < 400:
                    raise CallbackEndpointError("redirect_blocked", "Webhook redirects are not allowed.")
                if not (200 <= resp.status < 300):
                    raise CallbackEndpointError(
                        "challenge_failed",
                        f"Callback verification returned HTTP {resp.status}.",
                    )
                try:
                    data = await resp.json(content_type=None)
                except Exception as exc:
                    raise CallbackEndpointError("challenge_failed", "Callback verification returned invalid JSON.") from exc
        except CallbackEndpointError:
            raise
        except asyncio.TimeoutError as exc:
            raise CallbackEndpointError("timeout", "Callback verification timed out.") from exc
        except aiohttp.ClientError as exc:
            raise CallbackEndpointError("unreachable", f"Callback verification request failed: {exc}") from exc

        returned = data.get("challenge") if isinstance(data, dict) else None
        if not isinstance(returned, str) or not hmac.compare_digest(returned, challenge):
            raise CallbackEndpointError("challenge_failed", "Callback verification challenge mismatch.")

    async def deliver_event(
        self,
        *,
        subscription_id: str,
        callback_url: str,
        signing_secret: str,
        event: dict[str, Any],
        previous_secret: str | None = None,
        previous_secret_expires_at: datetime | None = None,
    ) -> DeliveryResult:
        validate_callback_url(callback_url, allow_insecure_local=self._allow_insecure_local)
        event_id = event.get("eventId")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("Event payload must include a non-empty 'eventId'.")

        secrets_to_sign = [signing_secret]
        if (
            previous_secret
            and previous_secret_expires_at is not None
            and previous_secret_expires_at > datetime.now(timezone.utc)
        ):
            secrets_to_sign.append(previous_secret)

        body = encode_json_payload(event)
        timestamp = str(int(time.time()))
        signature = sign_webhook_body(event_id, timestamp, body, secrets_to_sign)

        headers = {
            "Content-Type": "application/json",
            "webhook-id": event_id,
            "webhook-timestamp": timestamp,
            "webhook-signature": signature,
            "X-MCP-Subscription-Id": subscription_id,
        }

        session = await self._get_session()
        async with session.post(
            callback_url,
            data=body,
            headers=headers,
            allow_redirects=False,
        ) as resp:
            if 300 <= resp.status < 400:
                raise CallbackEndpointError("redirect_blocked", "Webhook redirects are not allowed.")
            return DeliveryResult(accepted=200 <= resp.status < 300, status=resp.status)
