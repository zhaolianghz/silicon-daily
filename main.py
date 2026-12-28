"""CLI entrypoint for 硅基早报 (silicon-daily)."""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from pathlib import Path

from src.config import load_config, load_sources
from src.dedup import SeenStore, deduplicate_articles, select_top_candidates
from src.fetcher import fetch_all_sources
from src.notifiers import notify_all
from src.reporter import (
    format_report_date,
    render_daily_markdown,
    update_index_md,
    write_daily_report,
)
from src.summarizer import summarize_articles


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="silicon-daily",
        description="硅基早报：每日采集、过滤、总结并推送高信号 AI 新闻。",
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=None,
        help="覆盖 HOURS_WINDOW，抓取过去 N 小时内的文章（默认读取环境变量或 24）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="干跑模式：跳过 LLM 调用、不更新 seen.json 与 INDEX.md、不发送通知，仅生成本地预览报告",
    )
    parser.add_argument(
        "--no-push",
        action="store_true",
        help="跳过所有消息通道推送（仍会调用 LLM、写入日报、更新 seen.json 与 INDEX.md）",
    )
    return parser


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def run(args: argparse.Namespace) -> int:
    """Execute one complete silicon-daily pipeline run."""
    logger = logging.getLogger("silicon-daily")
    config = load_config(hours=args.hours, dry_run=args.dry_run, no_push=args.no_push)
    sources = load_sources(config.sources_file, enabled_only=True)

    now_utc = dt.datetime.now(dt.timezone.utc)
    report_date = format_report_date(now_utc, config.timezone)
    logger.info(
        "Starting silicon-daily for %s (window=%.1fh, enabled_sources=%d, dry_run=%s, no_push=%s)",
        report_date,
        config.hours_window,
        len(sources),
        config.dry_run,
        config.no_push,
    )

    if not sources:
        logger.warning("No enabled sources found in %s", config.sources_file)
        return 0

    raw_articles, fetch_stats = fetch_all_sources(
        sources,
        hours_window=config.hours_window,
        timeout=config.request_timeout,
        now_utc=now_utc,
    )

    seen_store = SeenStore(config.seen_file)
    seen_store.load()
    unique_articles, dedup_stats = deduplicate_articles(
        raw_articles,
        seen_store,
        title_threshold=config.dedup_title_threshold,
    )
    logger.info(
        "Fetch & dedup done: sources=%d/%d raw=%d dropped_seen=%d dropped_batch_url=%d dropped_title=%d unique=%d",
        fetch_stats.succeeded_sources,
        fetch_stats.total_sources,
        dedup_stats.input_count,
        dedup_stats.dropped_seen,
        dedup_stats.dropped_batch_url,
        dedup_stats.dropped_title_dup,
        dedup_stats.output_count,
    )

    if not unique_articles and not config.dry_run:
        logger.info("No new articles for %s; skipping report generation and notifications", report_date)
        return 0

    candidates = select_top_candidates(unique_articles, config.max_items)
    digest = summarize_articles(candidates, config)
    markdown = render_daily_markdown(
        digest=digest,
        fetch_stats=fetch_stats,
        dedup_stats=dedup_stats,
        report_date=report_date,
        hours_window=config.hours_window,
        generated_at_utc=now_utc,
        tz_name=config.timezone,
    )

    report_path: Path = write_daily_report(config.data_dir, report_date, markdown)
    logger.info("Daily report written to %s", report_path)

    if config.dry_run:
        logger.info("Dry-run complete: skipped seen.json, INDEX.md, and notifications")
        return 0

    # Persist cross-day dedup store (record all unique articles seen this run)
    for art in unique_articles:
        if art.url_hash:
            seen_store.mark_seen(art.url_hash, url=art.canonical_url or art.url, title=art.title, now_utc=now_utc)
    seen_store.save(retention_days=config.seen_retention_days, now_utc=now_utc)

    summary_note = (
        f"降级模式 · 保留 {digest.kept_count} 条"
        if digest.degraded
        else f"AI 精选 {digest.kept_count} 条"
    )
    update_index_md(config.index_file, report_date, summary_note=summary_note)
    logger.info("Updated %s and %s", config.seen_file, config.index_file)

    if config.no_push:
        logger.info("--no-push set; skipping all notification channels")
        return 0

    results = notify_all(config, markdown, report_date)
    if results:
        summary = ", ".join(f"{k}={'ok' if v else 'failed'}" for k, v in results.items())
        logger.info("Notification results: %s", summary)
    else:
        logger.info("No notification channels configured")

    return 0


def main() -> int:
    _configure_logging()
    parser = _build_parser()
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
