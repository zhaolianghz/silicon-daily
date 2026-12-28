"""Telegram Bot API notifier with HTML-safe formatting and paragraph-aware splitting."""

from __future__ import annotations

import html
import logging
import re

import httpx

logger = logging.getLogger(__name__)

MAX_TELEGRAM_CHARS = 4000
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")


def split_telegram_message(text: str, max_chars: int = MAX_TELEGRAM_CHARS) -> list[str]:
    """Split text into chunks of at most max_chars characters, preferring paragraph breaks."""
    content = text.strip()
    if not content:
        return []
    if len(content) <= max_chars:
        return [content]

    chunks: list[str] = []
    current = ""
    effective_limit = max(32, max_chars - 16)

    for para in content.split("\n\n"):
        sep = "\n\n" if current else ""
        if len(current) + len(sep) + len(para) <= effective_limit:
            current = current + sep + para
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(para) <= effective_limit:
            current = para
            continue

        for line in para.splitlines():
            line_sep = "\n" if current else ""
            if len(current) + len(line_sep) + len(line) <= effective_limit:
                current = current + line_sep + line
            else:
                if current:
                    chunks.append(current)
                    current = ""
                if len(line) <= effective_limit:
                    current = line
                else:
                    for start in range(0, len(line), effective_limit):
                        part = line[start : start + effective_limit]
                        if start + effective_limit < len(line):
                            chunks.append(part)
                        else:
                            current = part

    if current:
        chunks.append(current)

    if len(chunks) > 1:
        total = len(chunks)
        return [f"[{idx}/{total}]\n{chunk}" for idx, chunk in enumerate(chunks, start=1)]
    return chunks


def _markdown_chunk_to_safe_html(chunk: str) -> str:
    """Convert basic Markdown links/bold/headings into Telegram-safe escaped HTML."""
    # Escape everything first, then restore safe inline patterns from controlled matches
    placeholders: dict[str, str] = {}

    def _replace_link(match: re.Match[str]) -> str:
        token = f"__TG_LINK_{len(placeholders)}__"
        label = html.escape(match.group(1), quote=True)
        url = html.escape(match.group(2), quote=True)
        placeholders[token] = f'<a href="{url}">{label}</a>'
        return token

    text = _LINK_RE.sub(_replace_link, chunk)
    text = html.escape(text, quote=True)

    # Convert headings to bold lines
    lines: list[str] = []
    for line in text.splitlines():
        if re.match(r"^#{1,6}\s+", line):
            heading = re.sub(r"^#{1,6}\s+", "", line)
            lines.append(f"<b>{heading}</b>")
        else:
            lines.append(line)
    text = "\n".join(lines)

    # Convert **bold**
    text = _BOLD_RE.sub(r"<b>\1</b>", text)

    # Restore links
    for token, tag in placeholders.items():
        text = text.replace(token, tag)

    return text


def send_telegram(
    *,
    bot_token: str,
    chat_id: str,
    content: str,
    max_chars: int = MAX_TELEGRAM_CHARS,
    timeout: float = 15.0,
) -> bool:
    """Send markdown report via Telegram Bot API, splitting long content automatically."""
    # Leave margin so HTML tags/entities stay below Telegram's 4096-character API ceiling.
    raw_limit = min(max_chars, 3600)
    chunks = split_telegram_message(content, max_chars=raw_limit)
    if not chunks:
        return True

    api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    ok = True
    with httpx.Client(timeout=timeout) as client:
        for chunk in chunks:
            html_text = _markdown_chunk_to_safe_html(chunk)
            if len(html_text) > 4096:
                html_text = html.escape(chunk)[:4096]
                payload = {
                    "chat_id": chat_id,
                    "text": html_text,
                    "disable_web_page_preview": True,
                }
            else:
                payload = {
                    "chat_id": chat_id,
                    "text": html_text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }

            resp = client.post(api_url, json=payload)
            if resp.status_code != 200 or not resp.json().get("ok", False):
                # Fallback to plain text if HTML entity parsing is rejected
                fallback_resp = client.post(
                    api_url,
                    json={
                        "chat_id": chat_id,
                        "text": chunk[:4096],
                        "disable_web_page_preview": True,
                    },
                )
                if fallback_resp.status_code != 200 or not fallback_resp.json().get("ok", False):
                    logger.error(
                        "Telegram API error HTTP %s: %s",
                        fallback_resp.status_code,
                        fallback_resp.text[:300],
                    )
                    ok = False

    if ok:
        logger.info("Telegram notification sent (%d message(s))", len(chunks))
    return ok
