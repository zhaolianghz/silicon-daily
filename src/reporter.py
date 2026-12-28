"""Markdown daily report rendering and idempotent INDEX.md maintenance."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from src.summarizer import CATEGORIES

if TYPE_CHECKING:
    from src.dedup import DedupStats
    from src.fetcher import FetchStats
    from src.summarizer import DigestResult

INDEX_START_MARKER = "<!-- INDEX_START -->"
INDEX_END_MARKER = "<!-- INDEX_END -->"
_INDEX_ENTRY_RE = re.compile(r"^- \[(\d{4}-\d{2}-\d{2})([^\]]*)\]\((\d{4}-\d{2}-\d{2}\.md)\)(.*)$")


def to_local_datetime(dt_utc: dt.datetime, tz_name: str = "Asia/Shanghai") -> dt.datetime:
    """Convert a UTC (or naive UTC) datetime into the target IANA timezone."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=dt.timezone.utc)
    return dt_utc.astimezone(ZoneInfo(tz_name))


def format_report_date(dt_utc: dt.datetime, tz_name: str = "Asia/Shanghai") -> str:
    """Return YYYY-MM-DD date string in the report timezone (default Asia/Shanghai)."""
    return to_local_datetime(dt_utc, tz_name).strftime("%Y-%m-%d")


def _stars(score: int) -> str:
    clamped = max(1, min(5, int(score)))
    return "★" * clamped + "☆" * (5 - clamped)


def render_daily_markdown(
    *,
    digest: DigestResult,
    fetch_stats: FetchStats,
    dedup_stats: DedupStats,
    report_date: str,
    hours_window: float,
    generated_at_utc: dt.datetime,
    tz_name: str = "Asia/Shanghai",
) -> str:
    """Render the full daily digest Markdown report."""
    local_ts = to_local_datetime(generated_at_utc, tz_name)
    hours_label = f"{int(hours_window)}" if float(hours_window).is_integer() else f"{hours_window:.1f}"

    lines: list[str] = [
        f"# 硅基早报 · {report_date}",
        "",
        f"> 时间窗口：过去 {hours_label} 小时 ｜ 生成时间：{local_ts.strftime('%Y-%m-%d %H:%M')} ({tz_name})",
        "",
    ]

    if digest.degraded:
        lines.extend(
            [
                f"> **⚠️ 降级模式**：{digest.degrade_reason}。以下为采集、清洗并去重后的分层原始资讯。",
                "",
            ]
        )
        if not digest.raw_groups:
            lines.extend(["*本期时间窗口内暂无新增资讯。*", ""])
        else:
            for group_label, items in digest.raw_groups.items():
                lines.append(f"## {group_label}")
                lines.append("")
                for art in items:
                    summary_part = f" — {art.summary}" if art.summary else ""
                    lines.append(
                        f"- **{art.title}**{summary_part} ｜来源：{art.source}｜[原文链接]({art.url})"
                    )
                lines.append("")
    else:
        lines.extend(["## 今日必看 Top 3", ""])
        if not digest.top3:
            lines.extend(["*今日暂无达到 Top 3 阈值的条目。*", ""])
        else:
            for idx, item in enumerate(digest.top3, start=1):
                lines.append(
                    f"{idx}. **{item.title_zh}**（{item.score}/5 `{_stars(item.score)}`）"
                    f"｜来源：{item.source}｜[原文链接]({item.url})"
                )
                reason = item.reason_zh or item.summary_zh
                if reason:
                    lines.append(f"   - {reason}")
            lines.append("")

        lines.extend(["## 分类简报", ""])
        for cat in CATEGORIES:
            lines.append(f"### {cat}")
            lines.append("")
            items = digest.categories.get(cat, [])
            if not items:
                lines.append("- *今日暂无入选条目*")
            else:
                for item in items:
                    summary_part = f" — {item.summary_zh}" if item.summary_zh else ""
                    lines.append(
                        f"- **{item.title_zh}**（{item.score}/5 `{_stars(item.score)}`）"
                        f"{summary_part} ｜来源：{item.source}｜[原文链接]({item.url})"
                    )
            lines.append("")

    # Bottom stats line
    failed_note = ""
    if fetch_stats.failed_sources:
        failed_names = "、".join(name for name, _ in fetch_stats.failed_sources)
        failed_note = f"（失败/跳过 {len(fetch_stats.failed_sources)} 个：{failed_names}）"

    lines.extend(
        [
            "---",
            "",
            (
                f"**本期统计**：抓取源 {fetch_stats.succeeded_sources}/{fetch_stats.total_sources}{failed_note}"
                f" ｜ 窗口初筛 {dedup_stats.input_count} 条"
                f" ｜ 去重后 {dedup_stats.output_count} 条（送入 AI {digest.input_count} 条）"
                f" ｜ {'降级保留' if digest.degraded else 'AI 精选保留'} {digest.kept_count} 条"
                f" ｜ 过滤低信号 {digest.filtered_count} 条"
            ),
            "",
        ]
    )

    return "\n".join(lines)


def write_daily_report(data_dir: Path, report_date: str, markdown: str) -> Path:
    """Write data/YYYY-MM-DD.md atomically (idempotent overwrite)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / f"{report_date}.md"
    tmp_path = target.with_suffix(".md.tmp")
    tmp_path.write_text(markdown, encoding="utf-8")
    tmp_path.replace(target)
    return target


def update_index_md(index_path: Path, report_date: str, *, summary_note: str = "") -> None:
    """Idempotently prepend/update report_date at the top of data/INDEX.md (newest first)."""
    index_path.parent.mkdir(parents=True, exist_ok=True)

    header = (
        "# 硅基早报 · 历史日报索引\n\n"
        "> 每日自动采集、过滤、总结高信号 AI 新闻。以下按日期倒序排列：\n\n"
    )
    existing_entries: dict[str, str] = {}

    if index_path.exists():
        content = index_path.read_text(encoding="utf-8")
        for line in content.splitlines():
            match = _INDEX_ENTRY_RE.match(line.strip())
            if match:
                date_key = match.group(1)
                existing_entries[date_key] = line.strip()

    suffix = f" — {summary_note}" if summary_note else ""
    existing_entries[report_date] = f"- [{report_date} 硅基早报]({report_date}.md){suffix}"

    sorted_lines = [existing_entries[d] for d in sorted(existing_entries.keys(), reverse=True)]
    body = "\n".join(sorted_lines)
    new_content = (
        f"{header}{INDEX_START_MARKER}\n"
        f"{body}\n"
        f"{INDEX_END_MARKER}\n"
    )
    tmp_path = index_path.with_suffix(".md.tmp")
    tmp_path.write_text(new_content, encoding="utf-8")
    tmp_path.replace(index_path)
