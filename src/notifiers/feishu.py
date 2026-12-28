"""Feishu custom group bot webhook notifier with optional HMAC-SHA256 signing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time

import httpx

logger = logging.getLogger(__name__)

# Keep each interactive card content comfortably below Feishu's ~20-30KB webhook limit.
MAX_CHUNK_BYTES = 12000


def compute_feishu_sign(timestamp: str, secret: str) -> str:
    """Compute Base64 HMAC-SHA256 signature expected by Feishu custom bots."""
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def split_feishu_content(text: str, max_bytes: int = MAX_CHUNK_BYTES) -> list[str]:
    """Split markdown text into UTF-8 byte-bounded chunks, preferring paragraph breaks."""
    content = text.strip()
    if not content:
        return []
    if len(content.encode("utf-8")) <= max_bytes:
        return [content]

    chunks: list[str] = []
    current = ""

    def _hard_split(block: str, limit: int) -> list[str]:
        parts: list[str] = []
        buf = ""
        for ch in block:
            candidate = buf + ch
            if buf and len(candidate.encode("utf-8")) > limit:
                parts.append(buf)
                buf = ch
            else:
                buf = candidate
        if buf:
            parts.append(buf)
        return parts

    # Reserve room for pagination labels like "[10/10]\n\n"
    effective_limit = max(64, max_bytes - 32)
    paragraphs = content.split("\n\n")
    for para in paragraphs:
        sep = "\n\n" if current else ""
        if len((current + sep + para).encode("utf-8")) <= effective_limit:
            current = current + sep + para
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(para.encode("utf-8")) <= effective_limit:
            current = para
            continue

        # Fall back to line-level splitting
        for line in para.splitlines():
            line_sep = "\n" if current else ""
            if len((current + line_sep + line).encode("utf-8")) <= effective_limit:
                current = current + line_sep + line
            else:
                if current:
                    chunks.append(current)
                    current = ""
                if len(line.encode("utf-8")) <= effective_limit:
                    current = line
                else:
                    parts = _hard_split(line, effective_limit)
                    chunks.extend(parts[:-1])
                    current = parts[-1] if parts else ""

    if current:
        chunks.append(current)

    if len(chunks) > 1:
        total = len(chunks)
        return [f"**[{idx}/{total}]**\n\n{chunk}" for idx, chunk in enumerate(chunks, start=1)]
    return chunks


def send_feishu(
    *,
    webhook_url: str,
    content: str,
    report_date: str,
    secret: str = "",
    timeout: float = 15.0,
) -> bool:
    """Send markdown report to a Feishu group webhook as interactive card(s)."""
    chunks = split_feishu_content(content)
    if not chunks:
        return True

    ok = True
    total = len(chunks)
    with httpx.Client(timeout=timeout) as client:
        for idx, chunk in enumerate(chunks, start=1):
            title = f"硅基早报 · {report_date}" + (f" ({idx}/{total})" if total > 1 else "")
            payload: dict = {
                "msg_type": "interactive",
                "card": {
                    "config": {"wide_screen_mode": True},
                    "header": {
                        "title": {"tag": "plain_text", "content": title},
                        "template": "blue",
                    },
                    "elements": [{"tag": "markdown", "content": chunk}],
                },
            }
            if secret:
                ts = str(int(time.time()))
                payload["timestamp"] = ts
                payload["sign"] = compute_feishu_sign(ts, secret)

            resp = client.post(webhook_url, json=payload)
            if resp.status_code != 200:
                logger.error("Feishu webhook HTTP %s: %s", resp.status_code, resp.text[:300])
                ok = False
                continue

            body = resp.json()
            code = body.get("code", body.get("StatusCode", 0))
            if code != 0:
                logger.error("Feishu webhook API error: %s", body)
                ok = False

    if ok:
        logger.info("Feishu notification sent (%d message(s))", total)
    return ok
