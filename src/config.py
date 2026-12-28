"""Configuration loading from environment variables, .env, YAML, and CLI flags."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent


def _parse_int(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid integer for %s=%r; using default %s", name, raw, default)
        return default
    if minimum is not None and value < minimum:
        logger.warning("%s=%s is below minimum %s; clamping", name, value, minimum)
        return minimum
    return value


def _parse_float(
    name: str,
    default: float,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid float for %s=%r; using default %s", name, raw, default)
        return default
    if minimum is not None and value < minimum:
        logger.warning("%s=%s is below minimum %s; clamping", name, value, minimum)
        return minimum
    if maximum is not None and value > maximum:
        logger.warning("%s=%s is above maximum %s; clamping", name, value, maximum)
        return maximum
    return value


@dataclass(slots=True)
class SourceConfig:
    """Single RSS/Atom feed definition from sources.yaml."""

    name: str
    url: str
    tier: str = "media"
    lang: str = "en"
    max_items: int = 8
    enabled: bool = True
    note: str = ""


@dataclass(slots=True)
class Config:
    """Runtime configuration resolved from environment and CLI arguments."""

    llm_api_key: str = ""
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    llm_timeout: float = 60.0
    llm_max_retries: int = 2

    hours_window: float = 24.0
    max_items: int = 45
    dedup_title_threshold: float = 0.78
    seen_retention_days: int = 30
    request_timeout: float = 15.0
    timezone: str = "Asia/Shanghai"

    feishu_webhook_url: str = ""
    feishu_webhook_secret: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    wecom_webhook_url: str = ""

    sources_file: Path = field(default_factory=lambda: BASE_DIR / "sources.yaml")
    data_dir: Path = field(default_factory=lambda: BASE_DIR / "data")

    dry_run: bool = False
    no_push: bool = False

    @property
    def seen_file(self) -> Path:
        return self.data_dir / "seen.json"

    @property
    def index_file(self) -> Path:
        return self.data_dir / "INDEX.md"


def load_config(
    *,
    hours: float | None = None,
    dry_run: bool = False,
    no_push: bool = False,
    env_file: Path | None = None,
) -> Config:
    """Load configuration from .env (if present), environment variables, and CLI overrides."""
    load_dotenv(dotenv_path=env_file or (BASE_DIR / ".env"), override=False)

    hours_window = _parse_float("HOURS_WINDOW", 24.0, minimum=0.5)
    if hours is not None:
        hours_window = max(0.5, float(hours))

    sources_env = os.getenv("SOURCES_FILE", "").strip()
    data_dir_env = os.getenv("DATA_DIR", "").strip()

    sources_file = Path(sources_env) if sources_env else BASE_DIR / "sources.yaml"
    data_dir = Path(data_dir_env) if data_dir_env else BASE_DIR / "data"

    return Config(
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip()
        or "https://api.openai.com/v1",
        llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
        llm_timeout=_parse_float("LLM_TIMEOUT", 60.0, minimum=5.0),
        llm_max_retries=_parse_int("LLM_MAX_RETRIES", 2, minimum=0),
        hours_window=hours_window,
        max_items=_parse_int("MAX_ITEMS", 45, minimum=1),
        dedup_title_threshold=_parse_float(
            "DEDUP_TITLE_THRESHOLD", 0.78, minimum=0.1, maximum=1.0
        ),
        seen_retention_days=_parse_int("SEEN_RETENTION_DAYS", 30, minimum=1),
        request_timeout=_parse_float("REQUEST_TIMEOUT", 15.0, minimum=2.0),
        timezone=os.getenv("TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai",
        feishu_webhook_url=os.getenv("FEISHU_WEBHOOK_URL", "").strip(),
        feishu_webhook_secret=os.getenv("FEISHU_WEBHOOK_SECRET", "").strip(),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        wecom_webhook_url=os.getenv("WECOM_WEBHOOK_URL", "").strip(),
        sources_file=sources_file,
        data_dir=data_dir,
        dry_run=dry_run,
        no_push=no_push,
    )


def load_sources(path: Path, *, enabled_only: bool = True) -> list[SourceConfig]:
    """Load source definitions from sources.yaml."""
    if not path.exists():
        raise FileNotFoundError(f"Sources configuration not found: {path}")

    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    items = raw.get("sources", []) if isinstance(raw, dict) else []
    sources: list[SourceConfig] = []

    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        url = str(item.get("url", "")).strip()
        if not name or not url:
            continue
        try:
            max_items = max(1, int(item.get("max_items", 8)))
        except (TypeError, ValueError):
            max_items = 8
        cfg = SourceConfig(
            name=name,
            url=url,
            tier=str(item.get("tier", "media")).strip() or "media",
            lang=str(item.get("lang", "en")).strip() or "en",
            max_items=max_items,
            enabled=bool(item.get("enabled", True)),
            note=str(item.get("note", "")).strip(),
        )
        if not enabled_only or cfg.enabled:
            sources.append(cfg)

    return sources
