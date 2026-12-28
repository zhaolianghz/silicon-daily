"""OpenAI-compatible LLM scoring, filtering, Chinese summarization, and fallback."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from openai import OpenAI

from src.dedup import TIER_PRIORITY
from src.fetcher import clean_html

if TYPE_CHECKING:
    import datetime as dt
    from src.config import Config
    from src.fetcher import Article

logger = logging.getLogger(__name__)

CATEGORIES: tuple[str, ...] = (
    "模型与API",
    "Agent与开发实战",
    "开源与多模态",
    "产品与商业",
)

TIER_DISPLAY_LABELS: dict[str, str] = {
    "model_api": "模型与 API 官方源",
    "engineering": "工程与实战博客",
    "opensource": "开源与多模态生态",
    "product": "产品与新品动态",
    "research": "研究与论文快讯",
    "media": "海外科技媒体",
    "media_cn": "中文科技媒体",
}

SYSTEM_PROMPT = """你是「硅基早报」主编，读者是 AI 应用开发者、技术决策者与独立创业者。
请对输入的 AI 新闻候选列表逐条评估、过滤低信号噪音、归类并输出严格 JSON。

【打分口径（1-5 分）】
- 4-5 分（高信号，优先进 Top 3 或重点保留）：
  1. 新模型/新版本发布，尤其是包含 API 定价、免费额度、性能评测或接口弃用变动；
  2. 开源模型权重、端侧/量化小模型、多模态（视频/语音/3D/图像）实用新工具；
  3. AI 编程、Agent 编排、MCP/工作流实战教程或可复现工程案例；
  4. 有具体数据、定价模式或真实商业落地场景的新产品与行业案例。
- 3 分（有参考价值的常规动态，可保留）。
- 1-2 分（直接过滤丢弃）：
  1. 纯情绪观点、无事实增量的争论或“震惊/彻底颠覆”式标题党；
  2. 峰会/活动预告、课程广告、纯公关通稿；
  3. 只有摘要、缺乏工程或应用价值的冷门纯理论论文。

【分类要求】
每条保留条目（score >= 3）的 category 必须严格从以下 4 个值中选择一个：
- 模型与API
- Agent与开发实战
- 开源与多模态
- 产品与商业

【摘要与标题要求】
- title_zh：自然简洁的中文标题（保留 GPT/Claude/Gemini/MCP 等专有名词）。
- summary_zh：不超过 80 字的一句话干货摘要，优先写具体参数、价格、功能或数据，禁止空洞形容词。
- reason_zh：1 句话说明为什么值得看/核心影响（Top 3 必写，其他可简写或留空）。
- 严禁编造输入中不存在的新闻或链接；必须用输入条目的整数 id 引用。

【严格输出格式】
只输出 JSON 对象，不要包含任何多余说明或 Markdown 文字：
{
  "top_ids": [0, 2, 5],
  "items": [
    {
      "id": 0,
      "score": 5,
      "category": "模型与API",
      "title_zh": "...",
      "summary_zh": "...",
      "reason_zh": "..."
    }
  ]
}
被评为 1-2 分的条目仍可在 items 中返回 score: 1/2（系统会自动剔除），或直接不列入 items。"""


@dataclass(slots=True)
class SummaryItem:
    """Processed, AI-scored news item."""

    title_zh: str
    summary_zh: str
    score: int
    category: str
    reason_zh: str
    source: str
    url: str
    tier: str
    published_at: dt.datetime | None = None
    original_title: str = ""


@dataclass(slots=True)
class DigestResult:
    """Complete digest returned by summarizer (AI mode or degraded fallback)."""

    top3: list[SummaryItem] = field(default_factory=list)
    categories: dict[str, list[SummaryItem]] = field(
        default_factory=lambda: {cat: [] for cat in CATEGORIES}
    )
    degraded: bool = False
    degrade_reason: str = ""
    input_count: int = 0
    kept_count: int = 0
    filtered_count: int = 0
    raw_groups: dict[str, list[Article]] = field(default_factory=dict)


def extract_json_payload(raw_text: str) -> Any:
    """Parse JSON from raw model output, tolerating Markdown code fences and wrapper text."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty LLM response")

    # 1. Direct parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # 2. Markdown code block extraction (```json ... ``` or ``` ... ```)
    fence_matches = re.findall(r"```(?:json|JSON)?\s*(.*?)```", text, flags=re.S)
    for block in fence_matches:
        candidate = block.strip()
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue

    # 3. Extract outermost JSON object or array
    decoder = json.JSONDecoder()
    for start_char in ("{", "["):
        idx = text.find(start_char)
        while idx != -1:
            try:
                obj, _ = decoder.raw_decode(text, idx)
                return obj
            except json.JSONDecodeError:
                idx = text.find(start_char, idx + 1)

    raise ValueError("Could not extract valid JSON from LLM response")


