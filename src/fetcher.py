"""RSS/Atom fetching, retry logic, HTML cleanup, date parsing, and per-source capping."""

from __future__ import annotations

import calendar
import datetime as dt
import email.utils
import html
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

import feedparser
import httpx

from src.config import SourceConfig

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; SiliconDailyBot/1.0; "
    "+https://github.com/zhaolianghz/silicon-daily)"
)
DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": (
        "application/rss+xml, application/atom+xml, "
        "application/xml, text/xml;q=0.9, */*;q=0.8"
    ),
}

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_COMMON_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S %z",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M %z",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)


@dataclass(slots=True)
class Article:
    """Normalized article parsed from an RSS or Atom entry."""

    title: str
    url: str
    source: str
    tier: str
    lang: str
    published_at: dt.datetime | None = None
    summary: str = ""
    canonical_url: str = ""
    url_hash: str = ""


@dataclass(slots=True)
class FetchStats:
    """Summary metrics for a fetch run."""

    total_sources: int = 0
    succeeded_sources: int = 0
    failed_sources: list[tuple[str, str]] = field(default_factory=list)
    raw_entries_kept: int = 0


class _HTMLStripper(HTMLParser):
    """Lightweight HTML-to-text converter skipping script/style blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript"):
            self._skip_depth += 1
        elif low in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif low in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        return "".join(self._chunks)


def clean_html(raw: str, max_len: int = 400) -> str:
    """Strip HTML tags/entities, collapse whitespace, and truncate cleanly."""
    if not raw:
        return ""

    text = str(raw)
    # Handle entity-escaped HTML (e.g. "&lt;p&gt;Hello&lt;/p&gt;")
    if "<" not in text and "&lt;" in text:
        text = html.unescape(text)

    # Pre-strip full script/style tags in case markup is malformed
    text = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", text, flags=re.I | re.S)

    stripper = _HTMLStripper()
    try:
        stripper.feed(text)
        stripper.close()
        cleaned = stripper.get_text()
    except Exception:
        cleaned = re.sub(r"<[^>]+>", " ", text)

    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if max_len > 0 and len(cleaned) > max_len:
        if max_len == 1:
            return "…"
        clipped = cleaned[: max_len - 1].rstrip()
        # Avoid cutting mid-word when truncating ASCII prose
        if " " in clipped and len(clipped) > 40 and clipped[-1].isascii() and cleaned[max_len - 1].isascii():
            word_boundary = clipped.rfind(" ")
            if word_boundary > max_len // 2:
                clipped = clipped[:word_boundary].rstrip()
        cleaned = clipped + "…"

    return cleaned


def _is_valid_http_url(url: str) -> bool:
    parts = urlsplit((url or "").strip())
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


def parse_entry_datetime(entry: dict[str, Any]) -> dt.datetime | None:
    """Parse an entry timestamp into a UTC-aware datetime, returning None if absent/invalid."""
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        struct_time = entry.get(key)
        if struct_time:
            try:
                return dt.datetime.fromtimestamp(calendar.timegm(struct_time), tz=dt.timezone.utc)
            except (OverflowError, TypeError, ValueError):
                pass

    for key in ("published", "updated", "created", "date"):
        raw = entry.get(key)
        if not raw or not isinstance(raw, str):
            continue
        collapsed = re.sub(r"\s+", " ", raw).strip()

        # RFC 2822 / HTTP-date
        try:
            parsed = email.utils.parsedate_to_datetime(collapsed)
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.timezone.utc)
                return parsed.astimezone(dt.timezone.utc)
        except (TypeError, ValueError):
            pass

        # ISO-8601
        try:
            iso = collapsed.replace("Z", "+00:00")
            parsed = dt.datetime.fromisoformat(iso)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc)
        except ValueError:
            pass

        # Common non-standard formats (e.g. 36kr "2026-12-28 16:53:29 +0800")
        for fmt in _COMMON_DATE_FORMATS:
            try:
                parsed = dt.datetime.strptime(collapsed, fmt)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.timezone.utc)
                return parsed.astimezone(dt.timezone.utc)
            except ValueError:
                continue

    return None


def _extract_entry_summary(entry: dict[str, Any], max_len: int = 400) -> str:
    """Extract and sanitize the best available summary snippet from a feed entry."""
    raw = entry.get("summary") or entry.get("description") or ""
    if not raw:
        contents = entry.get("content")
        if isinstance(contents, list) and contents:
            first = contents[0]
            if isinstance(first, dict):
                raw = first.get("value", "")
    return clean_html(raw, max_len=max_len)


def _extract_entry_url(entry: dict[str, Any]) -> str:
    link = str(entry.get("link") or "").strip()
    if _is_valid_http_url(link):
        return link
    links = entry.get("links") or []
    for item in links:
        if isinstance(item, dict):
            href = str(item.get("href") or "").strip()
            if _is_valid_http_url(href):
                return href
    return ""


def parse_feed_content(
    content: bytes | str,
    source: SourceConfig,
    *,
    cutoff_utc: dt.datetime,
    summary_max_len: int = 400,
) -> tuple[list[Article], bool, str]:
    """Parse raw RSS/Atom bytes, filter by time window, sort newest-first, and cap max_items."""
    feed = feedparser.parse(content)
    entries = list(getattr(feed, "entries", []) or [])
    bozo = bool(getattr(feed, "bozo", False))
    bozo_exc = getattr(feed, "bozo_exception", None)

    if not entries:
        if bozo and bozo_exc:
            return [], False, f"XML/feed parse error: {bozo_exc}"
        if not getattr(feed, "version", ""):
            return [], False, "Not a valid RSS/Atom feed (missing feed version)"
        # Valid empty feed still succeeds gracefully
        return [], True, ""

    is_google_news = "news.google.com/rss" in source.url.lower()
    candidates: list[Article] = []
    for entry in entries:
        title = clean_html(str(entry.get("title") or ""), max_len=240)
        url = _extract_entry_url(entry)
        if not title or not url:
            continue

        published_at = parse_entry_datetime(entry)
        if published_at is not None and published_at < cutoff_utc:
            continue

        summary = _extract_entry_summary(entry, max_len=summary_max_len)
        display_source = source.name

        # Google News RSS wraps publisher name in entry.source and repeats headline in summary
        if is_google_news:
            src_meta = entry.get("source")
            pub_name = ""
            if isinstance(src_meta, dict):
                pub_name = clean_html(str(src_meta.get("title") or ""), max_len=60)
            if pub_name:
                suffix = f" - {pub_name}"
                if title.endswith(suffix):
                    title = title[: -len(suffix)].strip()
                display_source = f"{pub_name} (via Google News)"
            if summary and (
                summary == title
                or (pub_name and summary.startswith(title) and len(summary) <= len(title) + len(pub_name) + 12)
            ):
                summary = ""

        candidates.append(
            Article(
                title=title,
                url=url,
                source=display_source,
                tier=source.tier,
                lang=source.lang,
                published_at=published_at,
                summary=summary,
            )
        )

    # Sort newest dated entries first, undated entries last, then apply per-source max_items cap
    epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    candidates.sort(
        key=lambda a: (1 if a.published_at is not None else 0, a.published_at or epoch),
        reverse=True,
    )
    capped = candidates[: max(1, source.max_items)]
    return capped, True, ""


def fetch_single_source(
    source: SourceConfig,
    *,
    cutoff_utc: dt.datetime,
    timeout: float = 15.0,
    max_retries: int = 2,
    summary_max_len: int = 400,
    client: httpx.Client | None = None,
) -> tuple[list[Article], bool, str]:
    """Fetch and parse a single RSS/Atom feed with timeout, retry, and full fault isolation."""
    owns_client = client is None
    http_client = client or httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers=DEFAULT_HEADERS,
    )
    last_error = ""
    try:
        for attempt in range(max_retries + 1):
            try:
                resp = http_client.get(source.url, headers=DEFAULT_HEADERS, timeout=timeout)
                if resp.status_code == 200:
                    return parse_feed_content(
                        resp.content,
                        source,
                        cutoff_utc=cutoff_utc,
                        summary_max_len=summary_max_len,
                    )
                last_error = f"HTTP {resp.status_code}"
                if resp.status_code not in _RETRYABLE_STATUS_CODES:
                    logger.warning("[%s] non-retryable %s", source.name, last_error)
                    return [], False, last_error
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("[%s] unexpected fetch error: %s", source.name, last_error)
                return [], False, last_error

            if attempt < max_retries:
                backoff = 1.0 * (attempt + 1)
                logger.info("[%s] retrying after %s (attempt %d/%d)", source.name, last_error, attempt + 1, max_retries)
                time.sleep(backoff)

        logger.warning("[%s] failed after retries: %s", source.name, last_error)
        return [], False, last_error
    finally:
        if owns_client:
            http_client.close()


def fetch_all_sources(
    sources: list[SourceConfig],
    *,
    hours_window: float = 24.0,
    timeout: float = 15.0,
    max_retries: int = 2,
    max_workers: int = 6,
    now_utc: dt.datetime | None = None,
) -> tuple[list[Article], FetchStats]:
    """Fetch all enabled sources concurrently with fault isolation per source."""
    ref_now = (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cutoff_utc = ref_now - dt.timedelta(hours=hours_window)
    stats = FetchStats(total_sources=len(sources))

    if not sources:
        return [], stats

    results_by_idx: dict[int, list[Article]] = {}
    worker_count = max(1, min(max_workers, len(sources)))

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        future_map = {
            pool.submit(
                fetch_single_source,
                src,
                cutoff_utc=cutoff_utc,
                timeout=timeout,
                max_retries=max_retries,
            ): (idx, src)
            for idx, src in enumerate(sources)
        }
        for future in as_completed(future_map):
            idx, src = future_map[future]
            try:
                articles, ok, err = future.result()
            except Exception as exc:
                articles, ok, err = [], False, f"{type(exc).__name__}: {exc}"

            if ok:
                stats.succeeded_sources += 1
                results_by_idx[idx] = articles
                logger.info("[%s] fetched %d item(s) within %.1fh", src.name, len(articles), hours_window)
            else:
                stats.failed_sources.append((src.name, err))
                logger.warning("[%s] skipped due to error: %s", src.name, err)

    all_articles: list[Article] = []
    for idx in range(len(sources)):
        all_articles.extend(results_by_idx.get(idx, []))

    stats.raw_entries_kept = len(all_articles)
    return all_articles, stats
