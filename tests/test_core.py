"""Unit tests covering core logic of silicon-daily."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from src.config import Config, SourceConfig
from src.dedup import (
    SeenStore,
    deduplicate_articles,
    normalize_url,
    select_top_candidates,
    url_sha256,
)
from src.fetcher import Article, FetchStats, clean_html, fetch_single_source, parse_feed_content
from src.notifiers.feishu import compute_feishu_sign, split_feishu_content
from src.notifiers.telegram import _markdown_chunk_to_safe_html, split_telegram_message
from src.notifiers.wecom import split_by_utf8_bytes
from src.reporter import (
    format_report_date,
    render_daily_markdown,
    update_index_md,
)
from src.summarizer import (
    CATEGORIES,
    extract_json_payload,
    parse_llm_digest,
    summarize_articles,
)


class TestURLNormalizationAndDedup(unittest.TestCase):
    def test_normalize_url_strips_tracking_params_slash_fragment(self) -> None:
        raw = (
            "HTTPS://Example.COM:443/blog/post/?utm_source=rss&utm_medium=feed"
            "&ref=twitter&spm=a1b2&b=2&a=1&fbclid=xyz#comments"
        )
        self.assertEqual(normalize_url(raw), "https://example.com/blog/post?a=1&b=2")

        # Same logical URL produces identical hash
        clean = "https://example.com/blog/post?a=1&b=2"
        self.assertEqual(url_sha256(raw), url_sha256(clean))

    def test_seen_store_roundtrip_and_30_day_pruning(self) -> None:
        now = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)
        old = now - dt.timedelta(days=31)
        recent = now - dt.timedelta(days=5)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seen.json"
            store = SeenStore(path)
            store.mark_seen("old_hash", url="https://a.com", title="Old", now_utc=old)
            store.mark_seen("recent_hash", url="https://b.com", title="Recent", now_utc=recent)
            store.save(retention_days=30, now_utc=now)

            reloaded = SeenStore(path)
            reloaded.load()
            self.assertFalse(reloaded.has_hash("old_hash"))
            self.assertTrue(reloaded.has_hash("recent_hash"))

    def test_two_stage_dedup_keeps_richer_article(self) -> None:
        now = dt.datetime(2026, 12, 28, 8, 0, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = SeenStore(Path(tmp) / "seen.json")
            already_seen_url = "https://example.com/already-seen"
            store.mark_seen(url_sha256(already_seen_url), url=already_seen_url, now_utc=now)

            articles = [
                Article(
                    title="Already Seen Story",
                    url=already_seen_url + "?utm_source=hn",
                    source="HN",
                    tier="engineering",
                    lang="en",
                    published_at=now,
                    summary="Old news.",
                ),
                Article(
                    title="OpenAI releases GPT-5.2 with new Realtime API pricing",
                    url="https://news-site-a.com/gpt52?ref=rss",
                    source="Media A",
                    tier="media",
                    lang="en",
                    published_at=now,
                    summary="Short blurb.",
                ),
                Article(
                    title="OpenAI releases GPT-5.2 with new Realtime API pricing!",
                    url="https://openai.com/index/gpt-52/",
                    source="OpenAI News",
                    tier="model_api",
                    lang="en",
                    published_at=now,
                    summary=(
                        "Detailed official launch covering 50% lower audio token pricing, "
                        "improved latency, and updated function calling limits."
                    ),
                ),
                Article(
                    title="Duplicate batch URL",
                    url="https://openai.com/index/gpt-52?utm_campaign=daily",
                    source="Mirror",
                    tier="media",
                    lang="en",
                    published_at=now,
                    summary="Tiny.",
                ),
                Article(
                    title="Meta open-sources lightweight edge speech model",
                    url="https://huggingface.co/blog/meta-speech",
                    source="Hugging Face Blog",
                    tier="opensource",
                    lang="en",
                    published_at=now,
                    summary="Apache 2.0 quantized weights ready for phones.",
                ),
            ]

            unique, stats = deduplicate_articles(articles, store, title_threshold=0.78)
            self.assertEqual(stats.dropped_seen, 1)
            self.assertEqual(stats.dropped_batch_url, 1)
            self.assertEqual(stats.dropped_title_dup, 1)
            self.assertEqual(len(unique), 2)
            # Richer OpenAI official item should survive the title similarity merge
            sources = {a.source for a in unique}
            self.assertIn("OpenAI News", sources)
            self.assertIn("Hugging Face Blog", sources)

    def test_select_top_candidates_caps_total_items(self) -> None:
        now = dt.datetime(2026, 12, 28, 8, 0, tzinfo=dt.timezone.utc)
        articles = [
            Article(
                title=f"Media {i}",
                url=f"https://m.com/{i}",
                source="Media",
                tier="media",
                lang="en",
                published_at=now,
            )
            for i in range(5)
        ] + [
            Article(
                title="Official Model Release",
                url="https://openai.com/release",
                source="OpenAI News",
                tier="model_api",
                lang="en",
                published_at=now - dt.timedelta(hours=1),
            )
        ]
        selected = select_top_candidates(articles, max_items=3)
        self.assertEqual(len(selected), 3)
        self.assertEqual(selected[0].source, "OpenAI News")


class TestFetcherAndTimezones(unittest.TestCase):
    def test_clean_html_strips_tags_scripts_and_truncates(self) -> None:
        raw = (
            "<p>Hello <b>World</b>!<script>alert(1)</script></p>"
            "&amp; &lt;em&gt;clean&lt;/em&gt; " + ("data " * 100)
        )
        cleaned = clean_html(raw, max_len=120)
        self.assertNotIn("<", cleaned)
        self.assertNotIn(">", cleaned)
        self.assertNotIn("alert(1)", cleaned)
        self.assertTrue(cleaned.endswith("…"))
        self.assertLessEqual(len(cleaned), 120)

    def test_clean_html_unescaped_markup(self) -> None:
        raw = "&lt;p&gt;Escaped &lt;a href=&quot;https://x.com&quot;&gt;link&lt;/a&gt; text&lt;/p&gt;"
        self.assertEqual(clean_html(raw), "Escaped link text")

    def test_time_window_nonstandard_date_and_per_source_cap(self) -> None:
        # 2026-12-28 08:00 UTC -> 2026-12-28 16:00 +0800
        cutoff = dt.datetime(2026, 12, 27, 8, 0, tzinfo=dt.timezone.utc)
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Test Feed</title>
          <item>
            <title>Old Item</title>
            <link>https://example.com/old</link>
            <pubDate>2026-12-25 10:00:00  +0800</pubDate>
            <description><![CDATA[<p>Too old.</p>]]></description>
          </item>
          <item>
            <title>Newest Item</title>
            <link>https://example.com/newest</link>
            <pubDate>2026-12-28 15:00:00  +0800</pubDate>
            <description><![CDATA[<p>Fresh <b>content</b>.</p>]]></description>
          </item>
          <item>
            <title>Second Item</title>
            <link>https://example.com/second</link>
            <pubDate>2026-12-28 11:00:00  +0800</pubDate>
            <description>Plain summary</description>
          </item>
          <item>
            <title>Third Item (dropped by cap)</title>
            <link>https://example.com/third</link>
            <pubDate>2026-12-28 09:00:00  +0800</pubDate>
            <description>Older than top 2</description>
          </item>
        </channel></rss>
        """
        src = SourceConfig(name="Test CN", url="https://example.com/feed", tier="media_cn", lang="zh", max_items=2)
        items, ok, err = parse_feed_content(xml, src, cutoff_utc=cutoff)
        self.assertTrue(ok)
        self.assertEqual(err, "")
        self.assertEqual([i.title for i in items], ["Newest Item", "Second Item"])
        self.assertEqual(items[0].summary, "Fresh content.")

    def test_shanghai_timezone_date_conversion(self) -> None:
        # 2026-12-27 18:30 UTC is already 2026-12-28 02:30 in Asia/Shanghai
        utc_dt = dt.datetime(2026, 12, 27, 18, 30, tzinfo=dt.timezone.utc)
        self.assertEqual(format_report_date(utc_dt, "Asia/Shanghai"), "2026-12-28")

    def test_fetch_single_source_isolates_403_and_bad_xml(self) -> None:
        cutoff = dt.datetime(2026, 12, 27, 0, 0, tzinfo=dt.timezone.utc)
        src = SourceConfig(name="Blocked", url="https://blocked.example/rss")

        def handler_403(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="Forbidden")

        with httpx.Client(transport=httpx.MockTransport(handler_403)) as client:
            items, ok, err = fetch_single_source(src, cutoff_utc=cutoff, max_retries=0, client=client)
        self.assertFalse(ok)
        self.assertEqual(items, [])
        self.assertIn("403", err)

        def handler_html(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html><body>Not RSS</body></html>")

        with httpx.Client(transport=httpx.MockTransport(handler_html)) as client:
            items, ok, err = fetch_single_source(src, cutoff_utc=cutoff, max_retries=0, client=client)
        self.assertFalse(ok)
        self.assertEqual(items, [])
        self.assertTrue(bool(err))


class TestSummarizerAndFallback(unittest.TestCase):
    def _sample_articles(self) -> list[Article]:
        now = dt.datetime(2026, 12, 28, 6, 0, tzinfo=dt.timezone.utc)
        return [
            Article(
                title="New API Pricing Cut",
                url="https://openai.com/pricing",
                source="OpenAI News",
                tier="model_api",
                lang="en",
                published_at=now,
                summary="Batch API cost halved.",
            ),
            Article(
                title="Agent MCP Workflow Guide",
                url="https://simonwillison.net/mcp",
                source="Simon Willison",
                tier="engineering",
                lang="en",
                published_at=now,
                summary="Practical agent orchestration.",
            ),
            Article(
                title="Shocking hype clickbait",
                url="https://noise.example/hype",
                source="Noise",
                tier="media",
                lang="en",
                published_at=now,
                summary="Pure opinion.",
            ),
        ]

    def test_extract_json_payload_handles_fences_and_prose(self) -> None:
        fenced = 'Sure! Here is the result:\n```json\n{"top_ids": [0], "items": []}\n```\nDone.'
        parsed = extract_json_payload(fenced)
        self.assertEqual(parsed["top_ids"], [0])

        wrapped = 'Output: {"items": [{"id": 0, "score": 5}]} trailing notes'
        parsed2 = extract_json_payload(wrapped)
        self.assertEqual(parsed2["items"][0]["score"], 5)

    def test_parse_llm_digest_filters_low_score_and_preserves_ground_truth_urls(self) -> None:
        articles = self._sample_articles()
        payload = {
            "top_ids": [0, 999],  # 999 invalid; should backfill from id=1
            "items": [
                {
                    "id": 0,
                    "score": 5,
                    "category": "模型与API",
                    "title_zh": "OpenAI API 降价",
                    "summary_zh": "A" * 100,  # exceeds 80 chars, should be clamped
                    "reason_zh": "直接降低批量推理成本。",
                    "url": "https://hallucinated.example/fake",  # must be ignored
                },
                {
                    "id": 1,
                    "score": 4,
                    "category": "Agent与开发实战",
                    "title_zh": "MCP Agent 编排实战",
                    "summary_zh": "给出可复现的多工具工作流模板。",
                    "reason_zh": "适合开发者直接复用。",
                },
                {
                    "id": 2,
                    "score": 2,
                    "category": "产品与商业",
                    "title_zh": "标题党观点",
                    "summary_zh": "噪音",
                },
            ],
        }
        digest = parse_llm_digest(payload, articles)
        self.assertFalse(digest.degraded)
        self.assertEqual(digest.kept_count, 2)
        self.assertEqual(digest.filtered_count, 1)
        self.assertEqual(len(digest.top3), 2)
        self.assertEqual(digest.top3[0].url, "https://openai.com/pricing")
        self.assertLessEqual(len(digest.top3[0].summary_zh), 80)
        self.assertEqual(set(digest.categories.keys()), set(CATEGORIES))

    def test_summarize_falls_back_when_key_missing_or_llm_fails(self) -> None:
        articles = self._sample_articles()
        no_key_cfg = Config(llm_api_key="", dry_run=False)
        res = summarize_articles(articles, no_key_cfg)
        self.assertTrue(res.degraded)
        self.assertIn("LLM_API_KEY", res.degrade_reason)

        dry_cfg = Config(llm_api_key="sk-test", dry_run=True)
        res_dry = summarize_articles(articles, dry_cfg)
        self.assertTrue(res_dry.degraded)
        self.assertIn("dry-run", res_dry.degrade_reason)

        fail_cfg = Config(llm_api_key="sk-test", llm_max_retries=1, dry_run=False)
        with patch("src.summarizer.OpenAI") as mock_openai, patch("src.summarizer.time.sleep"):
            mock_client = MagicMock()
            mock_client.chat.completions.create.side_effect = RuntimeError("API down")
            mock_openai.return_value = mock_client
            res_fail = summarize_articles(articles, fail_cfg)

        self.assertTrue(res_fail.degraded)
        self.assertIn("API down", res_fail.degrade_reason)
        self.assertEqual(mock_client.chat.completions.create.call_count, 2)


class TestNotifiersChunking(unittest.TestCase):
    def test_feishu_signature_and_chunking(self) -> None:
        ts = "1700000000"
        secret = "test_secret"
        expected = base64.b64encode(
            hmac.new(f"{ts}\n{secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(compute_feishu_sign(ts, secret), expected)

        long_md = "\n\n".join(f"### 章节 {i}\n" + ("中文内容测试" * 200) for i in range(10))
        chunks = split_feishu_content(long_md, max_bytes=2000)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.encode("utf-8")), 2000)
        self.assertIn("[1/", chunks[0])

    def test_telegram_chunking_and_html_escaping(self) -> None:
        long_text = "\n\n".join(f"Paragraph {i}: " + ("a" * 500) for i in range(12))
        chunks = split_telegram_message(long_text, max_chars=4000)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 4000)

        safe_html = _markdown_chunk_to_safe_html(
            "# 标题 <script>\n- **OpenAI & Meta** 发布 [原文链接](https://example.com/?a=1&b=2)"
        )
        self.assertIn("&lt;script&gt;", safe_html)
        self.assertIn("<b>OpenAI &amp; Meta</b>", safe_html)
        self.assertIn('<a href="https://example.com/?a=1&amp;b=2">原文链接</a>', safe_html)

    def test_wecom_strict_utf8_byte_limit(self) -> None:
        # Mix 3-byte CJK characters and 4-byte emojis
        long_md = "\n\n".join(f"## 板块 {i}\n" + ("硅基早报🚀" * 200) for i in range(8))
        chunks = split_by_utf8_bytes(long_md, max_bytes=4096)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.encode("utf-8")), 4096)


