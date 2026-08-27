import itertools
import io
import os
import random
import gc
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import uuid
from contextlib import ExitStack, redirect_stdout
from functools import lru_cache
from typing import List, Optional, Tuple
from loguru import logger
import numpy as np
from moviepy import (
    AudioFileClip,
    CompositeAudioClip,
    CompositeVideoClip,
    ImageClip,
    TextClip,
    VideoFileClip,
    afx,
)
from moviepy.video.tools.subtitles import SubtitlesClip
from PIL import Image, ImageDraw, ImageFont
import re as _re
import arabic_reshaper
from bidi.algorithm import get_display as _bidi_get_display

from app.config import config
from app.models import const
from app.models.schema import (
    MaterialInfo,
    VideoAspect,
    VideoCartoonStyle,
    VideoConcatMode,
    VideoParams,
    VideoTransitionMode,
)
from app.services import bgm as bgm_service
from app.services import logo as logo_service
from app.services import render_cache
from app.services.utils import ffmpeg_filters, video_effects
from app.utils import file_security, utils

class SubClippedVideoClip:
    def __init__(
        self,
        file_path,
        start_time=None,
        end_time=None,
        width=None,
        height=None,
        duration=None,
        source_file_path=None,
    ):
        self.file_path = file_path
        self.start_time = start_time
        self.end_time = end_time
        self.width = width
        self.height = height
        self.source_file_path = source_file_path or file_path
        if duration is None:
            self.duration = end_time - start_time
        else:
            self.duration = duration

    def __str__(self):
        return f"SubClippedVideoClip(file_path={self.file_path}, start_time={self.start_time}, end_time={self.end_time}, duration={self.duration}, width={self.width}, height={self.height})"


audio_codec = "aac"
# Docker 里的 ffmpeg/AAC 组合在默认配置下更容易出现音频质量波动，
# 这里显式抬高音频码率，避免成片阶段因为默认值过低而引入明显失真。
audio_bitrate = "192k"
fps = 30
# FFmpeg 按帧率拼接/转码时，最终时长可能比 MoviePy 读到的理论时长短几十毫秒。
# 这里给视频素材多留一个很小的安全余量，避免音频末尾因为帧舍入出现黑屏、
# 卡顿或最后一小段旁白没有画面的情况。
_VIDEO_DURATION_SAFETY_MARGIN = 0.1
_MIN_MATERIAL_DIMENSION = 480
# 消息类应用和部分编码器会把画面尺寸向下取整，例如 WhatsApp 会把 9:16 的
# 素材压成 478x850，比 480 少两个像素。直接按 480 硬卡会让这类素材全部被
# 丢弃，最终以 "no valid materials found" 整体失败。这里留一个很小的容差，
# 既能放行仅仅因为取整而略低于阈值的素材，也仍然能挡住真正的低清素材。
_MIN_DIMENSION_TOLERANCE = 10
_DEFAULT_VIDEO_CODEC = "libx264"
_SUPPORTED_VIDEO_CODECS = (
    "libx264",
    "h264_nvenc",
    "h264_amf",
    "h264_qsv",
    "h264_mf",
    "h264_videotoolbox",
)
_runtime_disabled_video_codecs = set()


def _get_required_video_duration(audio_duration: float) -> float:
    """
    返回视频素材拼接的目标时长。

    使用场景：合成视频时需要素材时长覆盖旁白音频。只做到“刚好等于”
    音频时长时，FFmpeg 可能因为帧率舍入让最终视频略短，因此统一加一个
    轻量余量。函数独立出来，便于测试和后续按实际反馈调整余量大小。
    """
    return max(0.0, float(audio_duration) + _VIDEO_DURATION_SAFETY_MARGIN)


def is_material_resolution_acceptable(width: int, height: int) -> bool:
    """
    判断素材分辨率是否足够用于合成。

    标称最小值是 480x480，但允许比它低 `_MIN_DIMENSION_TOLERANCE` 个像素，
    以兼容编码器/消息应用向下取整导致的尺寸（例如 WhatsApp 的 478x850）。
    """
    min_dimension = _MIN_MATERIAL_DIMENSION - _MIN_DIMENSION_TOLERANCE
    return width >= min_dimension and height >= min_dimension


def _prioritize_unique_source_clips(
    subclipped_items: List[SubClippedVideoClip],
    concat_mode: VideoConcatMode,
) -> List[SubClippedVideoClip]:
    """
    优先让每个源素材只出现一次，降低成片里同一素材反复出现的概率。

    线上素材经常会遇到“一个长视频被切成多个短片段”的情况。旧逻辑在
    random 模式下直接打乱所有短片段，导致同一个源视频的多个切片可能
    分布在开头和中间，用户会感知为素材重复。本函数只调整片段顺序：
    先放每个源文件里最长的一个片段，剩余片段作为兜底；当素材总时长不足时，
    仍然允许后续片段补齐音频长度，避免破坏视频生成成功率。优先选择最长
    片段是为了避免随机选中视频尾部的零碎短片段，导致明明有足够素材却过早复用。
    """
    if not subclipped_items:
        return []

    concat_mode_value = getattr(concat_mode, "value", concat_mode)
    if concat_mode_value != VideoConcatMode.random.value:
        return subclipped_items

    grouped_items: dict[str, list[SubClippedVideoClip]] = {}
    for item in subclipped_items:
        grouped_items.setdefault(item.source_file_path, []).append(item)

    primary_items = []
    overflow_items = []
    for items in grouped_items.values():
        primary_item = max(items, key=lambda item: item.duration)
        primary_items.append(primary_item)
        overflow_items.extend(item for item in items if item is not primary_item)

    random.shuffle(primary_items)
    random.shuffle(overflow_items)
    logger.info(
        "prioritized unique video materials, "
        f"sources: {len(grouped_items)}, "
        f"primary clips: {len(primary_items)}, "
        f"fallback clips: {len(overflow_items)}"
    )
    return primary_items + overflow_items


def get_ffmpeg_binary():
    """
    兼容历史上直接从 video 服务读取 FFmpeg 路径的调用方。

    真正的解析逻辑已经抽到 `app.utils.utils.get_ffmpeg_binary()`，视频、语音
    和后续新增链路都应复用同一套优先级；这里保留薄包装，避免外部脚本或
    旧测试直接导入 `app.services.video.get_ffmpeg_binary` 时出现 AttributeError。
    """
    return utils.get_ffmpeg_binary()


def _get_configured_video_codec() -> str:
    """
    读取用户配置的视频编码器。

    该配置面向高级用户，用于尝试启用 NVENC/AMF/QSV/VideoToolbox 等硬件
    编码。这里刻意只允许固定白名单，避免开放任意 FFmpeg 参数后，用户填错
    参数导致输出格式不可控，甚至让生成任务在后续阶段才失败。
    """
    configured_codec = str(
        config.app.get("video_codec", _DEFAULT_VIDEO_CODEC) or _DEFAULT_VIDEO_CODEC
    ).strip()
    if configured_codec not in _SUPPORTED_VIDEO_CODECS:
        logger.warning(
            f"unsupported video codec configured: {configured_codec}, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}"
        )
        return _DEFAULT_VIDEO_CODEC
    return configured_codec


