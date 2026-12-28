"""Optional notification dispatcher for Feishu, Telegram, and WeCom."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.notifiers.feishu import send_feishu
from src.notifiers.telegram import send_telegram
from src.notifiers.wecom import send_wecom

if TYPE_CHECKING:
    from src.config import Config

logger = logging.getLogger(__name__)


def notify_all(config: Config, markdown: str, report_date: str) -> dict[str, bool]:
    """Dispatch the generated daily report to all configured notification channels.

    Any single channel failure is caught and logged so archiving and Git commits proceed.
    """
    results: dict[str, bool] = {}

    if config.feishu_webhook_url:
        try:
            results["feishu"] = send_feishu(
                webhook_url=config.feishu_webhook_url,
                content=markdown,
                report_date=report_date,
                secret=config.feishu_webhook_secret,
            )
        except Exception as exc:
            logger.error("Feishu notification failed: %s", exc)
            results["feishu"] = False
    else:
        logger.debug("Feishu notifier not configured; skipping")

    if config.telegram_bot_token and config.telegram_chat_id:
        try:
            results["telegram"] = send_telegram(
                bot_token=config.telegram_bot_token,
                chat_id=config.telegram_chat_id,
                content=markdown,
            )
        except Exception as exc:
            logger.error("Telegram notification failed: %s", exc)
            results["telegram"] = False
    else:
        logger.debug("Telegram notifier not configured; skipping")

    if config.wecom_webhook_url:
        try:
            results["wecom"] = send_wecom(
                webhook_url=config.wecom_webhook_url,
                content=markdown,
            )
        except Exception as exc:
            logger.error("WeCom notification failed: %s", exc)
            results["wecom"] = False
    else:
        logger.debug("WeCom notifier not configured; skipping")

    return results