class TestReporterAndIndex(unittest.TestCase):
    def test_index_md_idempotent_and_newest_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index_path = Path(tmp) / "INDEX.md"
            update_index_md(index_path, "2026-12-26", summary_note="AI 精选 10 条")
            update_index_md(index_path, "2026-12-28", summary_note="AI 精选 12 条")
            update_index_md(index_path, "2026-12-27", summary_note="AI 精选 8 条")
            # Re-run same date multiple times
            update_index_md(index_path, "2026-12-28", summary_note="AI 精选 14 条")
            update_index_md(index_path, "2026-12-28", summary_note="AI 精选 14 条")

            text = index_path.read_text(encoding="utf-8")
            entry_lines = [line for line in text.splitlines() if line.startswith("- [")]
            self.assertEqual(len(entry_lines), 3)
            self.assertTrue(entry_lines[0].startswith("- [2026-12-28"))
            self.assertIn("14 条", entry_lines[0])
            self.assertTrue(entry_lines[1].startswith("- [2026-12-27"))
            self.assertTrue(entry_lines[2].startswith("- [2026-12-26"))

    def test_render_daily_markdown_degraded_and_ai_modes(self) -> None:
        now = dt.datetime(2026, 12, 28, 0, 17, tzinfo=dt.timezone.utc)
        articles = [
            Article(
                title="Test Release",
                url="https://example.com/release",
                source="OpenAI News",
                tier="model_api",
                lang="en",
                published_at=now,
                summary="Cleaned summary text.",
            )
        ]
        fetch_stats = FetchStats(total_sources=11, succeeded_sources=10, failed_sources=[("Foo", "HTTP 403")])
        from src.dedup import DedupStats

        dedup_stats = DedupStats(input_count=10, output_count=8)

        degraded = summarize_articles(articles, Config(dry_run=True))
        md_deg = render_daily_markdown(
            digest=degraded,
            fetch_stats=fetch_stats,
            dedup_stats=dedup_stats,
            report_date="2026-12-28",
            hours_window=24,
            generated_at_utc=now,
        )
        self.assertIn("降级模式", md_deg)
        self.assertIn("Foo", md_deg)
        self.assertIn("[原文链接](https://example.com/release)", md_deg)

        ai_digest = parse_llm_digest(
            {
                "top_ids": [0],
                "items": [
                    {
                        "id": 0,
                        "score": 5,
                        "category": "模型与API",
                        "title_zh": "测试模型发布",
                        "summary_zh": "定价下降 50%。",
                        "reason_zh": "显著降低调用成本。",
                    }
                ],
            },
            articles,
        )
        md_ai = render_daily_markdown(
            digest=ai_digest,
            fetch_stats=fetch_stats,
            dedup_stats=dedup_stats,
            report_date="2026-12-28",
            hours_window=24,
            generated_at_utc=now,
        )
        self.assertIn("## 今日必看 Top 3", md_ai)
        self.assertIn("### 模型与API", md_ai)
        self.assertIn("### Agent与开发实战", md_ai)
        self.assertIn("### 开源与多模态", md_ai)
        self.assertIn("### 产品与商业", md_ai)


if __name__ == "__main__":
    unittest.main()
