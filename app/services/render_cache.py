"""Content-addressed cache for per-clip rendered segments (video-quality roadmap Release 4,
Phase 17).

Extends the same pattern this codebase already uses for downloaded stock footage
(cache_manager.py's storage/cache_videos/, keyed by md5(url)) one stage further down the
pipeline: the *rendered* clip that video._prepare_clip_for_slot produces (subclip, cover-crop
resize, per-clip color normalization, camera motion, cartoon style — everything EXCEPT the
crossfade transition, which is applied once across the whole sequence at the concat step, not
per clip, so it's not part of what gets cached here).

Re-rendering an unchanged segment (e.g. re-rendering after only editing the script, when
material selection and processing settings are unchanged) becomes a cache hit — a file copy —
instead of a full ffmpeg encode. Internal performance optimization, no dashboard surface: a
cache miss/read/write failure always degrades to "render it fresh," exactly like every other
optional signal in this codebase, and is never surfaced to the user.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from typing import Optional

from loguru import logger

from app.utils import utils

_CLIP_FILE_PATTERN = re.compile(r"^clip-[0-9a-f]{32}\.mp4$")
_META_FILE_PATTERN = re.compile(r"^clip-[0-9a-f]{32}\.json$")
_SECONDS_PER_DAY = 24 * 60 * 60


def render_cache_dir() -> str:
    """Returns the default rendered-clip cache directory, distinct from cache_videos/ (raw
    downloads) and a task's own clips/ directory (durable, per-task Edit-feature files)."""
    return os.path.realpath(utils.storage_dir("cache_render"))


