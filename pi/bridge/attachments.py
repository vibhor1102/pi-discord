from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from ipaddress import ip_address
import json
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlparse

import aiohttp

from .pdf_worker import MAX_PDF_BYTES, MAX_TEXT_CHARS

ALLOWED_DISCORD_CDN_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
SAFE_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
SAFE_TEXT_MIME_PREFIXES = ("text/",)
SAFE_TEXT_MIME_TYPES = frozenset(
    {"application/json", "application/xml", "application/yaml", "application/x-yaml"}
)

MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_FILENAME_LEN = 120
MAX_DESCRIPTION_LEN = 200
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_TEXT_BYTES = 512 * 1024  # 512 KiB
FETCH_TIMEOUT_SECONDS = 15.0
PDF_WORKER_TIMEOUT_SECONDS = 6.0
PDF_WORKER_CPU_SECONDS = 5
PDF_WORKER_DATA_BYTES = 128 * 1024 * 1024  # 128 MiB heap cap for isolated worker

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class McpToolResult:
    """Allows a tool handler to return explicit MCP content blocks (e.g. text + image)."""

    content: list[dict[str, Any]]


def sanitize_filename(raw: str | None) -> str:
    text = (raw or "attachment").replace("/", "_").replace("\\", "_")
    text = _CONTROL_CHARS_RE.sub("", text).strip()
    if not text:
        return "attachment"
    return text[:MAX_FILENAME_LEN]


