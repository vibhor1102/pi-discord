from __future__ import annotations

import io
import json
import sys

MAX_PDF_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_PDF_PAGES = 20
MAX_TEXT_CHARS = 32_000


def extract_pdf_payload(raw_bytes: bytes) -> dict[str, object]:
    if len(raw_bytes) > MAX_PDF_BYTES:
        return {"ok": False, "reason": f"PDF exceeds maximum size ({MAX_PDF_BYTES} bytes)."}
    try:
        from pypdf import PdfReader
    except ImportError:
        return {"ok": False, "reason": "PDF parser (pypdf) is not installed; metadata only."}

    try:
        reader = PdfReader(io.BytesIO(raw_bytes), strict=False)
        if getattr(reader, "is_encrypted", False):
            return {"ok": False, "reason": "PDF is encrypted; metadata only."}
        total_pages = len(reader.pages)
        chunks: list[str] = []
        total_chars = 0
        pages_extracted = 0
        truncated = total_pages > MAX_PDF_PAGES

        for page in reader.pages[:MAX_PDF_PAGES]:
            pages_extracted += 1
            page_text = (page.extract_text() or "").strip()
            if not page_text:
                continue
            remaining = MAX_TEXT_CHARS - total_chars
            if remaining <= 0:
                truncated = True
                break
            if len(page_text) > remaining:
                chunks.append(page_text[:remaining])
                total_chars += remaining
                truncated = True
                break
            chunks.append(page_text)
            total_chars += len(page_text) + 2

        combined = "\n\n".join(chunks).strip()
        if not combined:
            return {
                "ok": False,
                "page_count": total_pages,
                "reason": "PDF contains no extractable text (likely scanned or image-only); metadata only.",
            }
        return {
            "ok": True,
            "page_count": total_pages,
            "pages_extracted": pages_extracted,
            "truncated": truncated,
            "text": combined[:MAX_TEXT_CHARS],
        }
    except Exception as exc:
        return {"ok": False, "reason": f"Failed to parse PDF ({type(exc).__name__}); metadata only."}


def main() -> int:
    raw = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
    result = extract_pdf_payload(raw)
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