def compute_cache_key(
    *,
    source_file_path: str,
    start_time: float,
    end_time: float,
    video_width: int,
    video_height: int,
    normalized_clip_speed: float,
    max_clip_duration: float,
    cartoon_style: Optional[str],
    motion_enabled: bool,
    color_grade_enabled: bool,
    quality_preset: str,
) -> str:
    """Stable hash of every input that changes _prepare_clip_for_slot's output for one subclip
    window. Uses the source file's size+mtime (not a full content hash — cheap, matches the
    "identity check" style material_cache.py already uses) alongside its path, so a source file
    replaced at the same path never silently reuses a stale render."""
    try:
        stat = os.stat(source_file_path)
        source_signature = f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        # Source file is already gone by the time we'd cache it — a signature that can never
        # match a real file's stat just means this key is effectively cache-miss-only, not an
        # error to raise over.
        source_signature = "missing"

    key_parts = "|".join(
        str(part)
        for part in (
            os.path.basename(source_file_path),
            source_signature,
            round(float(start_time), 3),
            round(float(end_time), 3),
            int(video_width),
            int(video_height),
            round(float(normalized_clip_speed), 3),
            round(float(max_clip_duration), 3),
            cartoon_style or "",
            bool(motion_enabled),
            bool(color_grade_enabled),
            quality_preset,
        )
    )
    return hashlib.md5(key_parts.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CachedClip:
    file_path: str
    duration: float
    width: int
    height: int


def get_cached_clip(cache_key: str) -> Optional[CachedClip]:
    """Returns the cached render for cache_key, or None on a miss / any read failure — never
    raises, a cache-read problem just means "render it fresh"."""
    cache_dir = render_cache_dir()
    clip_path = os.path.join(cache_dir, f"clip-{cache_key}.mp4")
    meta_path = os.path.join(cache_dir, f"clip-{cache_key}.json")
    if not os.path.isfile(clip_path) or not os.path.isfile(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        # Touch both files' mtimes on a hit so the age-based cleanup below treats a frequently
        # *reused* render as fresh, not just a frequently *written* one.
        now = time.time()
        os.utime(clip_path, (now, now))
        os.utime(meta_path, (now, now))
        return CachedClip(
            file_path=clip_path,
            duration=float(meta["duration"]),
            width=int(meta["width"]),
            height=int(meta["height"]),
        )
    except Exception as exc:
        logger.debug(f"failed to read cached render: key={cache_key}, error={exc}")
        return None


def store_cached_clip(
    cache_key: str, *, rendered_path: str, duration: float, width: int, height: int
) -> None:
    """Best-effort: copies rendered_path into the cache and writes its metadata sidecar.
    Atomic per-file (write to a .tmp path, then os.replace) so a concurrent reader never sees a
    half-written cache entry. Never raises — a cache WRITE failure (disk full, permissions) must
    not fail a render that has already succeeded."""
    try:
        cache_dir = render_cache_dir()
        os.makedirs(cache_dir, exist_ok=True)
        clip_path = os.path.join(cache_dir, f"clip-{cache_key}.mp4")
        meta_path = os.path.join(cache_dir, f"clip-{cache_key}.json")

        tmp_clip_path = f"{clip_path}.tmp-{os.getpid()}"
        shutil.copy2(rendered_path, tmp_clip_path)
        os.replace(tmp_clip_path, clip_path)

        tmp_meta_path = f"{meta_path}.tmp-{os.getpid()}"
        with open(tmp_meta_path, "w", encoding="utf-8") as f:
            json.dump({"duration": duration, "width": width, "height": height}, f)
        os.replace(tmp_meta_path, meta_path)
    except Exception as exc:
        logger.warning(f"failed to store cached render: key={cache_key}, error={exc}")


# storage/cache_render/ would otherwise grow unboundedly, same problem cache_videos/ already
# had — reuses the exact same "throttled, age-based" auto-clean shape as
# cache_manager.maybe_auto_clean_video_cache: any render-pipeline entry point can call this
# freely, but the directory only actually gets scanned once per interval.
_AUTO_CLEANUP_INTERVAL_SECONDS = 60 * 60
_AUTO_CLEANUP_MAX_AGE_DAYS = 30
_auto_cleanup_state_lock = threading.Lock()
_last_auto_cleanup_monotonic: float | None = None


def _clean_render_cache(max_age_days: int) -> None:
    cache_dir = render_cache_dir()
    now = time.time()
    try:
        entries = os.scandir(cache_dir)
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning(f"failed to scan render cache directory: path={cache_dir}, error={exc}")
        return

    deleted_count = 0
    with entries:
        for entry in entries:
            if not (
                _CLIP_FILE_PATTERN.fullmatch(entry.name)
                or _META_FILE_PATTERN.fullmatch(entry.name)
            ):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                stat_result = entry.stat(follow_symlinks=False)
                if stat_result.st_mtime >= now - max_age_days * _SECONDS_PER_DAY:
                    continue
                if os.path.islink(entry.path):
                    continue
                os.unlink(entry.path)
                deleted_count += 1
            except OSError as exc:
                logger.warning(
                    f"failed to delete render cache file: file={entry.name}, error={exc}"
                )
    if deleted_count:
        logger.info(f"cleaned {deleted_count} stale render cache file(s)")


def maybe_auto_clean_render_cache(
    *, max_age_days: int = _AUTO_CLEANUP_MAX_AGE_DAYS
) -> None:
    """Throttled auto-cleanup for storage/cache_render/ — only clears entries older than
    max_age_days (default 30, matching cache_videos' own default), and only actually scans the
    directory once per _AUTO_CLEANUP_INTERVAL_SECONDS regardless of how often this is called."""
    global _last_auto_cleanup_monotonic

    monotonic_now = time.monotonic()
    with _auto_cleanup_state_lock:
        if (
            _last_auto_cleanup_monotonic is not None
            and monotonic_now - _last_auto_cleanup_monotonic
            < _AUTO_CLEANUP_INTERVAL_SECONDS
        ):
            return
        _last_auto_cleanup_monotonic = monotonic_now

    try:
        _clean_render_cache(max_age_days)
    except Exception as exc:
        logger.warning(f"automatic render cache cleanup failed: {exc}")
