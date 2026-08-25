"""Best-effort Telegram delivery for generated videos.

Sends a finished video to a configured Telegram chat via the Bot API's sendVideo
endpoint. This is a notification side-channel, not part of the generation pipeline's
success criteria — every function here swallows its own failures (missing config,
oversized file, network error, API error) and returns False rather than raising, so a
Telegram outage never breaks video generation that has already succeeded.
"""

from __future__ import annotations

import os

import requests
from loguru import logger

from app.config import config

API_URL = "https://api.telegram.org/bot{token}/{method}"
# Telegram Bot API's hard limit for files uploaded directly via sendVideo.
MAX_VIDEO_BYTES = 50 * 1024 * 1024


def _bot_token() -> str:
    return str(config.telegram.get("bot_token", "") or "").strip()


def _chat_id() -> str:
    return str(config.telegram.get("chat_id", "") or "").strip()


def is_configured() -> bool:
    return bool(_bot_token() and _chat_id())


def send_video(video_path: str, caption: str = "") -> bool:
    """Send a video file to the configured Telegram chat. Returns True on success,
    False on any failure — never raises."""
    if not is_configured():
        logger.debug(
            "telegram delivery skipped: bot_token/chat_id not configured "
            "(see [telegram] in config.toml)"
        )
        return False

    if not os.path.isfile(video_path):
        logger.warning(f"telegram delivery skipped: file not found: {video_path}")
        return False

    size = os.path.getsize(video_path)
    if size > MAX_VIDEO_BYTES:
        logger.warning(
            f"telegram delivery skipped: {video_path} is {size / 1024 / 1024:.1f}MB, "
            f"over the Bot API's {MAX_VIDEO_BYTES / 1024 / 1024:.0f}MB sendVideo limit"
        )
        return False

    url = API_URL.format(token=_bot_token(), method="sendVideo")
    try:
        with open(video_path, "rb") as f:
            resp = requests.post(
                url,
                data={"chat_id": _chat_id(), "caption": caption[:1024]},
                files={"video": (os.path.basename(video_path), f, "video/mp4")},
                timeout=(10, 180),
            )
        ok = resp.status_code == 200 and resp.json().get("ok")
        if not ok:
            logger.warning(f"telegram sendVideo failed: {resp.status_code} {resp.text[:300]}")
            return False
        logger.info(f"sent to telegram: {video_path}")
        return True
    except Exception as exc:
        logger.warning(f"telegram sendVideo error: {video_path}: {exc}")
        return False