def _normalize_category(raw: str, tier: str) -> str:
    value = (raw or "").strip()
    if value in CATEGORIES:
        return value
    lowered = value.lower()
    if "model" in lowered or "api" in lowered or "模型" in value:
        return "模型与API"
    if "agent" in lowered or "dev" in lowered or "开发" in value or "编程" in value:
        return "Agent与开发实战"
    if "open" in lowered or "multi" in lowered or "开源" in value or "多模态" in value:
        return "开源与多模态"
    if "product" in lowered or "business" in lowered or "产品" in value or "商业" in value:
        return "产品与商业"

    # Tier-based fallback mapping
    tier_map = {
        "model_api": "模型与API",
        "engineering": "Agent与开发实战",
        "opensource": "开源与多模态",
        "product": "产品与商业",
        "research": "模型与API",
        "media": "产品与商业",
        "media_cn": "产品与商业",
    }
    return tier_map.get(tier, "产品与商业")


def _clamp_summary(text: str, max_chars: int = 80) -> str:
    cleaned = clean_html(text, max_len=0)
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip("，。；;, ") + "…"


def _build_user_prompt(articles: list[Article]) -> str:
    records = []
    for idx, art in enumerate(articles):
        records.append(
            {
                "id": idx,
                "source": art.source,
                "tier": art.tier,
                "lang": art.lang,
                "title": art.title,
                "summary": art.summary,
            }
        )
    return (
        f"以下是 {len(records)} 条去重后的 AI 新闻候选（JSON 数组）。"
        "请严格按系统规则打分过滤并返回 JSON：\n\n"
        + json.dumps(records, ensure_ascii=False, indent=2)
    )


def parse_llm_digest(payload: Any, articles: list[Article]) -> DigestResult:
    """Validate LLM JSON payload, map ids back to ground-truth articles, and filter score < 3."""
    if isinstance(payload, list):
        raw_items = payload
        raw_top_ids: list[Any] = []
    elif isinstance(payload, dict):
        raw_items = payload.get("items", [])
        raw_top_ids = payload.get("top_ids", []) if isinstance(payload.get("top_ids"), list) else []
    else:
        raise ValueError(f"Unexpected JSON root type: {type(payload).__name__}")

    if not isinstance(raw_items, list):
        raise ValueError("LLM JSON field 'items' must be a list")

    by_id: dict[int, SummaryItem] = {}
    seen_ids: set[int] = set()
    kept_items: list[SummaryItem] = []

    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("id"))
        except (TypeError, ValueError):
            continue
        if idx < 0 or idx >= len(articles) or idx in seen_ids:
            continue
        seen_ids.add(idx)

        try:
            score = int(round(float(entry.get("score", 0))))
        except (TypeError, ValueError):
            score = 0

        if score < 3:
            continue
        score = min(5, max(3, score))

        art = articles[idx]
        title_zh = clean_html(str(entry.get("title_zh") or art.title), max_len=120) or art.title
        summary_zh = _clamp_summary(str(entry.get("summary_zh") or art.summary), max_chars=80)
        reason_zh = _clamp_summary(str(entry.get("reason_zh") or summary_zh), max_chars=120)
        category = _normalize_category(str(entry.get("category") or ""), art.tier)

        item = SummaryItem(
            title_zh=title_zh,
            summary_zh=summary_zh,
            score=score,
            category=category,
            reason_zh=reason_zh,
            source=art.source,
            url=art.url,
            tier=art.tier,
            published_at=art.published_at,
            original_title=art.title,
        )
        by_id[idx] = item
        kept_items.append(item)

    # Sort kept items by score desc, tier authority desc, recency desc
    kept_items.sort(
        key=lambda x: (
            x.score,
            TIER_PRIORITY.get(x.tier, 10),
            x.published_at.timestamp() if x.published_at else 0.0,
        ),
        reverse=True,
    )

    categories: dict[str, list[SummaryItem]] = {cat: [] for cat in CATEGORIES}
    for item in kept_items:
        categories[item.category].append(item)

    # Pick Top 3 from valid top_ids first, then backfill from highest-scored items
    top3: list[SummaryItem] = []
    top_urls: set[str] = set()
    for raw_id in raw_top_ids:
        try:
            idx = int(raw_id)
        except (TypeError, ValueError):
            continue
        item = by_id.get(idx)
        if item and item.url not in top_urls:
            top3.append(item)
            top_urls.add(item.url)
        if len(top3) >= 3:
            break

    if len(top3) < 3:
        for item in kept_items:
            if item.url not in top_urls:
                top3.append(item)
                top_urls.add(item.url)
            if len(top3) >= 3:
                break

    return DigestResult(
        top3=top3,
        categories=categories,
        degraded=False,
        degrade_reason="",
        input_count=len(articles),
        kept_count=len(kept_items),
        filtered_count=max(0, len(articles) - len(kept_items)),
    )