@lru_cache(maxsize=16)
def _ffmpeg_encoder_exists(ffmpeg_binary: str, codec: str) -> bool:
    """
    检查当前 FFmpeg 是否声明支持指定编码器。

    这只能证明 FFmpeg 编译时包含该 encoder，不能证明当前机器硬件和驱动
    一定可用。因此实际编码失败时仍会再回退到 libx264。
    """
    try:
        result = subprocess.run(
            [ffmpeg_binary, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning(
            "failed to inspect ffmpeg encoders, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}: {str(exc)}"
        )
        return False

    if result.returncode != 0:
        logger.warning(
            "failed to inspect ffmpeg encoders, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}: {(result.stderr or result.stdout or '').strip()}"
        )
        return False
    return codec in result.stdout


def _get_effective_video_codec(preferred_codec: str | None = None) -> str:
    """
    返回本次实际使用的视频编码器。

    用户选择硬件编码器时，先做 FFmpeg encoder 列表检测；如果本进程里已经
    实际编码失败过，也直接回退，避免一个任务里每个片段都重复失败。
    """
    selected_codec = preferred_codec or _get_configured_video_codec()
    if selected_codec == _DEFAULT_VIDEO_CODEC:
        return _DEFAULT_VIDEO_CODEC

    if selected_codec in _runtime_disabled_video_codecs:
        logger.warning(
            f"video codec {selected_codec} was disabled after a runtime failure, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}"
        )
        return _DEFAULT_VIDEO_CODEC

    ffmpeg_binary = utils.get_ffmpeg_binary()
    if not _ffmpeg_encoder_exists(ffmpeg_binary, selected_codec):
        logger.warning(
            f"ffmpeg encoder {selected_codec} is not available, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}"
        )
        return _DEFAULT_VIDEO_CODEC

    return selected_codec


def _disable_runtime_video_codec(codec: str, reason: str):
    if codec == _DEFAULT_VIDEO_CODEC:
        return
    _runtime_disabled_video_codecs.add(codec)
    logger.warning(
        f"video codec {codec} failed, fallback to {_DEFAULT_VIDEO_CODEC}. "
        f"reason: {reason}"
    )


def _get_temp_audio_dir(output_dir: str) -> str:
    """
    Return the directory to use for MoviePy's temporary audio file.

    On Windows, Windows Defender can lock files written to the task output
    directory while scanning them, causing MoviePy to fail with a
    PermissionError (WinError 32) on the TEMP_MPY_wvf_snd temp file and
    leaving the final MP4 at 0 bytes.  Using the system temp directory
    sidesteps the scan without changing behaviour on other platforms.

    On Linux/macOS/Docker the output directory is returned unchanged so
    existing behaviour is preserved.
    """
    if sys.platform == "win32":
        return tempfile.gettempdir()
    return output_dir


def _duck_bgm_clip(
    bgm_clip, speech_windows: List[Tuple[float, float]], output_dir: str
) -> str | None:
    """
    Render bgm_clip (already volume-scaled/faded/looped to the video's full length) to a
    temp file and duck it under the given narration windows via ffmpeg.

    Ducking must run against the POST-loop, full-video-length audio: speech_windows are
    absolute video-timeline positions, and the raw bgm source file is often much shorter
    than that before AudioLoop repeats it. Returns the ducked file's path, or None if
    there's nothing to duck or the ffmpeg pass fails — the caller then keeps using the
    flat-volume bgm_clip unchanged. Never raises: audio mastering degrades, it doesn't
    break the render.
    """
    duck_filter = ffmpeg_filters.build_ducking_filter(
        ffmpeg_filters.merge_speech_windows(speech_windows)
    )
    if not duck_filter:
        return None

    rendered_path = os.path.join(output_dir, f".bgm-prelim-{uuid.uuid4().hex}.wav")
    ducked_path = os.path.join(output_dir, f".bgm-ducked-{uuid.uuid4().hex}.wav")
    try:
        bgm_clip.write_audiofile(rendered_path, logger=None)
        command = [
            utils.get_ffmpeg_binary(),
            "-y",
            "-i",
            rendered_path,
            "-af",
            duck_filter,
            ducked_path,
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            logger.warning(
                "failed to duck BGM audio, using flat volume instead: "
                f"{(result.stderr or result.stdout or '').strip()[:300]}"
            )
            delete_files(ducked_path)
            return None
        return ducked_path
    except Exception as e:
        logger.warning(f"failed to duck BGM audio, using flat volume instead: {str(e)}")
        delete_files(ducked_path)
        return None
    finally:
        delete_files(rendered_path)


def _apply_audio_mastering(video_file: str, threads: int = 2) -> Optional[float]:
    """
    Post-process the final muxed output: two-pass loudnorm (EBU R128, ~-14 LUFS) plus a
    safety limiter on its audio track, remuxed with the untouched video stream via
    stream copy (-c:v copy, no re-encode).

    Runs after the render has already succeeded, so any failure here (no audio stream,
    ffmpeg error, etc.) must leave the existing output file alone rather than losing a
    finished render over a mastering step — never raises.

    Returns the achieved integrated loudness (LUFS) reported by the apply pass's own JSON
    output, or None if mastering failed or that value couldn't be parsed — the Render Quality
    Report (roadmap Phase 10) surfaces this as an informational warning when it lands far from
    LOUDNORM_TARGET_I.
    """
    ffmpeg_binary = utils.get_ffmpeg_binary()
    temp_output = f"{video_file}.mastered.mp4"
    try:
        measure_command = [
            ffmpeg_binary,
            "-i",
            video_file,
            "-af",
            ffmpeg_filters.build_loudnorm_measure_filter(),
            "-f",
            "null",
            "-",
        ]
        measure_result = subprocess.run(
            measure_command, capture_output=True, text=True, check=False
        )
        measured = ffmpeg_filters.parse_loudnorm_measurement(measure_result.stderr or "")

        apply_command = [
            ffmpeg_binary,
            "-y",
            "-i",
            video_file,
            "-af",
            ffmpeg_filters.build_loudnorm_apply_filter(measured),
            "-c:v",
            "copy",
            "-threads",
            str(threads or 2),
            temp_output,
        ]
        apply_result = subprocess.run(
            apply_command, capture_output=True, text=True, check=False
        )
        if apply_result.returncode != 0:
            logger.warning(
                "audio mastering pass failed, keeping unmastered output: "
                f"{(apply_result.stderr or '').strip()[:300]}"
            )
            delete_files(temp_output)
            return None
        os.replace(temp_output, video_file)

        achieved = ffmpeg_filters.parse_loudnorm_measurement(apply_result.stderr or "")
        if achieved:
            try:
                return float(achieved["output_i"])
            except (KeyError, TypeError, ValueError):
                return None
        return None
    except Exception as e:
        logger.warning(f"audio mastering pass failed, keeping unmastered output: {str(e)}")
        delete_files(temp_output)
        return None


def _fallback_write_videofile(clip, output_file: str, failed_codec: str, reason: str, **kwargs):
    """
    硬件编码失败后用 libx264 重试，只有重试成功才禁用该硬件编码器。

    Windows 上 FFmpeg 失败原因比较复杂：可能是显卡/驱动不支持，也可能是输出
    文件被占用、目录权限、杀软拦截等通用 IO 问题。只有 libx264 能成功写出时，
    才能判断原始失败大概率来自硬件编码器本身，避免误伤后续任务。
    """
    clip.write_videofile(output_file, codec=_DEFAULT_VIDEO_CODEC, **kwargs)
    _disable_runtime_video_codec(failed_codec, reason)
    return _DEFAULT_VIDEO_CODEC


def _write_videofile_with_codec_fallback(clip, output_file: str, codec: str, **kwargs):
    """
    使用指定编码器写出视频，失败时自动用 libx264 重试一次。

    硬件编码器是否可用不仅取决于 FFmpeg，还取决于显卡、驱动和当前运行环境。
    生成任务不能因为高级编码器不可用而整体失败，所以这里把回退集中处理。
    """
    effective_codec = _get_effective_video_codec(codec)
    try:
        clip.write_videofile(output_file, codec=effective_codec, **kwargs)
        return effective_codec
    except Exception as exc:
        if effective_codec == _DEFAULT_VIDEO_CODEC:
            raise
        return _fallback_write_videofile(
            clip,
            output_file,
            failed_codec=effective_codec,
            reason=str(exc),
            **kwargs,
        )


def _escape_ffmpeg_concat_path(file_path: str) -> str:
    # concat demuxer 使用单引号包裹路径，路径中的单引号需要先转义。
    return file_path.replace("'", "'\\''")


def _format_ffmpeg_concat_path(file_path: str) -> str:
    """
    生成 concat demuxer 文件列表中的路径。

    FFmpeg 官方文档要求 concat list 中的特殊字符和空格需要转义；Windows
    绝对路径里的反斜杠也容易被解析成转义字符。这里统一转成正斜杠形式，
    让 `C:\\Users\\...` 变成 `C:/Users/...`，再处理单引号，兼容 macOS/Linux。
    """
    absolute_path = os.path.abspath(file_path)
    return _escape_ffmpeg_concat_path(absolute_path.replace("\\", "/"))


def concat_video_clips_with_ffmpeg(
    clip_files: List[str],
    output_file: str,
    threads: int,
    output_dir: str,
    max_duration: float | None = None,
    video_filter: str = "",
    quality_preset: str = ffmpeg_filters.QUALITY_PRESET_BALANCED,
):
    concat_list_file = os.path.join(output_dir, "ffmpeg-concat-list.txt")
    with open(concat_list_file, "w", encoding="utf-8") as fp:
        for clip_file in clip_files:
            fp.write(f"file '{_format_ffmpeg_concat_path(clip_file)}'\n")

    def build_command(codec: str) -> list[str]:
        command = [
            utils.get_ffmpeg_binary(),
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            concat_list_file,
            "-c:v",
            codec,
            "-threads",
            str(threads or 2),
            "-pix_fmt",
            "yuv420p",
        ]
        # Encode speed/quality (roadmap Phase 6/11) — this path already re-encodes (never a
        # stream copy), so -preset/-crf ride along for free, same as the shared grade below.
        command.extend(ffmpeg_filters.build_encode_quality_args(quality_preset))
        if video_filter:
            # This path already re-encodes (never a stream copy), so the shared grade (roadmap
            # Phase 4 step 2) is effectively free here — no extra decode/encode pass needed.
            command.extend(["-vf", video_filter])
        if max_duration is not None and max_duration > 0:
            command.extend(["-t", f"{max_duration:.3f}"])
        command.append(output_file)
        return command

    def run_concat(codec: str):
        command = build_command(codec)
        # 使用 ffmpeg 只做一次串联与编码，避免 MoviePy 逐段合并时反复重编码，
        # 从而降低画质劣化与颜色偏移风险。
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            error_message = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(error_message or "ffmpeg concat failed")
        return codec

    try:
        effective_codec = _get_effective_video_codec()
        try:
            return run_concat(effective_codec)
        except Exception as exc:
            if effective_codec == _DEFAULT_VIDEO_CODEC:
                raise
            result_codec = run_concat(_DEFAULT_VIDEO_CODEC)
            _disable_runtime_video_codec(effective_codec, str(exc))
            return result_codec
    finally:
        delete_files(concat_list_file)


def xfade_concat_video_clips_with_ffmpeg(
    clip_files: List[str],
    clip_durations: List[float],
    transition_mode: str,
    transition_duration: float,
    output_file: str,
    threads: int,
    output_dir: str,
    max_duration: float | None = None,
    video_filter: str = "",
    quality_preset: str = ffmpeg_filters.QUALITY_PRESET_BALANCED,
):
    """Joins clip_files with real xfade crossfades instead of the `concat` demuxer's hard cuts
    — video-quality roadmap Phase 1. Every clip already has its final on-screen look
    (_prepare_clip_for_slot no longer bakes a transition into it), so this is the one place a
    transition actually gets applied, and it's a genuine cross-dissolve between adjacent clips'
    pixels rather than two independent fade-to-black effects either side of a hard cut.

    Requires len(clip_files) == len(clip_durations) >= 2 — combine_videos() already only calls
    this when there's more than one clip; a single clip has nothing to cross-fade into.
    """
    if len(clip_files) != len(clip_durations):
        raise ValueError("clip_files and clip_durations must be the same length")

    boundary_count = len(clip_files) - 1
    transitions = ffmpeg_filters.pick_boundary_transitions(transition_mode, boundary_count)
    effective_durations = ffmpeg_filters.clamp_transition_durations(
        clip_durations, transition_duration
    )
    filter_complex, output_label = ffmpeg_filters.build_xfade_filter_complex(
        clip_durations, transitions, effective_durations
    )
    # Shared grade + grain (roadmap Phase 4 step 2): one more stage chained onto the xfade
    # graph's own final label, so it's applied once across the whole assembled video rather
    # than per clip.
    filter_complex, output_label = ffmpeg_filters.append_output_filter(
        filter_complex, output_label, video_filter
    )

    def build_command(codec: str) -> list[str]:
        command = [utils.get_ffmpeg_binary(), "-y"]
        for clip_file in clip_files:
            command.extend(["-i", clip_file])
        command.extend(
            [
                "-filter_complex",
                filter_complex,
                "-map",
                f"[{output_label}]",
                "-c:v",
                codec,
                "-threads",
                str(threads or 2),
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
            ]
        )
        # Encode speed/quality (roadmap Phase 6/11) — same -preset/-crf args as the hard-cut
        # concat path.
        command.extend(ffmpeg_filters.build_encode_quality_args(quality_preset))
        if max_duration is not None and max_duration > 0:
            command.extend(["-t", f"{max_duration:.3f}"])
        command.append(output_file)
        return command

    def run_concat(codec: str):
        command = build_command(codec)
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            error_message = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(error_message or "ffmpeg xfade concat failed")
        return codec

    effective_codec = _get_effective_video_codec()
    try:
        return run_concat(effective_codec)
    except Exception as exc:
        if effective_codec == _DEFAULT_VIDEO_CODEC:
            raise
        result_codec = run_concat(_DEFAULT_VIDEO_CODEC)
        _disable_runtime_video_codec(effective_codec, str(exc))
        return result_codec


def _sanitize_image_file(image_path: str) -> str:
    # 某些本地图片虽然能被 Pillow 打开，但会因为损坏的 EXIF/eXIf 元数据导致
    # ImageClip 在解析阶段直接抛异常。这里重新导出一份“干净图片”，把坏元数据剥离掉。
    image_root, _ = os.path.splitext(image_path)
    sanitized_path = f"{image_root}.sanitized.png"

    with Image.open(image_path) as image:
        image.load()
        # 统一导出为 PNG，避免 JPEG/PNG 不同元数据路径继续把坏块带过去。
        cleaned_image = Image.new(image.mode, image.size)
        cleaned_image.putdata(list(image.getdata()))
        cleaned_image.save(sanitized_path)

    return sanitized_path


def _cover_crop_image_file(image_path: str, width: int, height: int) -> str:
    """Resizes+center-crops an image to exactly fill width x height (cover, not contain) and
    saves it as a normalized copy — same "re-export a clean file" shape as
    _sanitize_image_file. Needed because ImageClip/CompositeVideoClip below don't force a
    target size on their own: a source image whose native aspect ratio doesn't match the
    project's video_aspect would otherwise render letterboxed (blank bars, image centered at
    its own aspect) instead of full-bleed — this bit visibly for Canva-sourced material,
    whose native aspect is whatever the original upload was, not necessarily 9:16."""
    image_root, _ = os.path.splitext(image_path)
    filled_path = f"{image_root}.filled.png"

    with Image.open(image_path) as image:
        image = image.convert("RGB")
        src_width, src_height = image.size
        scale = max(width / src_width, height / src_height)
        scaled_width = max(width, round(src_width * scale))
        scaled_height = max(height, round(src_height * scale))
        resized = image.resize((scaled_width, scaled_height), Image.LANCZOS)
        left = (scaled_width - width) // 2
        top = (scaled_height - height) // 2
        cropped = resized.crop((left, top, left + width, top + height))
        cropped.save(filled_path)

    return filled_path


def _open_image_clip_with_fallback(image_path: str):
    # 优先直接打开原始图片；如果因为损坏元数据失败，再尝试生成无元数据副本。
    try:
        return ImageClip(image_path), image_path
    except Exception as exc:
        logger.warning(
            f"failed to open image directly, trying sanitized copy: {image_path}, error: {str(exc)}"
        )
        sanitized_path = _sanitize_image_file(image_path)
        return ImageClip(sanitized_path), sanitized_path


def _open_video_clip_quietly(video_path: str, audio: bool = False) -> VideoFileClip:
    """
    安静地打开视频文件，避免 MoviePy 2.1.x 把 ffmpeg 探测信息直接打印到 stdout。

    背景：
    当前依赖版本的 `FFMPEG_VideoReader` 内部存在 `print(self.infos)` 和
    `print(ffmpeg command)`，读取无音轨的中间视频时会输出
    `audio_found: False`。这只是输入素材 metadata，不代表最终成片没有音频，
    但会误导 WebUI/终端用户以为生成失败。

    实现：
    1. 只在打开 VideoFileClip 的短窗口内重定向 stdout；
    2. 默认 `audio=False`，因为项目视频素材阶段不需要保留素材原声，
       最终音频会在 `generate_video()` 阶段统一挂载；
    3. 如果依赖库确实输出了内容，降级为 debug 日志，便于必要时排查。
    """
    captured_stdout = io.StringIO()
    with redirect_stdout(captured_stdout):
        clip = VideoFileClip(video_path, audio=audio)

    moviepy_stdout = captured_stdout.getvalue().strip()
    if moviepy_stdout:
        logger.debug(
            "suppressed MoviePy video reader stdout for "
            f"{video_path}, chars: {len(moviepy_stdout)}"
        )

    return clip


def close_clip(clip):
    if clip is None:
        return
        
    try:
        # close main resources
        if hasattr(clip, 'reader') and clip.reader is not None:
            clip.reader.close()
            
        # close audio resources
        if hasattr(clip, 'audio') and clip.audio is not None:
            if hasattr(clip.audio, 'reader') and clip.audio.reader is not None:
                clip.audio.reader.close()
            del clip.audio
            
        # close mask resources
        if hasattr(clip, 'mask') and clip.mask is not None:
            if hasattr(clip.mask, 'reader') and clip.mask.reader is not None:
                clip.mask.reader.close()
            del clip.mask
            
        # handle child clips in composite clips
        if hasattr(clip, 'clips') and clip.clips:
            for child_clip in clip.clips:
                if child_clip is not clip:  # avoid possible circular references
                    close_clip(child_clip)
            
        # clear clip list
        if hasattr(clip, 'clips'):
            clip.clips = []
            
    except Exception as e:
        logger.error(f"failed to close clip: {str(e)}")
    
    del clip
    gc.collect()

def delete_files(files: List[str] | str):
    if isinstance(files, str):
        files = [files]

    # 循环补足视频时，同一个临时片段路径会在 FFmpeg 拼接列表中出现多次。
    # 拼接必须保留重复项，但清理只能删除一次；这里按原顺序统一去重，让所有
    # 调用方都获得幂等行为，也避免首次删除成功后连续输出 FileNotFoundError。
    unique_files = dict.fromkeys(file for file in files if file)
    for file in unique_files:
        try:
            os.remove(file)
        except FileNotFoundError:
            # 清理动作允许文件已经不存在，例如 FFmpeg 失败路径或并发清理已经
            # 回收文件；这不是需要用户处理的问题，不应污染生成日志。
            continue
        except OSError as e:
            # 权限、只读文件系统或磁盘异常会留下真实临时文件，保留 warning
            # 便于根据具体路径和系统错误定位环境问题。
            logger.warning(f"failed to delete temporary file {file}: {str(e)}")


def get_bgm_file(bgm_type: str = "random", bgm_file: str = ""):
    if not bgm_type:
        return ""

    if bgm_file:
        try:
            resolved_bgm_file = bgm_service.resolve_bgm_file(bgm_file)
        except ValueError as exc:
            # API 请求里的 bgm_file 来自用户输入，只允许解析到用户 BGM 或内置
            # 歌曲目录，阻止 MoviePy 读取配置、密钥等任意服务器文件。
            logger.warning(
                f"reject unsafe bgm file: {bgm_file}, error: {str(exc)}"
            )
            return ""
        return resolved_bgm_file

    if bgm_type == "random":
        files = bgm_service.list_bgm_files()
        # 当背景音乐目录为空时，直接回退为“不使用 BGM”，避免 random.choice([]) 抛异常。
        if not files:
            logger.warning("no background music files found")
            return ""
        return random.choice(files)

    return ""


def _cover_resize_dimensions(
    clip_w: int, clip_h: int, target_w: int, target_h: int
) -> Tuple[int, int]:
    """Returns the size to resize a clip to so it *covers* target_w x target_h (fills the
    frame, ready for a center-crop) rather than *contains* it (fits inside, needing padding).
    The defining property callers rely on: both returned dimensions are always >= the
    corresponding target dimension, whichever axis ends up overflowing depending on the two
    aspect ratios."""
    clip_ratio = clip_w / clip_h
    target_ratio = target_w / target_h
    if clip_ratio > target_ratio:
        # Clip is proportionally wider than the target: scale by height so it fully covers
        # vertically, letting width overflow off the sides.
        scale_factor = target_h / clip_h
    else:
        scale_factor = target_w / clip_w
    return round(clip_w * scale_factor), round(clip_h * scale_factor)


def _prepare_clip_for_slot(
    subclipped_item: "SubClippedVideoClip",
    video_width: int,
    video_height: int,
    normalized_clip_speed: float,
    max_clip_duration: float,
    output_path: str,
    cartoon_style: Optional[str] = None,
    motion_enabled: bool = True,
    color_grade_enabled: bool = True,
    quality_preset: str = ffmpeg_filters.QUALITY_PRESET_BALANCED,
) -> Optional["SubClippedVideoClip"]:
    """Renders one subclip into its final on-screen form — subclip, speed, cover-crop resize,
    color normalization, camera motion, cartoon style, max-duration cap — and writes it to
    output_path. Factored out of
    combine_videos()'s main assembly loop so the post-generation Edit feature's replace-clip
    flow (task.py's regenerate_clip) can put a new piece of footage through the *exact* same
    visual pipeline as an originally-generated clip, rather than duplicating this logic.
    Returns None (logs the failure) instead of raising — matches this loop's existing behavior
    where one bad clip is skipped, not fatal to the whole batch.

    Transitions are no longer baked in here (video-quality roadmap Phase 1): a per-clip baked
    fade/slide/zoom against a black background, followed by a hard-cut concat, never actually
    blended adjacent clips' pixels together. Real crossfades now happen once, at the concat
    step (see xfade_concat_video_clips_with_ffmpeg), so every clip this function produces is
    just the clip itself — the boundary transition is applied when clips are joined."""
    try:
        clip = _open_video_clip_quietly(subclipped_item.file_path).subclipped(
            subclipped_item.start_time, subclipped_item.end_time
        )
        # 播放速度属于素材本身属性，应在转场前应用。这样 Fade/Slide 等一秒转场
        # 不会跟随素材速度变成 0.5 秒或 2 秒；后续最大时长裁剪继续作为
        # 浮点误差或异常素材时长的安全兜底，保证最终片段不突破配置上限。
        if normalized_clip_speed != 1.0:
            clip = clip.with_speed_scaled(normalized_clip_speed)
        clip_duration = clip.duration
        # Not all videos are same size, so we need to resize them
        clip_w, clip_h = clip.size
        if clip_w != video_width or clip_h != video_height:
            clip_ratio = clip.w / clip.h
            video_ratio = video_width / video_height
            logger.debug(f"resizing clip, source: {clip_w}x{clip_h}, ratio: {clip_ratio:.2f}, target: {video_width}x{video_height}, ratio: {video_ratio:.2f}")

            if clip_ratio == video_ratio:
                clip = clip.resized(new_size=(video_width, video_height))
            else:
                # Cover (fill the frame, crop the overflow), not contain (fit inside, pad
                # with black bars) — letterboxing is an immediate amateur tell for
                # short-form video; every real editor fills the frame. Mirrors the
                # cover-crop already used for image materials (_cover_crop_image_file).
                new_width, new_height = _cover_resize_dimensions(
                    clip_w, clip_h, video_width, video_height
                )
                clip = clip.resized(new_size=(new_width, new_height)).cropped(
                    x_center=new_width / 2,
                    y_center=new_height / 2,
                    width=video_width,
                    height=video_height,
                )

        if color_grade_enabled:
            # Per-clip color normalization (roadmap Phase 4, step 1): nudges this clip's own
            # mean color toward a shared reference before motion/style are applied, so those
            # later per-frame transforms operate on the already-normalized frame.
            clip = video_effects.normalize_clip_color(clip)

        if motion_enabled:
            # Cinematic camera motion (roadmap Phase 3): applied after the cover-crop resize so
            # the motion's own crop window operates on a frame already at the fixed target
            # size, keeping every clip's output dimensions identical for the xfade concat step.
            motion = video_effects.pick_camera_motion()
            clip = video_effects.apply_camera_motion(clip, motion)

        clip = video_effects.apply_cartoon_style(clip, cartoon_style)

        if clip.duration > max_clip_duration:
            clip = clip.subclipped(0, max_clip_duration)

        encode_preset, encode_crf = ffmpeg_filters.get_encode_quality_settings(quality_preset)
        _write_videofile_with_codec_fallback(
            clip,
            output_path,
            codec=_get_configured_video_codec(),
            logger=None,
            fps=fps,
            preset=encode_preset,
            ffmpeg_params=["-crf", encode_crf],
        )

        # Store clip duration before closing
        clip_duration_saved = clip.duration
        close_clip(clip)

        return SubClippedVideoClip(
            file_path=output_path,
            duration=clip_duration_saved,
            width=clip_w,
            height=clip_h,
            source_file_path=subclipped_item.source_file_path,
        )
    except Exception as e:
        logger.error(f"failed to process clip: {str(e)}")
        return None


def _generate_clip_thumbnail(clip_file_path: str, thumbnail_path: str) -> bool:
    """One-frame grab for the Edit feature's clip picker UI — not required for the video
    pipeline itself, so a failure here is logged and swallowed rather than failing the task."""
    try:
        command = [
            utils.get_ffmpeg_binary(),
            "-y",
            "-i", clip_file_path,
            "-ss", "0",
            "-vframes", "1",
            thumbnail_path,
        ]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0 or not os.path.exists(thumbnail_path):
            logger.warning(f"failed to generate clip thumbnail: {result.stderr}")
            return False
        return True
    except Exception as e:
        logger.warning(f"failed to generate clip thumbnail: {str(e)}")
        return False


def combine_videos(
    combined_video_path: str,
    video_paths: List[str],
    audio_file: str,
    video_aspect: VideoAspect = VideoAspect.portrait,
    video_concat_mode: VideoConcatMode = VideoConcatMode.random,
    video_transition_mode: VideoTransitionMode = None,
    max_clip_duration: int = 5,
    threads: int = 2,
    clip_speed: float = 1.0,
    video_cartoon_style: VideoCartoonStyle = None,
    transition_duration: float = 0.35,
    motion_enabled: bool = True,
    color_grade_enabled: bool = True,
    quality_preset: str = ffmpeg_filters.QUALITY_PRESET_BALANCED,
) -> Tuple[str, List[dict]]:
    # Throttled auto-cleanup (roadmap Phase 17): mirrors material.download_videos's own
    # maybe_auto_clean_video_cache call — every render attempts this, but the cache directory
    # only actually gets scanned once per hour.
    render_cache.maybe_auto_clean_render_cache()

    audio_clip = AudioFileClip(audio_file)
    try:
        # 这里只需要读取旁白音频时长来决定素材视频拼接长度；后续不会再使用
        # audio_clip。读取完成后立即关闭，避免早退或异常路径泄漏文件句柄。
        audio_duration = audio_clip.duration
    finally:
        close_clip(audio_clip)
    logger.info(f"audio duration: {audio_duration} seconds")
    logger.info(f"maximum clip duration: {max_clip_duration} seconds")
    required_video_duration = _get_required_video_duration(audio_duration)
    logger.info(
        f"required video duration: {required_video_duration:.2f} seconds "
        f"(audio duration + {_VIDEO_DURATION_SAFETY_MARGIN:.2f}s safety margin)"
    )

    # 兼容 API 直接调用时未传转场模式的情况，避免后续访问 .value 时崩溃。
    transition_value = getattr(video_transition_mode, "value", video_transition_mode)
    cartoon_style_value = getattr(video_cartoon_style, "value", video_cartoon_style)
    quality_preset_value = getattr(quality_preset, "value", quality_preset)
    concat_mode_value = getattr(video_concat_mode, "value", video_concat_mode)
    normalized_clip_speed = utils.normalize_clip_speed(clip_speed)
    if normalized_clip_speed != 1.0:
        # 只记录一次最终生效值，既方便定位 API 越界参数被归一化的问题，
        # 也避免在逐片段热路径中重复输出相同日志。
        logger.info(f"clip playback speed: {normalized_clip_speed:.2f}x")
    # max_clip_duration 约束的是成片里的最终播放时长，而不是源视频读取时长。
    # MoviePy 以 0.5 倍速播放 1.5 秒源画面会得到 3 秒片段，以 2 倍速播放
    # 6 秒源画面同样会得到 3 秒片段。因此切片前必须按速度反推源时长；如果
    # 仍固定读取 3 秒再慢放、裁剪，下一段却从源视频第 3 秒开始，会跳过中间
    # 1.5 秒画面。该计算同时保证不同速度下的源时间线连续且无重叠。
    source_clip_duration = max_clip_duration * normalized_clip_speed
    # Pacing variation (roadmap Phase 7): _prepare_clip_for_slot's own safety cap has to widen
    # to match, or every clip picked above the average would just get truncated straight back
    # down to max_clip_duration, silently undoing half of pick_clip_hold_duration's spread.
    clip_hold_ceiling = max_clip_duration * (1 + ffmpeg_filters.PACING_VARIATION)
    output_dir = os.path.dirname(combined_video_path)

    aspect = VideoAspect(video_aspect)
    video_width, video_height = aspect.to_resolution()

    processed_clips = []
    subclipped_items = []
    video_duration = 0
    for video_path in video_paths:
        clip = _open_video_clip_quietly(video_path)
        clip_duration = clip.duration
        clip_w, clip_h = clip.size
        close_clip(clip)
        
        start_time = 0

        while start_time < clip_duration:
            # Pacing variation (roadmap Phase 7): randomize each segment's hold length around
            # the configured average instead of every cut landing at exactly the same duration
            # — breaks the metronomic "every cut is exactly N seconds" rhythm real edited video
            # doesn't have.
            target_source_duration = ffmpeg_filters.pick_clip_hold_duration(source_clip_duration)
            end_time = min(start_time + target_source_duration, clip_duration)

            # 保留所有有效分段。
            # 这样既不会丢掉“整段视频本身就短于 max_clip_duration”的素材，
            # 也不会吞掉长视频最后剩下的一小段尾部内容。
            if end_time > start_time:
                subclipped_items.append(
                    SubClippedVideoClip(
                        file_path=video_path,
                        start_time=start_time,
                        end_time=end_time,
                        width=clip_w,
                        height=clip_h,
                        source_file_path=video_path,
                    )
                )

            start_time = end_time
            if concat_mode_value == VideoConcatMode.sequential.value:
                break

    subclipped_items = _prioritize_unique_source_clips(
        subclipped_items=subclipped_items,
        concat_mode=video_concat_mode,
    )
        
    logger.debug(f"total subclipped items: {len(subclipped_items)}")
    
    # Durable per-clip files + thumbnails for the post-generation Edit feature (see
    # ProjectManager, task.py's generate_final_videos). These used to be temp-clip-N.mp4,
    # deleted the moment ffmpeg-concat succeeded below — now kept so a clip can be individually
    # replaced later without redoing search/TTS/assembly for the rest of the video.
    clips_dir = os.path.join(output_dir, "clips")
    thumbnails_dir = os.path.join(output_dir, "thumbnails")
    os.makedirs(clips_dir, exist_ok=True)
    os.makedirs(thumbnails_dir, exist_ok=True)

    # Add downloaded clips over and over until the duration of the audio (max_duration) has been reached
    for i, subclipped_item in enumerate(subclipped_items):
        if video_duration >= required_video_duration:
            break

        logger.debug(
            f"processing clip {i+1}: {subclipped_item.width}x{subclipped_item.height}, "
            f"source: {os.path.basename(subclipped_item.source_file_path)}, "
            f"current duration: {video_duration:.2f}s, "
            f"remaining: {required_video_duration - video_duration:.2f}s"
        )

        clip_file = os.path.join(clips_dir, f"clip-{i+1:03d}.mp4")

        # Render cache (roadmap Phase 17): everything _prepare_clip_for_slot bakes in (resize,
        # per-clip color, motion, cartoon style) is deterministic given these inputs, so an
        # unchanged segment (e.g. only the narration/script changed between renders) is a cache
        # hit — a file copy — instead of a full ffmpeg encode. Crossfade is applied later, once
        # across the whole sequence at the concat step, so it's not part of this key.
        cache_key = render_cache.compute_cache_key(
            source_file_path=subclipped_item.source_file_path,
            start_time=subclipped_item.start_time,
            end_time=subclipped_item.end_time,
            video_width=video_width,
            video_height=video_height,
            normalized_clip_speed=normalized_clip_speed,
            max_clip_duration=clip_hold_ceiling,
            cartoon_style=cartoon_style_value,
            motion_enabled=motion_enabled,
            color_grade_enabled=color_grade_enabled,
            quality_preset=quality_preset_value,
        )
        prepared = None
        cached = render_cache.get_cached_clip(cache_key)
        if cached is not None:
            try:
                shutil.copy2(cached.file_path, clip_file)
                prepared = SubClippedVideoClip(
                    file_path=clip_file,
                    duration=cached.duration,
                    width=cached.width,
                    height=cached.height,
                    source_file_path=subclipped_item.source_file_path,
                )
                logger.debug(f"render cache hit for clip {i+1}")
            except Exception as exc:
                logger.debug(f"failed to reuse cached render, rendering fresh: {exc}")
                prepared = None

        if prepared is None:
            prepared = _prepare_clip_for_slot(
                subclipped_item,
                video_width,
                video_height,
                normalized_clip_speed,
                clip_hold_ceiling,
                clip_file,
                cartoon_style=cartoon_style_value,
                motion_enabled=motion_enabled,
                color_grade_enabled=color_grade_enabled,
                quality_preset=quality_preset_value,
            )
            if prepared is not None:
                render_cache.store_cached_clip(
                    cache_key,
                    rendered_path=prepared.file_path,
                    duration=prepared.duration,
                    width=prepared.width,
                    height=prepared.height,
                )
        if prepared is None:
            continue
        processed_clips.append(prepared)
        video_duration += prepared.duration

    # loop processed clips until the video duration covers the audio duration and the small
    # safety margin. Each looped repeat gets its OWN copy of the file (not a second reference to
    # the same path) so the Edit feature can later replace one occurrence of a looped clip
    # without silently changing every other occurrence that shares its footage.
    if video_duration < required_video_duration:
        logger.warning(
            f"video duration ({video_duration:.2f}s) is shorter than required duration "
            f"({required_video_duration:.2f}s), looping clips to match audio length."
        )
        base_clips = processed_clips.copy()
        loop_index = 0
        for clip in itertools.cycle(base_clips):
            if video_duration >= required_video_duration:
                break
            loop_index += 1
            duplicate_path = os.path.join(clips_dir, f"clip-loop-{loop_index:03d}.mp4")
            try:
                shutil.copy2(clip.file_path, duplicate_path)
            except Exception as e:
                logger.warning(
                    f"failed to duplicate looped clip file, reusing original path: {e}"
                )
                duplicate_path = clip.file_path
            processed_clips.append(
                SubClippedVideoClip(
                    file_path=duplicate_path,
                    duration=clip.duration,
                    width=clip.width,
                    height=clip.height,
                    source_file_path=clip.source_file_path,
                )
            )
            video_duration += clip.duration
        logger.info(
            f"video duration: {video_duration:.2f}s, audio duration: {audio_duration:.2f}s, "
            f"required duration: {required_video_duration:.2f}s, "
            f"looped {len(processed_clips)-len(base_clips)} clips"
        )

    # merge video clips progressively, avoid loading all videos at once to avoid memory overflow
    logger.info("starting clip merging process")
    if not processed_clips:
        logger.warning("no clips available for merging")
        return combined_video_path, []

    clip_files = [clip.file_path for clip in processed_clips]
    clip_durations = [clip.duration for clip in processed_clips]
    shared_grade_filter = (
        ffmpeg_filters.build_shared_grade_filter() if color_grade_enabled else ""
    )
    if transition_value in (None, VideoTransitionMode.none.value) or len(clip_files) < 2:
        logger.info(f"concatenating {len(clip_files)} clips with ffmpeg (hard cuts)")
        concat_video_clips_with_ffmpeg(
            clip_files=clip_files,
            output_file=combined_video_path,
            threads=threads,
            output_dir=output_dir,
            max_duration=audio_duration,
            video_filter=shared_grade_filter,
            quality_preset=quality_preset_value,
        )
    else:
        logger.info(
            f"concatenating {len(clip_files)} clips with ffmpeg "
            f"(xfade crossfades, mode={transition_value})"
        )
        xfade_concat_video_clips_with_ffmpeg(
            clip_files=clip_files,
            clip_durations=clip_durations,
            transition_mode=transition_value,
            transition_duration=transition_duration,
            output_file=combined_video_path,
            threads=threads,
            output_dir=output_dir,
            max_duration=audio_duration,
            video_filter=shared_grade_filter,
            quality_preset=quality_preset_value,
        )

    # Per-clip metadata for project.json — id/timeline position assigned here (not earlier),
    # after looping is resolved, so every entry (original or looped repeat) gets a unique id and
    # a correct final-timeline offset. search_term/provider/asset_id are filled in by the caller
    # (task.py's generate_final_videos), which has access to material.py's material_sources.
    clip_records: List[dict] = []
    running = 0.0
    for clip in processed_clips:
        clip_id = uuid.uuid4().hex[:12]
        thumbnail_path = os.path.join(thumbnails_dir, f"clip-{clip_id}.jpg")
        _generate_clip_thumbnail(clip.file_path, thumbnail_path)
        clip_records.append(
            {
                "id": clip_id,
                "file": os.path.relpath(clip.file_path, output_dir),
                "thumbnail": os.path.relpath(thumbnail_path, output_dir)
                if os.path.exists(thumbnail_path)
                else None,
                "duration": clip.duration,
                "timeline_start": running,
                "timeline_end": running + clip.duration,
                "source_file_path": clip.source_file_path,
            }
        )
        running += clip.duration

    logger.info("video combining completed")
    return combined_video_path, clip_records


def recombine_clips(
    clip_file_paths: List[str],
    audio_file: str,
    subtitle_path: str,
    output_dir: str,
    params: VideoParams,
    export_version: int,
    threads: int = 2,
    bgm_file_override: Optional[str] = None,
) -> Tuple[str, str]:
    """Re-assembles a video from an EXACT, already-decided ordered clip list — no footage
    search/selection/prioritization, unlike combine_videos(). This is what makes the
    post-generation Edit feature possible: replacing one clip (task.py's regenerate_clip) or
    reordering (reorder_clip) only needs to re-run this thin concat+mux step, never re-download
    materials or re-run TTS/search.

    Writes BOTH exports/combined_v{export_version}.mp4 (pre-subtitle, post-concat — persisted,
    not a scratch temp file) and exports/final_v{export_version}.mp4 under output_dir. Persisting
    the combined intermediate matters: a later subtitle-only fix (regenerate_subtitle_line) needs
    *some* pre-subtitle video reflecting the *current* clip arrangement to re-burn from, and after
    a clip replacement the original combined-1.mp4 at the task root no longer reflects that
    arrangement. The original generation's own final-N.mp4/combined-N.mp4 at the task root are
    otherwise untouched — the rest of the WebUI (task state's `videos` list, download buttons)
    already expects final-N.mp4 there, so only edit-produced revisions get their own versioned
    home under exports/.

    Returns (combined_path, export_path), both absolute. Reuses concat_video_clips_with_ffmpeg /
    xfade_concat_video_clips_with_ffmpeg and generate_video — this function is thin glue, not
    new assembly logic. Uses the same real-crossfade concat as the original generation
    (combine_videos) when params.video_transition_mode calls for one, so a clip replacement or
    reorder doesn't regress the edited video back to hard cuts at every boundary.
    """
    exports_dir = os.path.join(output_dir, "exports")
    os.makedirs(exports_dir, exist_ok=True)

    combined_path = os.path.join(exports_dir, f"combined_v{export_version}.mp4")
    transition_value = getattr(
        params.video_transition_mode, "value", params.video_transition_mode
    )
    # The shared grade (roadmap Phase 4 step 2) is applied at the concat step, not baked into
    # individual clip files — this rebuild needs to re-apply it itself to stay visually
    # consistent with the original render, same as it re-applies the transition mode.
    shared_grade_filter = (
        ffmpeg_filters.build_shared_grade_filter()
        if getattr(params, "video_color_grade_enabled", True)
        else ""
    )
    quality_preset_value = getattr(
        params.video_quality_preset, "value", params.video_quality_preset
    )
    if transition_value in (None, VideoTransitionMode.none.value) or len(clip_file_paths) < 2:
        concat_video_clips_with_ffmpeg(
            clip_files=clip_file_paths,
            output_file=combined_path,
            threads=threads,
            output_dir=exports_dir,
            video_filter=shared_grade_filter,
            quality_preset=quality_preset_value,
        )
    else:
        clip_durations = []
        for clip_path in clip_file_paths:
            probe_clip = _open_video_clip_quietly(clip_path)
            clip_durations.append(probe_clip.duration)
            close_clip(probe_clip)
        xfade_concat_video_clips_with_ffmpeg(
            clip_files=clip_file_paths,
            clip_durations=clip_durations,
            transition_mode=transition_value,
            transition_duration=getattr(params, "transition_duration", None) or 0.35,
            output_file=combined_path,
            threads=threads,
            output_dir=exports_dir,
            video_filter=shared_grade_filter,
            quality_preset=quality_preset_value,
        )

    export_path = os.path.join(exports_dir, f"final_v{export_version}.mp4")
    generate_video(
        video_path=combined_path,
        audio_path=audio_file,
        subtitle_path=subtitle_path,
        output_file=export_path,
        params=params,
        bgm_file_override=bgm_file_override,
    )

    return combined_path, export_path


DEFAULT_PREVIEW_DURATION_SECONDS = 10.0
_PREVIEW_MAX_SOURCE_CLIPS = 3


def generate_preview_video(
    video_paths: List[str],
    audio_file: str,
    output_dir: str,
    params: VideoParams,
    preview_duration: float = DEFAULT_PREVIEW_DURATION_SECONDS,
) -> Optional[str]:
    """Quick preview render (video-quality roadmap Phase 12): runs a short slice of the real
    material through the exact same combine_videos/generate_video pipeline used for the full
    render — crossfades, camera motion, color grade, and audio mastering all included — so the
    user can sanity-check transitions/grading/audio sound right before committing to a full,
    potentially much longer render on this CPU-only machine.

    Capped to the first few source clips and a trimmed narration clip rather than the full
    material set/script, so this stays fast regardless of how long the real render would take.
    Subtitles are skipped — a preview trimmed to a few seconds of narration wouldn't line up
    with subtitle cue timing built from the full script anyway.

    Returns the preview file's absolute path, or None if the preview couldn't be produced —
    never raises, since a failed preview shouldn't block the user from just running the full
    render instead.
    """
    if not video_paths or not audio_file:
        return None

    preview_clip_paths = video_paths[:_PREVIEW_MAX_SOURCE_CLIPS]
    trimmed_audio_path = os.path.join(output_dir, f".preview-audio-{uuid.uuid4().hex}.mp3")
    combined_path = os.path.join(output_dir, f".preview-combined-{uuid.uuid4().hex}.mp4")
    output_file = os.path.join(output_dir, f"preview-{uuid.uuid4().hex}.mp4")

    try:
        trim_command = [
            utils.get_ffmpeg_binary(),
            "-y",
            "-i",
            audio_file,
            "-t",
            f"{preview_duration:.3f}",
            trimmed_audio_path,
        ]
        trim_result = subprocess.run(
            trim_command, capture_output=True, text=True, check=False
        )
        if trim_result.returncode != 0:
            logger.warning(
                "failed to trim preview audio: "
                f"{(trim_result.stderr or trim_result.stdout or '').strip()[:300]}"
            )
            return None

        combine_videos(
            combined_video_path=combined_path,
            video_paths=preview_clip_paths,
            audio_file=trimmed_audio_path,
            video_aspect=params.video_aspect,
            video_concat_mode=params.video_concat_mode,
            video_transition_mode=params.video_transition_mode,
            max_clip_duration=params.video_clip_duration,
            threads=params.n_threads or 2,
            clip_speed=params.video_clip_speed,
            video_cartoon_style=params.video_cartoon_style,
            transition_duration=getattr(params, "transition_duration", None) or 0.35,
            motion_enabled=getattr(params, "video_motion_enabled", True),
            color_grade_enabled=getattr(params, "video_color_grade_enabled", True),
            quality_preset=getattr(params, "video_quality_preset", None) or "Balanced",
        )
        generate_video(
            video_path=combined_path,
            audio_path=trimmed_audio_path,
            subtitle_path="",
            output_file=output_file,
            params=params,
        )
        return output_file if os.path.exists(output_file) else None
    except Exception as exc:
        logger.warning(f"failed to generate preview video: {exc}")
        return None
    finally:
        delete_files([trimmed_audio_path, combined_path])


_ARABIC_SCRIPT_RE = _re.compile(
    "[؀-ۿݐ-ݿࢠ-ࣿﭐ-﷿ﹰ-﻿]"
)


def _shape_bidi_line(line: str) -> str:
    # Pillow 在这个环境里没有编译 raqm 支持，无法自动做阿拉伯字母的连写
    # 整形（isolated/initial/medial/final）和从右到左的顺序重排。直接把
    # 逻辑顺序的阿拉伯文本交给 TextClip 会画出断开、乱序甚至缺字形的
    # “错误符号”。这里在渲染前手动整形 + 重排，只对含阿拉伯字符的行生效，
    # 其他语言的字幕行原样返回，避免影响换行逻辑。
    if not line or not _ARABIC_SCRIPT_RE.search(line):
        return line
    try:
        return _bidi_get_display(arabic_reshaper.reshape(line))
    except Exception as exc:
        logger.warning(f"failed to shape/reorder arabic subtitle line: {str(exc)}")
        return line


def wrap_text(text, max_width, font="Arial", fontsize=60):
    # 字幕换行必须在真正创建 TextClip 前完成，否则 MoviePy 只会按原始文本
    # 计算渲染区域。这里用 PIL 按当前字体和字号测量宽度，确保每一行都尽量
    # 控制在视频可用宽度内，避免大字号或中文长句直接溢出画面。
    font = ImageFont.truetype(font, fontsize)
    max_width = int(max_width)

    # getbbox() 返回的是“当前字形的可见墨迹高度”，并不是字体行高。例如只含
    # A、m、n 等无下伸部字符的英文会缺少 descent，多行时这个误差会逐行累积，
    # 最终让 TextClip 的最后一行被画布裁掉。ascent + descent 来自字体自身，
    # 不受具体语种和字符组合影响，也与 MoviePy 的 baseline 绘制模型一致。
    ascent, descent = font.getmetrics()
    line_height = int(ascent + descent)
    if line_height <= 0:
        # 正常 TrueType/OpenType 字体不会进入这里；保留可诊断日志和字号兜底，
        # 避免损坏或非常规字体返回异常 metrics 后生成零高度字幕。
        logger.warning(
            "invalid subtitle font metrics, fallback to font size: "
            f"ascent={ascent}, descent={descent}, fontsize={fontsize}"
        )
        line_height = max(1, int(fontsize))

    def get_text_size(inner_text):
        inner_text = inner_text.strip()
        if not inner_text:
            return 0, line_height
        left, top, right, bottom = font.getbbox(inner_text)
        # bbox 仍适合测量换行所需的实际宽度；高度必须始终使用稳定字体行高。
        return right - left, line_height

    width, height = get_text_size(text)
    if width <= max_width:
        # SRT 条目允许作者手工换行。即使整段文本在宽度上不需要再次折行，
        # 画布高度仍必须按现有行数计算，否则第二行及后续行会被裁掉。
        return text, (text.count("\n") + 1) * line_height

    def split_long_token(token):
        # 当一个 token 本身就超宽时（常见于中文无空格长句，或英文超长单词），
        # 退化为字符级拆分。关键点是：检测到 candidate 超宽时，先提交上一个
        # 仍然合法的 current，再把当前字符放入下一行，不能把超宽字符塞回上一行。
        lines = []
        current = ""
        for char in token:
            candidate = f"{current}{char}"
            candidate_width, _ = get_text_size(candidate)
            if candidate_width <= max_width or not current:
                current = candidate
                continue
            lines.append(current)
            current = char
        if current:
            lines.append(current)
        return lines

    lines = []
    current = ""
    words = text.split(" ")
    for word in words:
        candidate = f"{current} {word}".strip() if current else word
        candidate_width, _ = get_text_size(candidate)
        if candidate_width <= max_width:
            current = candidate
            continue

        if current:
            lines.append(current)

        word_width, _ = get_text_size(word)
        if word_width <= max_width:
            current = word
        else:
            lines.extend(split_long_token(word))
            current = ""

    if current:
        lines.append(current)

    line_start_punctuation = "，。！？；：、,.!?;:)]}）】》」』”’"
    for index in range(1, len(lines)):
        # 中文长句按字符拆分时，最后一个句号、逗号等闭合标点可能被单独
        # 放到下一行，导致字幕背景被异常撑高，视觉上像一个小点掉在正文
        # 下方。这里在不重新设计换行算法的前提下，把上一行最后一个字
        # 移到标点行前面，让标点跟随文字显示，兼容中英文常见闭合标点。
        if not lines[index] or lines[index][0] not in line_start_punctuation:
            continue
        if len(lines[index - 1]) <= 1:
            continue

        candidate = f"{lines[index - 1][-1]}{lines[index]}"
        candidate_width, _ = get_text_size(candidate)
        if candidate_width <= max_width:
            lines[index] = candidate
            lines[index - 1] = lines[index - 1][:-1]

    result = "\n".join(line.strip() for line in lines if line.strip()).strip()
    # 高度以最终结果为准。原文本中的显式换行可能保留在某个 token 内，
    # 此时临时 lines 列表的长度不等于 MoviePy 实际渲染的行数。
    height = (result.count("\n") + 1) * line_height
    return result, height


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    # 字幕背景色来自 API/WebUI 参数，可能为空或格式不规范。这里统一只接受
    # #RRGGBB 形式，非法值回退为黑色，避免 PIL 渲染阶段抛出异常中断任务。
    if isinstance(color, str) and color.startswith("#") and len(color) == 7:
        try:
            return (int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16))
        except ValueError:
            pass
    return (0, 0, 0)


def _rounded_subtitle_background_clip(
    width: int,
    height: int,
    color: str,
    alpha: int = 140,
    radius: int = 16,
) -> ImageClip:
    # 新字幕背景仅在用户显式开启时使用：通过 RGBA 图片绘制圆角半透明底板，
    # 再交给 MoviePy 作为透明 ImageClip 参与合成。这样默认路径完全不变，
    # 同时可以低成本试验更柔和的字幕视觉效果。
    rgb = _hex_to_rgb(color)
    safe_alpha = max(0, min(255, int(alpha)))
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [0, 0, max(0, width - 1), max(0, height - 1)],
        radius=max(0, int(radius)),
        fill=(rgb[0], rgb[1], rgb[2], safe_alpha),
    )
    return ImageClip(np.array(img), transparent=True)


def _get_visible_center_position(
    text_clip: TextClip,
    container_width: int,
    container_height: int,
) -> tuple[int, int]:
    """
    按文字真实可见像素把 TextClip 放到背景容器中心。

    MoviePy 的 TextClip 会按字体行高和 baseline 创建透明画布。很多字体的
    可见字形并不在这个画布的几何中心，直接 `with_position("center")`
    会把整块透明画布居中，导致字幕看起来偏上或偏下。这里读取 TextClip
    的透明 mask，只根据实际有像素的 bbox 计算偏移，让用户看到的文字
    在字幕背景里视觉居中。
    """
    x = int(round((container_width - text_clip.w) / 2))
    y = int(round((container_height - text_clip.h) / 2))

    try:
        if text_clip.mask is None:
            return x, y

        mask_frame = text_clip.mask.get_frame(0)
        ys, _ = np.where(mask_frame > 0.01)
        if len(ys) == 0:
            return x, y

        visible_top = int(ys.min())
        visible_bottom = int(ys.max())
        visible_height = visible_bottom - visible_top + 1
        y = int(round((container_height - visible_height) / 2 - visible_top))
    except Exception as exc:
        logger.debug(f"failed to center subtitle text by visible mask: {str(exc)}")

    return x, y


def subtitle_colors_are_indistinguishable(params: VideoParams) -> bool:
    """判断字幕文字和背景是否同色，提醒用户可能无法看清字幕。"""
    if not params.subtitle_enabled or not params.text_background_color:
        return False

    def normalize_color(value):
        if isinstance(value, bool):
            return "#000000" if value else ""
        return str(value or "").strip().lower()

    text_color = normalize_color(params.text_fore_color)
    background_color = normalize_color(params.text_background_color)
    return bool(text_color and text_color == background_color)


@lru_cache(maxsize=64)
def _subtitle_font_supports_sample(font_path: str, sample: str) -> bool:
    """检查字体是否包含样本文字需要的字形，并缓存重复检查结果。"""
    try:
        font = ImageFont.truetype(font_path, 30)
        missing_mask = font.getmask("\U0010ffff")
        missing_signature = (
            missing_mask.size,
            missing_mask.getbbox(),
            bytes(missing_mask),
        )
        for char in sample:
            char_mask = font.getmask(char)
            char_signature = (
                char_mask.size,
                char_mask.getbbox(),
                bytes(char_mask),
            )
            if char_mask.getbbox() is None or char_signature == missing_signature:
                return False
        return True
    except Exception as e:
        # 字体探测失败不应阻止用户生成；保留日志供环境兼容问题排查。
        logger.warning(f"failed to inspect subtitle font glyphs: {font_path}, {e}")
        return True


def subtitle_font_supports_text(font_path: str, text: str) -> bool:
    """检查字体能否绘制文本中的字母和数字，忽略空白及标点符号。"""
    sample = "".join(
        dict.fromkeys(
            char
            for char in str(text or "")
            if unicodedata.category(char)[0] in {"L", "N"}
        )
    )[:64]
    if not sample:
        return True
    return _subtitle_font_supports_sample(font_path, sample)


_LOGO_POSITIONS = ("top_left", "top_right", "bottom_left", "bottom_right")


def _build_logo_clip(
    logo_path: str,
    video_width: int,
    video_height: int,
    position: str,
    scale_pct: float,
    margin_pct: float,
    opacity: float,
    duration: float,
) -> Optional[ImageClip]:
    """Builds a single positioned/scaled/opacity-adjusted logo overlay layer for
    generate_video()'s final composite. Returns None (logging a warning) instead of raising —
    a bad/missing logo file must degrade to "no overlay," never fail the whole render, matching
    this module's existing degrade-gracefully posture for optional layers (see BGM mixing in
    generate_video(), which likewise never fails the video over a bad music file).
    """
    try:
        clip = ImageClip(logo_path)
        target_width = max(1, int(video_width * scale_pct))
        clip = clip.resized(width=target_width)
        clip = clip.with_opacity(max(0.0, min(1.0, opacity)))

        margin_x = video_width * (margin_pct / 100.0)
        margin_y = video_height * (margin_pct / 100.0)
        if position == "top_left":
            xy = (margin_x, margin_y)
        elif position == "bottom_left":
            xy = (margin_x, video_height - clip.h - margin_y)
        elif position == "bottom_right":
            xy = (video_width - clip.w - margin_x, video_height - clip.h - margin_y)
        else:  # "top_right" and any unrecognized value fall back to the schema default corner
            xy = (video_width - clip.w - margin_x, margin_y)

        return clip.with_position(xy).with_duration(duration)
    except Exception as exc:
        logger.warning(f"failed to build logo overlay clip: {logo_path}, error: {exc}")
        return None


def generate_video(
    video_path: str,
    audio_path: str,
    subtitle_path: str,
    output_file: str,
    params: VideoParams,
    bgm_file_override: str | None = None,
    quality_stats: dict | None = None,
) -> bool:
    """
    合成最终视频，并返回本次背景音乐处理是否成功。

    返回值只描述 BGM 处理状态：没有请求 BGM 或成功混合时返回 True；请求了
    BGM 但加载、特效或混合失败时返回 False。即使 BGM 失败仍会继续输出只有
    旁白的视频，让任务编排层决定是否向用户展示降级警告。

    quality_stats（可选）：Render Quality Report（roadmap Phase 10）的统计信息落地点，
    调用方传入一个可变 dict 即可选择性接收 "achieved_lufs"（音频母带处理实际达到的
    响度）；不传则完全不影响现有行为。
    """
    aspect = VideoAspect(params.video_aspect)
    video_width, video_height = aspect.to_resolution()

    logger.info(f"generating video: {video_width} x {video_height}")
    logger.info(f"  ① video: {video_path}")
    logger.info(f"  ② audio: {audio_path}")
    logger.info(f"  ③ subtitle: {subtitle_path}")
    logger.info(f"  ④ output: {output_file}")

    # https://github.com/harry0703/MoneyPrinterTurbo/issues/217
    # PermissionError: [WinError 32] The process cannot access the file because it is being used by another process: 'final-1.mp4.tempTEMP_MPY_wvf_snd.mp3'
    # write into the same directory as the output file
    output_dir = os.path.dirname(output_file)

    font_path = ""
    if params.subtitle_enabled:
        if not params.font_name:
            params.font_name = "tahoma.ttf"
        font_path = os.path.join(utils.font_dir(), params.font_name)
        if os.name == "nt":
            font_path = font_path.replace("\\", "/")

        logger.info(f"  ⑤ font: {font_path}")

    def resolve_subtitle_background_color():
        # 兼容历史参数：API 里 `text_background_color` 既可能是布尔值，
        # 也可能是实际颜色字符串。统一在这里归一化，避免把 True/False
        # 直接传给 TextClip 后出现不可预期的渲染结果。
        if isinstance(params.text_background_color, bool):
            return "#000000" if params.text_background_color else None
        return params.text_background_color

    def create_text_clip(subtitle_item):
        params.font_size = int(params.font_size)
        params.stroke_width = int(params.stroke_width)
        phrase = subtitle_item[1]
        max_width = video_width * 0.9
        bg_color = resolve_subtitle_background_color()
        rounded_bg_enabled = bool(
            getattr(params, "rounded_subtitle_background", False) and bg_color
        )
        has_subtitle_background = bool(bg_color)
        # 圆角背景按文字真实宽度生成，左右留白应更克制；旧矩形背景仍保留
        # 较大的安全边距，避免历史配置中的长字幕贴边或被裁切。
        padding_ratio = 0.4 if rounded_bg_enabled else 0.6
        pad_x = int(params.font_size * padding_ratio) if has_subtitle_background else 0
        # 字幕背景需要给文字左右留出明确内边距。先从可用宽度中扣除
        # padding 再换行，避免长英文或大字号刚好撑满 90% 视频宽度后，
        # 文字贴到背景框边缘，看起来像被裁切。普通矩形背景和圆角背景
        # 都走这条逻辑；无背景字幕则保持原有最大宽度。
        text_max_width = max(1, int(max_width) - 2 * pad_x)
        wrapped_txt, txt_height = wrap_text(
            phrase,
            max_width=text_max_width,
            font=font_path,
            fontsize=params.font_size,
        )
        # 换行必须按逻辑顺序的原文完成（依赖空格分词），阿拉伯语整形/重排
        # 只能在这之后逐行处理，否则重排后的可视顺序会破坏按宽度换行的结果。
        wrapped_txt = "\n".join(
            _shape_bidi_line(line) for line in wrapped_txt.split("\n")
        )
        interline = int(params.font_size * 0.25)
        line_count = wrapped_txt.count("\n") + 1
        vertical_padding = int(params.font_size * 0.35)
        # Pillow/MoviePy 会把描边向字形上下两侧扩张，并把这部分计入每一行
        # 的行进高度。若只在整个字幕块外增加一次描边留白，粗描边多行文本
        # 仍会逐行累积误差。这里按实际行数计入双侧描边空间，默认细描边只
        # 增加少量高度，而“小字号 + 粗描边 + 多行”也能完整显示。
        stroke_padding = int(params.stroke_width * 2 * line_count)
        text_clip_margin_y = max(
            int(params.font_size * 0.3), int(params.stroke_width * 2)
        )
        # MoviePy 在 `method=label` 下会自动收缩文本框高度，遇到多行字幕、
        # 描边或背景色时，容易把最后一行的下半部分裁掉。这里显式传入
        # 一个更保守的高度，把行间距和额外上下留白一并算进去，保证字幕
        # 背景框与文字本身都能完整渲染出来。
        clip_h = int(
            txt_height
            + vertical_padding
            + (interline * line_count)
            + stroke_padding
        )

        if rounded_bg_enabled:
            # 圆角背景需要贴合文字宽度，而不是沿用 90% 视频宽度。这里先用
            # PIL 测量最长一行文字，再加水平内边距，避免短字幕出现过宽底板。
            try:
                font = ImageFont.truetype(font_path, params.font_size)
                text_w = max(
                    int(font.getbbox(line)[2] - font.getbbox(line)[0])
                    for line in wrapped_txt.split("\n")
                )
            except Exception as exc:
                logger.warning(
                    f"failed to measure subtitle text width, fallback to max width: {str(exc)}"
                )
                text_w = int(max_width)

            box_w = max(1, min(int(max_width), text_w + 2 * pad_x))
            radius = max(8, int(params.font_size * 0.4))
            text_clip = TextClip(
                text=wrapped_txt,
                font=font_path,
                font_size=params.font_size,
                color=params.text_fore_color,
                bg_color=None,
                stroke_color=params.stroke_color,
                stroke_width=params.stroke_width,
                interline=interline,
                size=(box_w, None),
                text_align="center",
                margin=(0, text_clip_margin_y),
            )
            clip_h = max(clip_h, text_clip.h)
            bg_clip = _rounded_subtitle_background_clip(
                width=box_w,
                height=clip_h,
                color=bg_color,
                alpha=140,
                radius=radius,
            )
            text_position = _get_visible_center_position(text_clip, box_w, clip_h)
            _clip = CompositeVideoClip(
                [bg_clip, text_clip.with_position(text_position)],
                size=(box_w, clip_h),
            )
        elif bg_color:
            size = (
                int(max_width),
                clip_h,
            )
            text_clip = TextClip(
                text=wrapped_txt,
                font=font_path,
                font_size=params.font_size,
                color=params.text_fore_color,
                bg_color=None,
                stroke_color=params.stroke_color,
                stroke_width=params.stroke_width,
                interline=interline,
                size=(int(max_width), None),
                text_align="center",
                margin=(0, text_clip_margin_y),
            )
            size = (size[0], max(size[1], text_clip.h))
            bg_clip = _rounded_subtitle_background_clip(
                width=size[0],
                height=size[1],
                color=bg_color,
                alpha=255,
                radius=0,
            )
            text_position = _get_visible_center_position(text_clip, size[0], size[1])
            _clip = CompositeVideoClip(
                [bg_clip, text_clip.with_position(text_position)],
                size=size,
            )
        else:
            size = (
                int(max_width),
                clip_h,
            )
            _clip = TextClip(
                text=wrapped_txt,
                font=font_path,
                font_size=params.font_size,
                color=params.text_fore_color,
                bg_color=None,
                stroke_color=params.stroke_color,
                stroke_width=params.stroke_width,
                interline=interline,
                size=size,
                text_align="center",
            )
        duration = subtitle_item[0][1] - subtitle_item[0][0]
        _clip = _clip.with_start(subtitle_item[0][0])
        _clip = _clip.with_end(subtitle_item[0][1])
        _clip = _clip.with_duration(duration)
        if params.subtitle_position == "bottom":
            _clip = _clip.with_position(("center", video_height * 0.95 - _clip.h))
        elif params.subtitle_position == "top":
            _clip = _clip.with_position(("center", video_height * 0.05))
        elif params.subtitle_position == "custom":
            # Ensure the subtitle is fully within the screen bounds
            margin = 10  # Additional margin, in pixels
            max_y = video_height - _clip.h - margin
            min_y = margin
            custom_y = (video_height - _clip.h) * (params.custom_position / 100)
            custom_y = max(
                min_y, min(custom_y, max_y)
            )  # Constrain the y value within the valid range
            _clip = _clip.with_position(("center", custom_y))
        else:  # center
            _clip = _clip.with_position(("center", "center"))
        return _clip

    # MoviePy 的 CompositeAudioClip.close() 不会关闭子 AudioFileClip。这里用
    # ExitStack 显式持有所有原始文件 reader，确保成功、字幕异常、混音失败和
    # 视频写入失败等路径都能释放 FFmpeg 子进程，尤其避免 Windows 文件被占用。
    with ExitStack() as clip_stack:
        source_video_clip = clip_stack.enter_context(
            _open_video_clip_quietly(video_path)
        )
        voice_source_clip = clip_stack.enter_context(AudioFileClip(audio_path))
        video_clip = source_video_clip
        audio_clip = voice_source_clip.with_effects(
            [afx.MultiplyVolume(params.voice_volume)]
        )

        def make_textclip(text):
            return TextClip(
                text=text,
                font=font_path,
                font_size=params.font_size,
            )

        # Subtitle text layers and the logo overlay are both optional layers stacked onto the
        # same base clip — collected into one list so a single CompositeVideoClip() call handles
        # every combination (subtitles only, logo only, both, or neither), rather than nesting
        # the logo inside the subtitle-only branch and silently skipping it otherwise.
        overlay_layers = [video_clip]
        # Populated from subtitle cue timings below (if subtitles are enabled) and used by the
        # BGM ducking step further down — narration timing is the whole signal ducking needs,
        # and subtitle cues already line up with it word-for-word, so no separate analysis pass.
        speech_windows: list[tuple[float, float]] = []

        if subtitle_path and os.path.exists(subtitle_path):
            sub = clip_stack.enter_context(
                SubtitlesClip(
                    subtitles=subtitle_path,
                    encoding="utf-8",
                    make_textclip=make_textclip,
                )
            )
            for item in sub.subtitles:
                speech_windows.append((float(item[0][0]), float(item[0][1])))
                overlay_layers.append(create_text_clip(subtitle_item=item))

        if params.logo_enabled and params.logo_file:
            try:
                resolved_logo_path = logo_service.resolve_logo_file(params.logo_file)
            except ValueError as exc:
                logger.warning(
                    f"skipping logo overlay, invalid logo path: {params.logo_file}, "
                    f"error: {exc}"
                )
                resolved_logo_path = ""
            if resolved_logo_path:
                logo_clip = _build_logo_clip(
                    resolved_logo_path,
                    video_width,
                    video_height,
                    params.logo_position or "top_right",
                    params.logo_scale if params.logo_scale is not None else 0.15,
                    params.logo_margin if params.logo_margin is not None else 3.0,
                    params.logo_opacity if params.logo_opacity is not None else 1.0,
                    video_clip.duration,
                )
                if logo_clip is not None:
                    overlay_layers.append(logo_clip)
                    clip_stack.callback(logo_clip.close)

        if len(overlay_layers) > 1:
            video_clip = CompositeVideoClip(overlay_layers)
            clip_stack.callback(video_clip.close)

        bgm_enabled = bgm_service.should_use_bgm(
            params.bgm_type, params.bgm_volume
        )
        if not bgm_enabled and params.bgm_type:
            # 所有 BGM 来源共用这一条短路规则。音量不大于 0 时不能解析随机或
            # 自定义文件，也不能加载提供商返回的文件，避免无意义的 IO 和混音。
            logger.info(
                f"skipping background music because volume is not positive: "
                f"type={params.bgm_type}, volume={params.bgm_volume}"
            )

        # 提供商配乐可由任务编排层直接传入对应文件。None 表示沿用随机/自定义
        # BGM 解析，空字符串明确禁用本条 BGM；但任何来源都必须先通过通用音量规则。
        bgm_file = ""
        if bgm_enabled:
            bgm_file = (
                bgm_file_override
                if bgm_file_override is not None
                else get_bgm_file(
                    bgm_type=params.bgm_type,
                    bgm_file=params.bgm_file,
                )
            )
        bgm_mix_succeeded = True
        if bgm_file:
            try:
                bgm_effects = [
                    afx.MultiplyVolume(params.bgm_volume),
                    afx.AudioFadeOut(3),
                ]
                # 服务内解析的随机/自定义音乐可能比成片短，需要循环铺满；任务层
                # 通过 override 传入的文件表示提供商已经完成时长适配。这里依据
                # 文件来源决定是否循环，避免今后每增加一个提供商都修改名称白名单。
                if bgm_file_override is None:
                    bgm_effects.append(afx.AudioLoop(duration=video_clip.duration))
                bgm_source_clip = clip_stack.enter_context(AudioFileClip(bgm_file))
                bgm_clip = bgm_source_clip.with_effects(bgm_effects)

                # Phase 5 ducking: quiet the BGM under narration, let it swell in the gaps
                # between sentences — reuses subtitle cue timing already captured above as the
                # narration-active signal, no separate audio analysis. Skipped (silently, not
                # an error) when there's nothing to duck against, e.g. subtitles disabled.
                if speech_windows:
                    ducked_bgm_path = _duck_bgm_clip(
                        bgm_clip, speech_windows, output_dir
                    )
                    if ducked_bgm_path:
                        bgm_clip = clip_stack.enter_context(AudioFileClip(ducked_bgm_path))
                        clip_stack.callback(lambda p=ducked_bgm_path: delete_files(p))

                audio_clip = CompositeAudioClip([audio_clip, bgm_clip])
            except Exception:
                bgm_mix_succeeded = False
                # 记录完整堆栈和稳定上下文，便于区分文件解码、MoviePy 特效和
                # CompositeAudioClip 失败；文件内容与 API Key 不会进入日志。
                logger.exception(
                    f"failed to mix background music: type={params.bgm_type}, "
                    f"file={bgm_file}"
                )

        final_video_clip = video_clip.with_audio(audio_clip)
        clip_stack.callback(final_video_clip.close)
        # 显式沿用输入音频的采样率；如果取不到，再回退 MoviePy 默认的 44100Hz。
        # 这样可以减少不同环境，尤其 Docker 中再次重采样带来的音质波动。
        output_audio_fps = int(getattr(audio_clip, "fps", 0) or 44100)
        quality_preset_value = getattr(
            params.video_quality_preset, "value", params.video_quality_preset
        )
        encode_preset, encode_crf = ffmpeg_filters.get_encode_quality_settings(
            quality_preset_value
        )
        _write_videofile_with_codec_fallback(
            final_video_clip,
            output_file=output_file,
            codec=_get_configured_video_codec(),
            audio_codec=audio_codec,
            audio_fps=output_audio_fps,
            audio_bitrate=audio_bitrate,
            temp_audiofile_path=_get_temp_audio_dir(output_dir),
            threads=params.n_threads or 2,
            logger=None,
            fps=fps,
            preset=encode_preset,
            ffmpeg_params=["-crf", encode_crf],
        )
        # Phase 5 mastering: normalize final loudness to a consistent target and add a
        # safety limiter, regardless of whether BGM mixing ran — narration-only renders
        # get the same consistent loudness target as BGM-mixed ones.
        achieved_lufs = _apply_audio_mastering(output_file, threads=params.n_threads or 2)
        if quality_stats is not None and achieved_lufs is not None:
            quality_stats["achieved_lufs"] = achieved_lufs
        return bgm_mix_succeeded


def preprocess_video(
    materials: List[MaterialInfo],
    clip_duration=4,
    video_aspect: VideoAspect = VideoAspect.portrait,
):
    fill_width, fill_height = VideoAspect(video_aspect).to_resolution()
    # WebUI 在某些二次生成场景下可能传入空素材列表，这里直接返回空结果，避免抛出 NoneType 异常。
    if not materials:
        return []

    # 仅返回通过预处理校验的素材，避免低分辨率图片继续进入后续的视频合成流程。
    valid_materials = []
    local_videos_dir = utils.storage_dir("local_videos", create=True)

    for material in materials:
        if not material.url:
            continue

        try:
            material_source_path = file_security.resolve_path_within_directory(
                local_videos_dir, material.url
            )
        except ValueError as exc:
            # local video_source 的素材路径来自 API 参数，必须限制在专用素材目录。
            # 允许用户传文件名，也兼容历史返回的绝对路径，但不允许逃逸到系统
            # 其他目录，避免任意文件读取或通过 MoviePy 探测本地敏感文件。
            logger.warning(
                f"skip unsafe local material: {material.url}, "
                f"local_videos_dir: {local_videos_dir}, error: {str(exc)}"
            )
            continue

        ext = utils.parse_extension(material_source_path)
        try:
            # 图片素材直接按图片方式读取，避免先走 VideoFileClip 误判后触发不稳定的回退分支。
            if ext in const.FILE_TYPE_IMAGES:
                clip, material_source_path = _open_image_clip_with_fallback(
                    material_source_path
                )
            else:
                clip = _open_video_clip_quietly(material_source_path)
        except Exception:
            # 非标准扩展名或探测失败时再回退到图片模式，兼容历史上直接传本地图片路径的情况。
            try:
                clip, material_source_path = _open_image_clip_with_fallback(
                    material_source_path
                )
            except Exception as exc:
                logger.warning(
                    f"skip unreadable local material: {material.url}, error: {str(exc)}"
                )
                continue
        try:
            width = clip.size[0]
            height = clip.size[1]
            if not is_material_resolution_acceptable(width, height):
                logger.warning(
                    f"low resolution material: {width}x{height}, minimum "
                    f"{_MIN_MATERIAL_DIMENSION}x{_MIN_MATERIAL_DIMENSION} required "
                    f"(tolerance {_MIN_DIMENSION_TOLERANCE}px)"
                )
                # 探测到低分辨率素材后立即关闭资源，并且不要把该素材返回给后续流程。
                close_clip(clip)
                continue

            if ext in const.FILE_TYPE_IMAGES:
                logger.info(f"processing image: {material_source_path}")
                # 探测尺寸时已经打开过一次素材，这里先释放探测句柄，再重新创建用于导出的图片 clip。
                close_clip(clip)
                # Cover-crop to the project's aspect first — otherwise a source image whose
                # native aspect doesn't match video_aspect renders letterboxed instead of
                # full-bleed (see _cover_crop_image_file docstring).
                try:
                    filled_path = _cover_crop_image_file(
                        material_source_path, fill_width, fill_height
                    )
                except Exception as exc:
                    logger.warning(
                        f"failed to cover-crop image, using original: "
                        f"{material_source_path}, error: {str(exc)}"
                    )
                    filled_path = material_source_path
                # Create an image clip and set its duration to 3 seconds
                clip = (
                    ImageClip(filled_path)
                    .with_duration(clip_duration)
                    .with_position("center")
                )
                # Apply a zoom effect using the resize method.
                # A lambda function is used to make the zoom effect dynamic over time.
                # The zoom effect starts from the original size and gradually scales up to 120%.
                # t represents the current time, and clip.duration is the total duration of the clip (3 seconds).
                # Note: 1 represents 100% size, so 1.2 represents 120% size.
                zoom_clip = clip.resized(
                    lambda t: 1 + (clip_duration * 0.03) * (t / clip.duration)
                )

                # Optionally, create a composite video clip containing the zoomed clip.
                # This is useful when you want to add other elements to the video.
                final_clip = CompositeVideoClip([zoom_clip])

                # Output the video to a file.
                video_file = f"{material_source_path}.mp4"
                final_clip.write_videofile(video_file, fps=30, logger=None)
                close_clip(clip)
                close_clip(final_clip)
                material.url = video_file
                logger.success(f"image processed: {video_file}")
            else:
                # 普通视频素材只需要读取尺寸做校验，校验完成后立即释放句柄即可。
                close_clip(clip)
                # Update url to the resolved absolute path so that downstream
                # stages (combine_videos) can open the file without re-resolving.
                material.url = material_source_path
        except Exception:
            close_clip(clip)
            raise

        valid_materials.append(material)

    return valid_materials
