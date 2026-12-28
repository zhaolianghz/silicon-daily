"""WeCom (企业微信) group bot webhook notifier with strict UTF-8 byte chunking."""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

MAX_WECOM_BYTES = 4096


def split_by_utf8_bytes(text: str, max_bytes: int = MAX_WECOM_BYTES) -> list[str]:
    """Split markdown text so every chunk is strictly <= max_bytes UTF-8 bytes."""
    content = text.strip()
    if not content:
        return []
    if len(content.encode("utf-8")) <= max_bytes:
        return [content]

    chunks: list[str] = []
    current = ""
    # Reserve space for pagination prefix such as "[99/99]\n"
    prefix_reserve = 16
    effective_limit = max(32, max_bytes - prefix_reserve)

    def _hard_split(piece: str, limit: int) -> list[str]:
        parts: list[str] = []
        buf = ""
        for ch in piece:
            candidate = buf + ch
            if buf and len(candidate.encode("utf-8")) > limit:
                parts.append(buf)
                buf = ch
            else:
                buf = candidate
        if buf:
            parts.append(buf)
        return parts

    for para in content.split("\n\n"):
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
        result: list[str] = []
        for idx, chunk in enumerate(chunks, start=1):
            prefixed = f"[{idx}/{total}]\n{chunk}"
            # Final safeguard in case total has many digits
            while len(prefixed.encode("utf-8")) > max_bytes and len(chunk) > 0:
                chunk = chunk[:-1]
                prefixed = f"[{idx}/{total}]\n{chunk}"
            result.append(prefixed)
        return result
    return chunks


def send_wecom(
    *,
    webhook_url: str,
    content: str,
    max_bytes: int = MAX_WECOM_BYTES,
    timeout: float = 15.0,
) -> bool:
    """Send markdown message(s) to a WeCom group bot webhook."""
    chunks = split_by_utf8_bytes(content, max_bytes=max_bytes)
    if not chunks:
        return True

    ok = True
    with httpx.Client(timeout=timeout) as client:
        for chunk in chunks:
            payload = {
                "msgtype": "markdown",
                "markdown": {"content": chunk},
            }
            resp = client.post(webhook_url, json=payload)
            if resp.status_code != 200:
                logger.error("WeCom webhook HTTP %s: %s", resp.status_code, resp.text[:300])
                ok = False
                continue

            body = resp.json()
            if body.get("errcode", -1) != 0:
                logger.error("WeCom webhook API error: %s", body)
                ok = False

    if ok:
        logger.info("WeCom notification sent (%d message(s))", len(chunks))
    return ok