def build_degraded_digest(articles: list[Article], reason: str) -> DigestResult:
    """Fallback digest grouping cleaned raw articles by tier when LLM is unavailable/skipped."""
    ordered_tiers = ("model_api", "engineering", "opensource", "product", "research", "media", "media_cn")
    buckets: dict[str, list[Article]] = {}
    for art in articles:
        label = TIER_DISPLAY_LABELS.get(art.tier, art.tier or "其他")
        buckets.setdefault(label, []).append(art)

    ordered_groups: dict[str, list[Article]] = {}
    for tier in ordered_tiers:
        label = TIER_DISPLAY_LABELS[tier]
        if label in buckets:
            ordered_groups[label] = buckets.pop(label)
    for label, group in buckets.items():
        ordered_groups[label] = group

    return DigestResult(
        top3=[],
        categories={cat: [] for cat in CATEGORIES},
        degraded=True,
        degrade_reason=reason,
        input_count=len(articles),
        kept_count=len(articles),
        filtered_count=0,
        raw_groups=ordered_groups,
    )


def summarize_articles(articles: list[Article], config: Config) -> DigestResult:
    """Summarize and score articles via OpenAI-compatible API, falling back gracefully on failure."""
    if not articles:
        return build_degraded_digest([], reason="无新增候选条目")

    if config.dry_run:
        return build_degraded_digest(articles, reason="dry-run 模式（已跳过 LLM 调用）")

    if not config.llm_api_key:
        return build_degraded_digest(articles, reason="未配置 LLM_API_KEY")

    client = OpenAI(
        api_key=config.llm_api_key,
        base_url=config.llm_base_url,
        timeout=config.llm_timeout,
        max_retries=0,  # Handle retries explicitly so JSON errors are retried too
    )
    user_prompt = _build_user_prompt(articles)
    max_attempts = max(1, config.llm_max_retries + 1)
    last_error = ""

    for attempt in range(max_attempts):
        try:
            kwargs: dict[str, Any] = {
                "model": config.llm_model,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.2,
            }
            # Request strict JSON mode when supported; retry cleanly without it if endpoint rejects
            if attempt == 0:
                kwargs["response_format"] = {"type": "json_object"}

            resp = client.chat.completions.create(**kwargs)
            content = resp.choices[0].message.content or ""
            payload = extract_json_payload(content)
            digest = parse_llm_digest(payload, articles)
            logger.info(
                "LLM summarization succeeded: input=%d kept=%d filtered=%d",
                digest.input_count,
                digest.kept_count,
                digest.filtered_count,
            )
            return digest
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("LLM attempt %d/%d failed: %s", attempt + 1, max_attempts, last_error)
            if attempt < max_attempts - 1:
                time.sleep(1.5 * (attempt + 1))

    return build_degraded_digest(articles, reason=f"LLM 调用失败（已自动降级）：{last_error[:160]}")
