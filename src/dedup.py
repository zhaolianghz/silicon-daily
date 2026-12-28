"""URL normalization, cross-day SHA-256 deduplication, and title similarity dedup."""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

if TYPE_CHECKING:
    from src.fetcher import Article

logger = logging.getLogger(__name__)

TRACKING_QUERY_PARAMS = frozenset(
    {
        "ref",
        "ref_src",
        "ref_url",
        "spm",
        "fbclid",
        "gclid",
        "yclid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "source",
        "si",
        "feature",
        "from",
        "share",
        "_hsenc",
        "_hsmi",
        "mkt_tok",
        "guccounter",
        "guce_referrer",
        "guce_referrer_sig",
        "s",
    }
)

TIER_PRIORITY: dict[str, int] = {
    "model_api": 70,
    "engineering": 60,
    "opensource": 55,
    "product": 45,
    "research": 40,
    "media": 30,
    "media_cn": 25,
}


@dataclass(slots=True)
class DedupStats:
    """Statistics produced by the two-stage deduplication pipeline."""

    input_count: int = 0
    dropped_seen: int = 0
    dropped_batch_url: int = 0
    dropped_title_dup: int = 0
    output_count: int = 0


def normalize_url(url: str) -> str:
    """Normalize a URL by removing tracking parameters, fragments, and trailing slashes."""
    raw = (url or "").strip()
    if not raw:
        return ""

    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()

    # Drop default ports
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]

    # Strip trailing slashes and collapse duplicate slashes in path
    path = re.sub(r"/{2,}", "/", parts.path)
    path = path.rstrip("/")

    # Strip tracking query parameters and sort remaining deterministically
    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_PARAMS
    ]
    filtered_params.sort(key=lambda pair: (pair[0].lower(), pair[1]))
    query = urlencode(filtered_params, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def url_sha256(url: str) -> str:
    """Compute SHA-256 hex digest of the normalized URL."""
    normalized = normalize_url(url)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def normalize_title(title: str) -> str:
    """Normalize title text for cross-source similarity comparison."""
    text = unicodedata.normalize("NFKC", title or "").lower()
    text = re.sub(r"[^\w\u4e00-\u9fff]+", " ", text)
    text = text.replace("_", " ")
    return re.sub(r"\s+", " ", text).strip()


def title_similarity(title_a: str, title_b: str) -> float:
    """Return SequenceMatcher similarity ratio between two normalized titles."""
    norm_a = normalize_title(title_a)
    norm_b = normalize_title(title_b)
    if not norm_a or not norm_b:
        return 0.0
    return difflib.SequenceMatcher(None, norm_a, norm_b).ratio()


def _article_info_score(article: Article) -> tuple[int, int, int, int]:
    """Rank duplicate candidates so the richer, more authoritative entry is kept."""
    tier_score = TIER_PRIORITY.get(article.tier, 10)
    summary_len = len(article.summary or "")
    has_date = 1 if article.published_at is not None else 0
    title_len = len(article.title or "")
    return (has_date, summary_len, tier_score, title_len)


def _parse_iso_utc(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


class SeenStore:
    """JSON-backed cross-day deduplication store with automatic TTL pruning."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.records: dict[str, dict[str, str]] = {}

    def load(self) -> None:
        """Load seen records from disk, tolerating missing or malformed JSON."""
        if not self.path.exists():
            self.records = {}
            return
        try:
            raw: Any = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to parse %s (%s); starting with empty store", self.path, exc)
            self.records = {}
            return

        if not isinstance(raw, dict):
            self.records = {}
            return

        normalized: dict[str, dict[str, str]] = {}
        for key, value in raw.items():
            if not isinstance(key, str):
                continue
            if isinstance(value, str):
                normalized[key] = {"first_seen": value, "url": "", "title": ""}
            elif isinstance(value, dict):
                normalized[key] = {
                    "first_seen": str(value.get("first_seen", "")),
                    "url": str(value.get("url", "")),
                    "title": str(value.get("title", "")),
                }
        self.records = normalized

    def has_hash(self, digest: str) -> bool:
        return digest in self.records

    def mark_seen(
        self,
        digest: str,
        *,
        url: str = "",
        title: str = "",
        now_utc: dt.datetime | None = None,
    ) -> None:
        if digest in self.records:
            return
        ts = (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        self.records[digest] = {
            "first_seen": ts.isoformat(),
            "url": url,
            "title": title,
        }

    def prune(self, retention_days: int = 30, now_utc: dt.datetime | None = None) -> int:
        """Delete entries older than retention_days. Returns number of removed entries."""
        ref_now = (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        cutoff = ref_now - dt.timedelta(days=retention_days)
        removed = 0
        kept: dict[str, dict[str, str]] = {}

        for digest, meta in self.records.items():
            seen_dt = _parse_iso_utc(meta.get("first_seen", ""))
            if seen_dt is None or seen_dt >= cutoff:
                kept[digest] = meta
            else:
                removed += 1

        self.records = kept
        return removed

    def save(self, retention_days: int = 30, now_utc: dt.datetime | None = None) -> None:
        """Prune stale entries and atomically persist seen.json."""
        self.prune(retention_days=retention_days, now_utc=now_utc)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(self.records, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(self.path)


def deduplicate_articles(
    articles: list[Article],
    seen_store: SeenStore,
    *,
    title_threshold: float = 0.78,
) -> tuple[list[Article], DedupStats]:
    """Run two-stage deduplication: (1) URL hash vs seen store/batch, (2) title similarity."""
    stats = DedupStats(input_count=len(articles))
    url_survivors: dict[str, Article] = {}

    # Stage 1: Cross-day and intra-batch URL hash deduplication
    for article in articles:
        norm_url = normalize_url(article.url)
        digest = hashlib.sha256(norm_url.encode("utf-8")).hexdigest()
        article.canonical_url = norm_url
        article.url_hash = digest

        if seen_store.has_hash(digest):
            stats.dropped_seen += 1
            continue

        if digest in url_survivors:
            stats.dropped_batch_url += 1
            if _article_info_score(article) > _article_info_score(url_survivors[digest]):
                url_survivors[digest] = article
            continue

        url_survivors[digest] = article

    # Stage 2: Same-day event deduplication via SequenceMatcher title similarity
    unique: list[Article] = []
    for candidate in url_survivors.values():
        matched_idx: int | None = None
        for idx, existing in enumerate(unique):
            if title_similarity(candidate.title, existing.title) >= title_threshold:
                matched_idx = idx
                break

        if matched_idx is None:
            unique.append(candidate)
        else:
            stats.dropped_title_dup += 1
            if _article_info_score(candidate) > _article_info_score(unique[matched_idx]):
                unique[matched_idx] = candidate

    stats.output_count = len(unique)
    return unique, stats


def select_top_candidates(articles: list[Article], max_items: int) -> list[Article]:
    """Cap total articles sent to the LLM, prioritizing freshness and higher-signal tiers."""
    if len(articles) <= max_items:
        return list(articles)

    epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    ranked = sorted(
        articles,
        key=lambda a: (
            TIER_PRIORITY.get(a.tier, 10),
            a.published_at or epoch,
            len(a.summary or ""),
        ),
        reverse=True,
    )
    return ranked[:max_items]