def _base_mime(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def serialize_attachment(att: Any) -> dict[str, Any]:
    """Build compact bounded attachment metadata without signed CDN URLs."""
    item: dict[str, Any] = {
        "attachment_id": str(getattr(att, "id", "")),
        "filename": sanitize_filename(getattr(att, "filename", None)),
        "content_type": getattr(att, "content_type", None),
        "size_bytes": getattr(att, "size", None),
    }
    width = getattr(att, "width", None)
    height = getattr(att, "height", None)
    if width is not None:
        item["width"] = int(width)
    if height is not None:
        item["height"] = int(height)
    desc = getattr(att, "description", None)
    if isinstance(desc, str) and desc.strip():
        item["description"] = desc.strip()[:MAX_DESCRIPTION_LEN]
    duration = getattr(att, "duration", None)
    if duration is not None:
        item["duration_seconds"] = float(duration)
    return item


def serialize_attachment_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """Serialize raw Discord REST attachment JSON without signed CDN URLs."""
    item: dict[str, Any] = {
        "attachment_id": str(raw.get("id", "")),
        "filename": sanitize_filename(raw.get("filename")),
        "content_type": raw.get("content_type"),
        "size_bytes": raw.get("size"),
    }
    if raw.get("width") is not None:
        item["width"] = int(raw["width"])
    if raw.get("height") is not None:
        item["height"] = int(raw["height"])
    desc = raw.get("description")
    if isinstance(desc, str) and desc.strip():
        item["description"] = desc.strip()[:MAX_DESCRIPTION_LEN]
    if raw.get("duration_secs") is not None:
        item["duration_seconds"] = float(raw["duration_secs"])
    return item


def validate_discord_cdn_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Attachment URL is missing.")
    parsed = urlparse(url.strip())
    if parsed.scheme != "https":
        raise ValueError("Attachment URL must use HTTPS.")
    if parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Attachment URL contains disallowed credentials or fragment.")
    hostname = (parsed.hostname or "").lower()
    if hostname not in ALLOWED_DISCORD_CDN_HOSTS:
        raise ValueError(f"Attachment host {hostname!r} is not an allowed Discord CDN host.")
    try:
        ip_address(hostname)
    except ValueError:
        pass
    else:
        raise ValueError("IP literals are not allowed for attachment CDN URLs.")
    return url.strip()


async def fetch_bounded_attachment(
    url: str,
    *,
    max_bytes: int,
    session: aiohttp.ClientSession | None = None,
) -> tuple[bytes, str]:
    """Fetch Discord CDN bytes with exact host validation, no redirects, and hard byte caps."""
    safe_url = validate_discord_cdn_url(url)
    owns_session = session is None
    client = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT_SECONDS))
    try:
        async with client.get(safe_url, allow_redirects=False) as resp:
            if resp.status in {301, 302, 303, 307, 308}:
                raise ValueError("Attachment CDN redirect refused.")
            if resp.status != 200:
                raise ValueError(f"Attachment CDN returned HTTP {resp.status}.")
            raw_len = resp.headers.get("Content-Length")
            if raw_len is not None:
                try:
                    if int(raw_len) > max_bytes:
                        raise ValueError(f"Attachment exceeds maximum allowed size ({max_bytes} bytes).")
                except ValueError as exc:
                    if "exceeds" in str(exc):
                        raise
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(64 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Attachment exceeds maximum allowed size ({max_bytes} bytes).")
                chunks.append(chunk)
            mime = _base_mime(resp.headers.get("Content-Type"))
            return b"".join(chunks), mime
    finally:
        if owns_session:
            await client.close()


def _apply_pdf_rlimits() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (PDF_WORKER_CPU_SECONDS, PDF_WORKER_CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_DATA, (PDF_WORKER_DATA_BYTES, PDF_WORKER_DATA_BYTES))
    except Exception:
        pass


async def extract_pdf_text_isolated(raw_bytes: bytes) -> dict[str, Any]:
    """Run bounded PDF text extraction in an isolated short-lived subprocess."""
    import os

    repo_root = str(Path(__file__).resolve().parents[2])
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": repo_root}
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "pi.bridge.pdf_worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        preexec_fn=_apply_pdf_rlimits if os.name == "posix" else None,
    )
    try:
        stdout, _stderr = await asyncio.wait_for(
            proc.communicate(input=raw_bytes),
            timeout=PDF_WORKER_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"ok": False, "reason": "PDF extraction timed out; metadata only."}

    if proc.returncode != 0 or not stdout:
        return {"ok": False, "reason": "PDF extraction worker failed; metadata only."}
    try:
        parsed = json.loads(stdout.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {"ok": False, "reason": "Invalid PDF worker output."}
    except Exception:
        return {"ok": False, "reason": "Invalid PDF worker JSON output."}


async def open_attachment_content(
    att: Any,
    *,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any] | McpToolResult:
    """Open an attachment safely on demand, returning genuine MCP image blocks or bounded text/PDF/metadata."""
    meta = serialize_attachment(att)
    declared_mime = _base_mime(meta.get("content_type"))
    size_bytes = meta.get("size_bytes")

    if declared_mime.startswith("video/"):
        meta["opened"] = False
        meta["reason"] = "Video playback/inspection is not supported; metadata only."
        return meta

    is_image = declared_mime in SAFE_IMAGE_MIME_TYPES
    is_pdf = declared_mime == "application/pdf"
    is_text = declared_mime.startswith(SAFE_TEXT_MIME_PREFIXES) or declared_mime in SAFE_TEXT_MIME_TYPES

    if not is_image and not is_text and not is_pdf:
        meta["opened"] = False
        meta["reason"] = f"Unsupported or untrusted attachment MIME type {declared_mime or 'unknown'!r}; metadata only."
        return meta

    cap = MAX_IMAGE_BYTES if is_image else (MAX_PDF_BYTES if is_pdf else MAX_TEXT_BYTES)
    if isinstance(size_bytes, int) and size_bytes > cap:
        meta["opened"] = False
        meta["reason"] = f"Attachment size ({size_bytes} bytes) exceeds inline cap ({cap} bytes)."
        return meta

    url = getattr(att, "url", None)
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Attachment has no downloadable URL.")

    raw_bytes, fetched_mime = await fetch_bounded_attachment(url, max_bytes=cap, session=session)
    effective_mime = fetched_mime or declared_mime

    if is_image:
        if effective_mime not in SAFE_IMAGE_MIME_TYPES:
            raise ValueError(f"CDN returned unexpected image MIME type {effective_mime!r}.")
        meta["opened"] = True
        meta["bytes_fetched"] = len(raw_bytes)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return McpToolResult(
            content=[
                {"type": "text", "text": json.dumps(meta, ensure_ascii=False)},
                {"type": "image", "data": b64, "mimeType": effective_mime},
            ]
        )

    if is_pdf:
        if effective_mime and effective_mime not in {"application/pdf", "application/octet-stream"}:
            raise ValueError(f"CDN returned unexpected PDF MIME type {effective_mime!r}.")
        extracted = await extract_pdf_text_isolated(raw_bytes)
        meta["bytes_fetched"] = len(raw_bytes)
        if "page_count" in extracted:
            meta["page_count"] = extracted["page_count"]
        if extracted.get("ok"):
            meta["opened"] = True
            meta["pages_extracted"] = extracted.get("pages_extracted")
            meta["truncated"] = bool(extracted.get("truncated", False))
            meta["text"] = extracted.get("text", "")
        else:
            meta["opened"] = False
            meta["reason"] = extracted.get("reason", "PDF extraction unavailable; metadata only.")
        return meta

    if effective_mime and not (
        effective_mime.startswith(SAFE_TEXT_MIME_PREFIXES) or effective_mime in SAFE_TEXT_MIME_TYPES
    ):
        raise ValueError(f"CDN returned unexpected text MIME type {effective_mime!r}.")
    decoded = raw_bytes.decode("utf-8", errors="replace")
    truncated = len(decoded) > MAX_TEXT_CHARS
    meta["opened"] = True
    meta["bytes_fetched"] = len(raw_bytes)
    meta["truncated"] = truncated
    meta["text"] = decoded[:MAX_TEXT_CHARS]
    return meta
