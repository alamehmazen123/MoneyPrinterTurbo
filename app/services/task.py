import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from functools import partial
from os import path
from uuid import uuid4

from loguru import logger

from app.config import config
from app.models import const
from app.models.schema import VideoAspect, VideoConcatMode, VideoParams
from app.services import bgm as bgm_service
from app.services import canva as canva_service
from app.services import (
    elevenlabs_music,
    llm,
    loomloom,
    material,
    sonilo,
    subtitle,
    task_artifacts,
    telegram_bot,
    twelvelabs,
    video,
    voice,
)
from app.services.project_manager import ProjectManager
from app.services import upload_post
from app.services import state as sm
from app.services.utils import ffmpeg_filters
from app.utils import file_security, utils


# 发布请求最长可等待数分钟，不能继续占用视频生成任务的并发名额。
# 固定大小的线程池将发布吞吐限制在可控范围内，同时让视频产物生成后
# 立即进入完成状态。
_cross_post_executor = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="mpt-cross-post",
)
_cross_post_max_pending_tasks = max(
    1,
    int(config.app.get("upload_post_max_pending_tasks", 10)),
)
_cross_post_slots = threading.BoundedSemaphore(_cross_post_max_pending_tasks)
_cross_post_registry_lock = threading.RLock()
_cross_post_futures: dict[str, Future] = {}
_cross_post_process_owner = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex}"
_ACTIVE_CROSS_POST_STATES = {
    const.CROSS_POST_STATE_PENDING,
    const.CROSS_POST_STATE_PROCESSING,
}
_CROSS_POST_STATE_WRITE_ATTEMPTS = 3
_CROSS_POST_STATE_RETRY_DELAY_SECONDS = 0.1
_LOOMLOOM_STATE_WRITE_ATTEMPTS = 3
_LOOMLOOM_STATE_RETRY_DELAY_SECONDS = 0.1
_INTERRUPTED_CROSS_POST_ERROR = (
    "cross-posting was interrupted before the process completed"
)
# Map upload-post platform ids to the social platform names llm.py accepts.
_CROSS_POST_SOCIAL_PLATFORMS = {
    "tiktok": "tiktok",
    "instagram": "instagram_reels",
    "facebook": "facebook_reels",
}
# 视频配乐服务只需实现 ``is_enabled`` 和 ``generate_bgm``。供应商差异集中在
# 文件扩展名、领域异常和 WebUI 警告代码；任务编排、0 音量短路及失败降级
# 全部复用同一路径，避免后续新增供应商时维护多份相似流程。
_VIDEO_MUSIC_PROVIDERS = {
    "sonilo": {
        "service": sonilo,
        "error_type": sonilo.SoniloError,
        "suffix": ".m4a",
        "warning_code": "sonilo_bgm_failed",
        "display_name": "Sonilo",
    },
    "elevenlabs": {
        "service": elevenlabs_music,
        "error_type": elevenlabs_music.ElevenLabsMusicError,
        "suffix": ".mp3",
        "warning_code": "elevenlabs_bgm_failed",
        "display_name": "ElevenLabs",
    },
}

# Render Quality Report thresholds (video-quality roadmap Phase 10) — informational only, never
# fail a render. Surfaces numbers each phase already computes rather than adding a new analysis
# engine; a small margin from target is normal and not worth flagging, so these are set to catch
# only genuinely off results.
_LOUDNESS_OFF_TARGET_DELTA_LUFS = 2.0
_HIGH_DUPLICATE_RATE_THRESHOLD = 3


def _get_video_music_prompt(params: VideoParams) -> str:
    """
    读取当前视频配乐供应商实际使用的提示词。

    新任务统一使用供应商无关字段；旧 Sonilo CLI 参数和历史任务仍可能只有
    ``sonilo_bgm_prompt``，因此仅在 Sonilo 通用字段为空时读取旧字段。
    """
    prompt = str(params.video_music_prompt or "").strip()
    if params.bgm_type == "sonilo" and not prompt:
        prompt = str(params.sonilo_bgm_prompt or "").strip()
    return prompt


def is_task_busy(task: dict | None) -> bool:
    """判断任务是否仍在生成或发布，供所有删除入口复用。"""
    if not task:
        return False

    state = task.get("state")
    try:
        state = int(state)
    except (TypeError, ValueError):
        pass

    # 视频生成和跨平台发布都可能继续读取任务目录。统一视为忙碌状态，
    # 可以避免 API 与 WebUI 分别维护规则后出现一个允许删除、另一个禁止
    # 删除的不一致行为。
    return (
        state == const.TASK_STATE_PROCESSING
        or task.get("cross_post_state") in _ACTIVE_CROSS_POST_STATES
    )


def _register_cross_post_future(task_id: str, future: Future) -> None:
    """登记当前进程持有的发布 Future，供启动恢复和测试判断真实运行状态。"""
    with _cross_post_registry_lock:
        _cross_post_futures[task_id] = future


def _unregister_cross_post_future(task_id: str, future: Future | None = None) -> None:
    """仅移除匹配的 Future，避免旧回调误删同任务后续注册的新工作。"""
    with _cross_post_registry_lock:
        current = _cross_post_futures.get(task_id)
        if current is None or (future is not None and current is not future):
            return
        _cross_post_futures.pop(task_id, None)


def _is_cross_post_active_in_process(task_id: str) -> bool:
    """判断当前进程是否仍持有未结束的发布任务。"""
    with _cross_post_registry_lock:
        future = _cross_post_futures.get(task_id)
        return future is not None and not future.done()


def _is_windows_process_alive(process_id: int) -> bool:
    """通过只读 Win32 API 判断进程状态，避免用 os.kill 误终止进程。"""
    import ctypes

    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5
    error_invalid_parameter = 87
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # ctypes 默认把未声明的返回值当作 32 位 int。Windows 64 位进程句柄可能
    # 因此被截断，必须显式声明 Win32 函数签名后再调用。
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(
        process_query_limited_information,
        False,
        process_id,
    )
    if not handle:
        error_code = ctypes.get_last_error()
        if error_code == error_invalid_parameter:
            return False
        if error_code == error_access_denied:
            # 进程存在但当前用户无查询权限时，必须保守地视为存活，避免错误
            # 回收其它账户正在执行的发布任务。
            return True
        logger.warning(
            "failed to open cross-post owner process on Windows, "
            f"process_id: {process_id}, error_code: {error_code}"
        )
        return True

    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            error_code = ctypes.get_last_error()
            logger.warning(
                "failed to read cross-post owner process state on Windows, "
                f"process_id: {process_id}, error_code: {error_code}"
            )
            return True
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _is_cross_post_owner_alive(owner: str | None) -> bool:
    """判断持久化发布任务的本机进程是否仍存在。"""
    if not owner:
        return False

    try:
        hostname, process_id_text, _ = owner.split(":", 2)
        process_id = int(process_id_text)
    except (TypeError, ValueError):
        logger.warning(f"invalid cross-post owner metadata: {owner}")
        return False

    # 无法可靠探测其它主机上的进程。共享 Redis 的多主机部署中必须保守地
    # 视为仍在运行，避免当前节点误删另一节点正在读取的视频文件。
    if hostname != socket.gethostname():
        return True

    # 当前进程内是否仍有真实发布工作，已经由 Future 注册表准确判断。运行到
    # 这里说明注册表中没有对应 Future，即使 owner 与当前进程完全一致，也应
    # 视为已中断；这可以覆盖终态写入持续失败、Future 已结束的场景。
    if process_id == os.getpid():
        return False

    # Windows 的 os.kill(pid, 0) 与 POSIX 语义不同，可能直接终止目标进程。
    # 使用只申请查询权限的 Win32 API，不向目标进程发送任何信号。
    if os.name == "nt":
        return _is_windows_process_alive(process_id)

    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        logger.warning(
            f"failed to inspect cross-post owner process, owner: {owner}, error: {exc}"
        )
        return True
    return True


def _existing_video_subject(task_id: str) -> str | None:
    """Reads video_subject off whatever task record already exists in sm.state, if any.
    MemoryState.update_task() replaces the whole task dict rather than merging (RedisState's
    per-field HSET does merge, but MemoryState doesn't) — so the post-generation Edit feature's
    task.py functions (regenerate_clip/regenerate_subtitle_line/reorder_clip/undo_last_edit),
    which reuse the original generation's task_id and transition it through PROCESSING/COMPLETE
    again, must capture this before their first update_task() call and thread it through
    explicitly, or the WebUI's download-filename lookup (task.get("video_subject")) goes blank
    after a successful edit."""
    try:
        existing_task = sm.state.get_task(task_id)
    except Exception:
        return None
    return (existing_task or {}).get("video_subject")


def _mark_task_failed(
    task_id: str,
    stage: str,
    error: str,
    details: dict | None = None,
) -> dict:
    """记录结构化失败信息，并保留任务失败前已经到达的进度。"""
    existing_task = None
    try:
        existing_task = sm.state.get_task(task_id)
    except Exception as exc:
        logger.warning(f"failed to read task state before failure update: {exc}")

    # 具体服务函数通常比编排层拥有更准确的错误原因。后续的空结果检查
    # 不能再用通用文案覆盖它，否则 API 调用方仍然只能看到模糊信息。
    if (
        existing_task
        and existing_task.get("state") == const.TASK_STATE_FAILED
        and existing_task.get("error")
    ):
        return existing_task

    message = str(error or "unknown task error").strip()
    progress = int((existing_task or {}).get("progress", 0) or 0)
    logger.error(f"task failed, task_id: {task_id}, stage: {stage}, error: {message}")
    failure = {
        "task_id": task_id,
        "state": const.TASK_STATE_FAILED,
        "progress": progress,
        "failed_stage": stage,
        "error": message,
    }
    # 某些外部任务已经创建了可用于恢复或排障的远端 ID。失败状态需要保留
    # 这些非敏感字段，但不能允许调用方覆盖统一的状态、进度和错误结构。
    failure_details = {
        key: value for key, value in dict(details or {}).items() if key not in failure
    }
    failure.update(failure_details)
    sm.state.update_task(
        task_id,
        state=failure["state"],
        progress=failure["progress"],
        failed_stage=failure["failed_stage"],
        error=failure["error"],
        **failure_details,
    )
    return failure


def generate_script(task_id, params):
    logger.info("\n\n## generating video script")
    video_script = params.video_script.strip()
    if not video_script:
        video_script = llm.generate_script(
            video_subject=params.video_subject,
            language=params.video_language,
            paragraph_number=params.paragraph_number,
            video_script_prompt=params.video_script_prompt,
            custom_system_prompt=params.custom_system_prompt,
            target_seconds=params.target_video_length,
            project_dna=getattr(params, "project_dna", None),
        )
    else:
        logger.debug(f"video script: \n{video_script}")

    if not video_script:
        _mark_task_failed(task_id, "script", "failed to generate video script")
        return None

    return video_script


def generate_terms(task_id, params, video_script):
    logger.info("\n\n## generating video terms")
    video_terms = params.video_terms
    if not video_terms:
        # 开启素材按文案顺序匹配后，关键词本身也必须按脚本叙事顺序生成；
        # 否则后续即使顺序下载和顺序拼接，也只能复用一组全局主题词，
        # 无法改善“后面内容的画面提前出现”的问题。
        video_terms = llm.generate_terms(
            video_subject=params.video_subject,
            video_script=video_script,
            amount=8 if params.match_materials_to_script else 5,
            match_script_order=params.match_materials_to_script,
        )
    else:
        if isinstance(video_terms, str):
            video_terms = [term.strip() for term in re.split(r"[,，]", video_terms)]
        elif isinstance(video_terms, list):
            video_terms = [term.strip() for term in video_terms]
        else:
            raise ValueError("video_terms must be a string or a list of strings.")

        logger.debug(f"video terms: {utils.to_json(video_terms)}")

    if not video_terms:
        _mark_task_failed(
            task_id,
            "terms",
            "failed to generate video search terms",
        )
        return None

    # 可选的 TwelveLabs Marengo 语义重排：未启用时返回原顺序，无任何副作用。
    # 顺序匹配模式下关键词顺序本身就是脚本叙事顺序，必须保持原样，故跳过。
    if not params.match_materials_to_script:
        video_terms = twelvelabs.rerank_terms_by_subject(
            video_subject=params.video_subject,
            search_terms=video_terms,
        )

    return video_terms


def generate_shot_plan(task_id, params, video_script):
    """
    Structured shot plan (video-quality roadmap Release 4, Phase 14) — opt-in, off by default.
    Only runs when params.use_shot_plan is set and there's actually something to search for
    ("local" materials have no search step at all). Returns [] on any failure or when disabled;
    callers fall back to the flat generate_terms() list already computed above, the same
    graceful-degradation posture llm.generate_shot_plan itself already follows.
    """
    if not getattr(params, "use_shot_plan", False) or params.video_source == "local":
        return []

    logger.info("\n\n## generating shot plan")
    shot_plan = llm.generate_shot_plan(
        video_subject=params.video_subject,
        video_script=video_script,
        project_dna=getattr(params, "project_dna", None),
        target_seconds=params.target_video_length,
    )
    if not shot_plan:
        logger.warning(
            "shot plan generation failed or returned nothing, "
            "falling back to keyword search"
        )
        return []

    return shot_plan


def save_script_data(task_id, video_script, video_terms, params):
    script_data = {
        "script": video_script,
        "search_terms": video_terms,
        "params": params,
    }
    task_artifacts.write_script_data(task_id, script_data)


def resolve_custom_audio_file(
    task_id: str,
    custom_audio_file: str | None,
    *,
    allow_server_file_input: bool = False,
) -> str:
    requested_file = (custom_audio_file or "").strip()
    if not requested_file:
        return ""

    task_dir = utils.task_dir(task_id)
    try:
        return file_security.resolve_path_within_directory(
            task_dir,
            requested_file,
        )
    except ValueError as exc:
        task_dir_error = exc

    # A missing path that otherwise stays inside the task directory is safe to
    # report precisely. Paths outside that boundary use the same generic error
    # regardless of whether they exist, so callers cannot probe the host filesystem.
    if str(task_dir_error) == "file does not exist":
        raise task_dir_error

    # HTTP requests and other untrusted callers must never turn a submitted path
    # into a server-side file read. WebUI uploads already live in the task directory;
    # only the local CLI explicitly opts into resolving files elsewhere on the host.
    if not allow_server_file_input:
        raise ValueError(
            "custom audio file must be stored within the current task directory"
        ) from task_dir_error

    server_audio_file = path.realpath(
        requested_file
        if path.isabs(requested_file)
        else path.join(utils.root_dir(), requested_file)
    )
    if not path.isabs(requested_file):
        project_root = path.realpath(utils.root_dir())
        try:
            if path.commonpath([project_root, server_audio_file]) != project_root:
                raise ValueError(
                    "relative custom audio paths must stay within the project directory"
                )
        except ValueError as exc:
            raise ValueError(
                "custom audio file must be task-local or an existing server-side file"
            ) from exc

    if not path.isfile(server_audio_file):
        raise ValueError(
            "custom audio file does not exist or is not a file"
        ) from task_dir_error

    return server_audio_file


def _resolve_reusable_voice_preview(
    task_id: str,
    params,
    video_script: str,
    voice_preview: dict | None,
) -> tuple[str, float, object] | None:
    """
    校验并解析 WebUI 提交的完整试听缓存。

    该载荷不是公开 API 参数，只能来自当前进程的 WebUI。即便如此，后台任务
    仍重新核对文案和全部配音参数，并限制音频位于当前任务目录；任何不一致都
    回退普通 TTS，不让过期试听污染正式成片。
    """
    if not voice_preview:
        return None

    expected_values = {
        "script": str(video_script or "").strip(),
        "voice_name": params.voice_name,
        "voice_rate": float(params.voice_rate),
        "voice_volume": float(params.voice_volume),
    }
    if not math.isclose(float(params.voice_volume), 1.0) or any(
        voice_preview.get(key) != value for key, value in expected_values.items()
    ):
        logger.info(
            f"skip stale voice preview cache, task_id: {task_id}, "
            "reason: voice parameters changed"
        )
        return None

    preview_file = path.realpath(str(voice_preview.get("audio_file") or ""))
    task_root = path.realpath(utils.task_dir(task_id))
    try:
        preview_is_task_local = path.commonpath([task_root, preview_file]) == task_root
    except ValueError:
        preview_is_task_local = False

    duration = voice_preview.get("duration")
    sub_maker = voice_preview.get("sub_maker")
    if (
        not preview_is_task_local
        or not path.isfile(preview_file)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or duration <= 0
        or sub_maker is None
    ):
        logger.warning(
            f"skip invalid voice preview cache, task_id: {task_id}, "
            f"audio_file: {preview_file or '<empty>'}"
        )
        return None

    logger.info(
        f"using full voice preview audio, task_id: {task_id}, duration: {duration:.2f}s"
    )
    return preview_file, math.ceil(duration), sub_maker


def generate_audio(
    task_id,
    params,
    video_script,
    voice_preview=None,
    *,
    allow_server_file_input: bool = False,
):
    """
    Generate audio for the video script.
    If a custom audio file is provided, it will be used directly.
    There will be no subtitle maker object returned in this case.
    Otherwise, TTS will be used to generate the audio.
    Returns:
        - audio_file: path to the generated or provided audio file
        - audio_duration: duration of the audio in seconds
        - sub_maker: subtitle maker object if TTS is used, None otherwise
    """
    logger.info("\n\n## generating audio")
    # /audio 和 /subtitle 请求模型不包含 custom_audio_file，
    # 这里统一做兼容读取，避免直调接口时抛属性错误。
    requested_custom_audio_file = getattr(params, "custom_audio_file", None)
    try:
        custom_audio_file = resolve_custom_audio_file(
            task_id,
            requested_custom_audio_file,
            allow_server_file_input=allow_server_file_input,
        )
    except ValueError as exc:
        _mark_task_failed(
            task_id,
            "audio",
            f"invalid custom audio file: {exc}",
        )
        return None, None, None

    if not custom_audio_file:
        reusable_preview = _resolve_reusable_voice_preview(
            task_id,
            params,
            video_script,
            voice_preview,
        )
        if reusable_preview:
            return reusable_preview

        logger.info("no custom audio file provided, using TTS to generate audio.")
        audio_file = path.join(utils.task_dir(task_id), "audio.mp3")
        sub_maker = voice.tts(
            text=video_script,
            voice_name=voice.parse_voice_name(params.voice_name),
            voice_rate=params.voice_rate,
            voice_file=audio_file,
        )
        if sub_maker is None:
            _mark_task_failed(
                task_id,
                "audio",
                "failed to synthesize audio; verify the selected voice and TTS connectivity",
            )
            return None, None, None
        audio_duration = math.ceil(voice.get_audio_duration(sub_maker))
        if audio_duration == 0:
            _mark_task_failed(task_id, "audio", "generated audio duration is zero")
            return None, None, None
        return audio_file, audio_duration, sub_maker
    else:
        logger.info(f"using custom audio file: {custom_audio_file}")
        audio_duration = voice.get_audio_duration(custom_audio_file)
        if audio_duration == 0:
            _mark_task_failed(
                task_id,
                "audio",
                "custom audio duration is zero",
            )
            return None, None, None
        return custom_audio_file, audio_duration, None


def _apply_video_length_cap(task_id, audio_file, audio_duration, params):
    """Non-destructive hard cap for params.target_video_length (see schema.py's docstring). The
    audio generate_audio() just produced — from TTS, a custom upload, or a reused voice preview,
    it doesn't matter which — is copied into audio/original.mp3 and never touched again, so a
    later widened target never loses source material. audio/working.mp3 is what every downstream
    step (subtitle, material duration, combine_videos, generate_video) actually reads: a trimmed
    copy if the audio ran over the cap, otherwise just a copy of the original. Returns
    (audio_file, audio_duration, capped: bool) — capped tells the caller whether to also trim the
    subtitle file after generate_subtitle() runs.
    """
    target_seconds = getattr(params, "target_video_length", None)
    audio_dir = path.join(utils.task_dir(task_id), "audio")
    os.makedirs(audio_dir, exist_ok=True)
    original_path = path.join(audio_dir, "original.mp3")
    working_path = path.join(audio_dir, "working.mp3")

    try:
        shutil.copy2(audio_file, original_path)
    except Exception as e:
        logger.warning(f"failed to preserve original audio for task {task_id}: {e}")
        return audio_file, audio_duration, False

    if target_seconds and audio_duration > target_seconds:
        if voice.trim_audio_file(original_path, working_path, target_seconds):
            logger.info(
                f"trimmed audio to target video length: {audio_duration}s -> {target_seconds}s"
            )
            return working_path, target_seconds, True
        logger.warning(
            f"failed to trim audio to target video length for task {task_id}; "
            "falling back to untrimmed audio"
        )

    shutil.copy2(original_path, working_path)
    return working_path, audio_duration, False


def generate_subtitle(task_id, params, video_script, sub_maker, audio_file):
    """
    Generate subtitle for the video script.
    If subtitle generation is disabled or no subtitle maker is provided, it will return an empty string.
    Otherwise, it will generate the subtitle using the specified provider.
    Returns:
        - subtitle_path: path to the generated subtitle file
    """
    logger.info("\n\n## generating subtitle")
    if not params.subtitle_enabled:
        return ""

    subtitle_path = path.join(utils.task_dir(task_id), "subtitle.srt")
    subtitle_provider = config.app.get("subtitle_provider", "edge").strip().lower()
    logger.info(f"\n\n## generating subtitle, provider: {subtitle_provider}")

    if not subtitle_provider:
        logger.info("subtitle provider is empty, skip subtitle generation")
        return ""

    if sub_maker is None and subtitle_provider != "whisper":
        # 自定义音频不会经过 TTS，因此没有 Edge/Azure 等 TTS 返回的
        # sub_maker 时间轴。只有 Whisper 可以直接从音频文件转写字幕；
        # 其他字幕提供方继续保持原有行为，避免生成错误的空时间轴。
        logger.warning(
            "subtitle maker is missing, skip subtitle generation for provider: "
            f"{subtitle_provider}"
        )
        return ""

    if subtitle_provider == "edge":
        voice.create_subtitle(
            text=video_script, sub_maker=sub_maker, subtitle_file=subtitle_path
        )
        if not os.path.exists(subtitle_path):
            # Edge 字幕偶尔会因为时间轴与文案无法匹配而没有产出文件。这里不能
            # 自动切换到 Whisper，否则首次失败会在用户不知情的情况下下载数 GB
            # 的模型。只有显式配置 Whisper 时才允许加载模型，Edge 失败则保留
            # 无字幕视频并记录原因，避免意外的网络和磁盘开销。
            logger.warning(
                "edge subtitle generation did not produce a subtitle file; "
                "skip subtitles without falling back to whisper"
            )
            return ""

    if subtitle_provider == "whisper":
        subtitle.create(audio_file=audio_file, subtitle_file=subtitle_path)
        logger.info("\n\n## correcting subtitle")
        subtitle.correct(subtitle_file=subtitle_path, video_script=video_script)

    subtitle_lines = subtitle.file_to_subtitles(subtitle_path)
    if not subtitle_lines:
        logger.warning(f"subtitle file is invalid: {subtitle_path}")
        return ""

    return subtitle_path


def _probe_local_materials_duration(local_paths: list[str]) -> float:
    """Sums real per-clip durations for a list of already-preprocessed local material paths, so
    the "Combine Pexels & Local" source can hand Pexels a reduced download budget reflecting
    footage the user already supplied — same probing pattern already used by
    regenerate_clip/apply_edit_plan for replacement-clip durations."""
    total = 0.0
    for path in local_paths:
        try:
            clip = video._open_video_clip_quietly(path)
            total += clip.duration
            video.close_clip(clip)
        except Exception:
            logger.warning(f"failed to probe local material duration: {path}")
    return total


def _gather_layered_materials(
    task_id,
    params,
    video_terms,
    audio_duration,
    layers: tuple[str, ...],
    quality_stats: dict | None = None,
    shot_plan: list[dict] | None = None,
) -> list[str]:
    """Fills the total material-duration budget by walking `layers` in order, each
    contributing footage until the budget is met — the same "collect what's already vetted,
    then fill the remainder from stock search" shape as the "pexels_and_local" source,
    generalized to the Canva-involving combinations (canva / canva_and_local /
    canva_and_pexels / canva_pexels_and_local). Supported layer names: "local", "canva",
    "pexels". Canva only ever supplies images (see material.fetch_canva_images) — they go
    through the same video.preprocess_video() Ken-Burns treatment "local" image materials
    already get, so no separate image pipeline is needed here.

    A layer that fails outright (e.g. Canva not connected) is skipped with a warning rather
    than failing the task — the remaining layers still get a chance to fill the budget; the
    caller decides whether an empty final result is fatal.
    """
    total_budget = audio_duration * params.video_count
    collected_paths: list[str] = []
    collected_duration = 0.0

    for layer in layers:
        remaining_budget = total_budget - collected_duration
        if remaining_budget <= 0:
            break

        if layer == "local":
            preprocessed = video.preprocess_video(
                materials=params.video_materials,
                clip_duration=params.video_clip_duration,
                video_aspect=params.video_aspect,
            )
            layer_paths = [material_info.url for material_info in preprocessed]
            layer_duration = _probe_local_materials_duration(layer_paths)
        elif layer == "canva":
            image_count = max(
                1, math.ceil(remaining_budget / max(1, params.video_clip_duration))
            )
            try:
                canva_materials = material.fetch_canva_images(
                    task_id, count=image_count, video_aspect=params.video_aspect
                )
            except canva_service.CanvaError as exc:
                logger.warning(f"skipping Canva material layer: {exc}")
                canva_materials = []
            preprocessed = video.preprocess_video(
                materials=canva_materials,
                clip_duration=params.video_clip_duration,
                video_aspect=params.video_aspect,
            )
            layer_paths = [material_info.url for material_info in preprocessed]
            layer_duration = _probe_local_materials_duration(layer_paths)
        elif layer == "pexels":
            layer_paths = (
                material.download_videos(
                    task_id=task_id,
                    search_terms=video_terms,
                    source="pexels",
                    video_aspect=params.video_aspect,
                    video_concat_mode=(
                        VideoConcatMode.sequential
                        if params.match_materials_to_script
                        else params.video_concat_mode
                    ),
                    audio_duration=remaining_budget,
                    max_clip_duration=params.video_clip_duration,
                    match_script_order=params.match_materials_to_script,
                    quality_stats=quality_stats,
                    shot_plan=shot_plan,
                )
                or []
            )
            # download_videos() already stops once it has covered remaining_budget, so its
            # actual contribution is capped by construction — no separate probe needed.
            layer_duration = remaining_budget if layer_paths else 0.0
        else:
            continue

        if layer_paths:
            logger.info(
                f"\n\n## {layer} materials covered {layer_duration:.1f}s "
                f"of {total_budget:.1f}s needed"
            )
            collected_paths.extend(layer_paths)
            collected_duration += layer_duration

    return collected_paths


def get_video_materials(
    task_id,
    params,
    video_terms,
    audio_duration,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    quality_stats: dict | None = None,
    shot_plan: list[dict] | None = None,
):
    if params.video_source == "local":
        logger.info("\n\n## preprocess local materials")
        materials = video.preprocess_video(
            materials=params.video_materials,
            clip_duration=params.video_clip_duration,
            video_aspect=params.video_aspect,
        )
        if not materials:
            _mark_task_failed(
                task_id,
                "materials",
                "no valid local video materials were found",
            )
            return None
        return [material_info.url for material_info in materials]
    elif params.video_source == "pexels_and_local":
        logger.info("\n\n## preprocess local materials")
        local_materials = video.preprocess_video(
            materials=params.video_materials,
            clip_duration=params.video_clip_duration,
            video_aspect=params.video_aspect,
        )
        local_paths = [material_info.url for material_info in local_materials]
        local_duration = _probe_local_materials_duration(local_paths)

        total_budget = audio_duration * params.video_count
        remaining_budget = max(0.0, total_budget - local_duration)
        downloaded_videos = []
        if remaining_budget > 0:
            logger.info(
                f"\n\n## downloading remaining videos from pexels "
                f"(local footage already covers {local_duration:.1f}s of {total_budget:.1f}s)"
            )
            downloaded_videos = material.download_videos(
                task_id=task_id,
                search_terms=video_terms,
                source="pexels",
                video_aspect=params.video_aspect,
                video_concat_mode=(
                    VideoConcatMode.sequential
                    if params.match_materials_to_script
                    else params.video_concat_mode
                ),
                audio_duration=remaining_budget,
                max_clip_duration=params.video_clip_duration,
                match_script_order=params.match_materials_to_script,
                quality_stats=quality_stats,
                shot_plan=shot_plan,
            ) or []

        combined = local_paths + downloaded_videos
        if not combined:
            _mark_task_failed(
                task_id,
                "materials",
                "no usable local or Pexels materials found",
            )
            return None
        return combined
    elif params.video_source in (
        "canva",
        "canva_and_local",
        "canva_and_pexels",
        "canva_pexels_and_local",
    ):
        if params.video_source == "canva" and not canva_service.is_connected():
            _mark_task_failed(
                task_id,
                "materials",
                "Canva is not connected — connect it in Settings before using Canva "
                "as a video source",
            )
            return None

        layers_by_source = {
            "canva": ("canva",),
            "canva_and_local": ("local", "canva"),
            "canva_and_pexels": ("canva", "pexels"),
            "canva_pexels_and_local": ("local", "canva", "pexels"),
        }
        logger.info(f"\n\n## gathering materials from {params.video_source}")
        combined = _gather_layered_materials(
            task_id,
            params,
            video_terms,
            audio_duration,
            layers_by_source[params.video_source],
            quality_stats=quality_stats,
            shot_plan=shot_plan,
        )
        if not combined:
            _mark_task_failed(
                task_id,
                "materials",
                f"no usable materials were found for source: {params.video_source}",
            )
            return None
        return combined
    elif params.video_source == "loomloom":
        if not isinstance(
            loomloom_video_request, loomloom.LoomLoomConfirmedVideoRequest
        ):
            _mark_task_failed(
                task_id,
                "materials",
                "LoomLoom video generation requires a confirmed quote",
            )
            return None

        request = loomloom_video_request
        logger.info(
            "\n\n## generating "
            f"{len(request.batch.input_rows)} video materials with LoomLoom"
        )
        run_id = ""
        try:
            request.validate()
            backend = loomloom.LoomLoomVideoBackend(request.settings)
            execution = backend.execute(
                request.batch,
                client_request_id=request.client_request_id,
                listing_version_id=request.listing_version_id,
                confirm=True,
            )
            run_id = execution.run_id
            # execute 返回即表示付费任务已经由远端接受。必须先把 run ID 写入
            # 进程日志，即使 Redis 等状态后端随后不可用，运维人员仍能凭日志
            # 在胜算云侧定位任务，不能让唯一标识只存在于局部变量中。
            logger.info(
                "LoomLoom paid video run created: "
                f"task_id={task_id}, run_id={run_id}, "
                f"listing_version_id={request.listing_version_id}"
            )
            # 付费任务一旦创建就立即记录远端 ID。即使后续轮询超时，日志和任务
            # 状态仍能帮助用户或平台支持人员定位并找回已经生成的产物。状态后端
            # 故障只能降低可观测性，不能中断已经开始计费的远端任务和产物下载。
            _record_loomloom_run_reference(
                task_id=task_id,
                run_id=run_id,
                listing_version_id=request.listing_version_id,
            )
            backend.wait_for_run(run_id)
            return list(
                backend.download_video_results(
                    run_id,
                    utils.task_dir(task_id),
                )
            )
        except (loomloom.LoomLoomError, ValueError) as exc:
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details={
                    "loomloom_run_id": run_id,
                    "loomloom_listing_version_id": request.listing_version_id,
                },
            )
            return None
    else:
        logger.info(f"\n\n## downloading videos from {params.video_source}")
        # 顺序匹配模式只在用户显式开启时生效。这里强制素材下载按关键词顺序
        # 轮询，避免某个早期关键词下载太多素材，把后续脚本主题挤出最终时间线。
        downloaded_videos = material.download_videos(
            task_id=task_id,
            search_terms=video_terms,
            source=params.video_source,
            video_aspect=params.video_aspect,
            video_concat_mode=(
                VideoConcatMode.sequential
                if params.match_materials_to_script
                else params.video_concat_mode
            ),
            audio_duration=audio_duration * params.video_count,
            max_clip_duration=params.video_clip_duration,
            match_script_order=params.match_materials_to_script,
            quality_stats=quality_stats,
            shot_plan=shot_plan,
        )
        if not downloaded_videos:
            _mark_task_failed(
                task_id,
                "materials",
                f"failed to download video materials from {params.video_source}",
            )
            return None
        return downloaded_videos


def _enrich_clip_records_with_material_sources(task_id, clip_records):
    """Joins combine_videos()'s clip_records (final-timeline id/file/duration) against
    material_sources (search_term/provider/asset_id, keyed by downloaded-file basename — see
    material.py's _material_source_record) so the Edit feature's project.json clips carry enough
    provenance to show "doctor using tablet" in the picker UI, not just a bare filename. Best
    effort: a clip whose source can't be matched just keeps search_term=None rather than
    blocking project.json creation."""
    script_data = task_artifacts.read_script_data(task_id)
    material_sources = script_data.get("material_sources") or []
    by_basename = {
        os.path.basename(str(record.get("local_file") or "")): record
        for record in material_sources
        if isinstance(record, dict)
    }
    for clip in clip_records:
        source = by_basename.get(os.path.basename(str(clip.get("source_file_path") or "")))
        if source:
            clip["search_term"] = source.get("search_term")
            clip["provider"] = source.get("provider")
            clip["asset_id"] = source.get("asset_id")
            # Shot-plan provenance (video-quality roadmap Release 4, Phase 14) — only present
            # when the clip was picked via material._download_videos_by_shot_plan.
            clip["emotion"] = source.get("emotion")
            clip["visual_description"] = source.get("visual_description")
            clip["transition_hint"] = source.get("transition_hint")
            # Composite clip_score (roadmap Phase 15) — only present when the clip was picked
            # via the score-aware round-robin (match_materials_to_script or use_shot_plan).
            clip["clip_score"] = source.get("clip_score")
        else:
            clip.setdefault("search_term", None)
            clip.setdefault("provider", None)
            clip.setdefault("asset_id", None)
            clip.setdefault("emotion", None)
            clip.setdefault("visual_description", None)
            clip.setdefault("transition_hint", None)
            clip.setdefault("clip_score", None)
        # Internal-only field, not part of project.json's schema — drop it now that the join
        # that needed it is done.
        clip.pop("source_file_path", None)
    return clip_records


def _record_loomloom_run_reference(
    *, task_id: str, run_id: str, listing_version_id: str
) -> bool | None:
    """
    尽最大努力保存已创建的付费 LoomLoom Run，不让状态故障中断远端任务。

    返回 True 表示保存成功，False 表示任务记录已经不存在，None 表示状态后端
    在有限重试后仍不可用。调用方无论得到哪种结果都应继续轮询和下载，因为
    execute 已经产生外部付费副作用，停止本地流程只会让产物更难找回。
    """
    fields = {
        "loomloom_run_id": run_id,
        "loomloom_listing_version_id": listing_version_id,
    }
    for attempt in range(1, _LOOMLOOM_STATE_WRITE_ATTEMPTS + 1):
        try:
            updated = sm.state.patch_task(task_id, **fields)
        except Exception as exc:
            if attempt >= _LOOMLOOM_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    "failed to persist LoomLoom paid run after retries: "
                    f"task_id={task_id}, run_id={run_id}, attempts={attempt}, "
                    f"error={exc}"
                )
                return None
            logger.warning(
                "retry LoomLoom paid run state update: "
                f"task_id={task_id}, run_id={run_id}, attempt={attempt}, "
                f"error={exc}"
            )
            time.sleep(_LOOMLOOM_STATE_RETRY_DELAY_SECONDS)
            continue

        if updated is False:
            logger.warning(
                "could not persist LoomLoom paid run because task is missing: "
                f"task_id={task_id}, run_id={run_id}"
            )
        return updated

    return None


def _append_hospital_closing_clip(video_path: str, video_aspect: VideoAspect) -> None:
    """Appends the real Sahel main-entrance clip as a closing shot, in place, for any video
    that drew material from the Hospital Canva folder — canva.md/script.md: every
    medical-subject video should end on this shot. Video-only append (the closing clip gets
    a silent track so ffmpeg's concat filter has an audio stream to match) — narration has
    already finished by this point, so no voice-over is expected over it.

    Best-effort and non-fatal, same philosophy as _deliver_generated_video: this runs after
    the video has already been successfully generated, so a missing source file or an ffmpeg
    failure here must not surface as a task failure.
    """
    closing_clip_path = str(config.canva.get("closing_clip_path", "") or "").strip()
    if not closing_clip_path:
        return
    if not os.path.isfile(closing_clip_path):
        logger.warning(f"configured closing_clip_path does not exist: {closing_clip_path}")
        return

    ffmpeg_binary = utils.get_ffmpeg_binary()
    width, height = VideoAspect(video_aspect).to_resolution()
    task_dir = os.path.dirname(video_path)
    closing_segment_path = os.path.join(task_dir, "_closing_segment.mp4")
    appended_path = os.path.join(task_dir, "_with_closing.mp4")

    try:
        # Trim/scale/crop the entrance clip to match, with a silent track so the concat
        # filter below has an audio stream to line up against.
        subprocess.run(
            [
                ffmpeg_binary, "-y",
                "-i", closing_clip_path,
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                "-t", "5",
                "-vf", (
                    f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                    f"crop={width}:{height},fps=30,fade=t=in:st=0:d=0.3"
                ),
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest",
                closing_segment_path,
            ],
            capture_output=True, text=True, check=True, timeout=60,
        )
        subprocess.run(
            [
                ffmpeg_binary, "-y",
                "-i", video_path,
                "-i", closing_segment_path,
                "-filter_complex", "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[outv][outa]",
                "-map", "[outv]", "-map", "[outa]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                appended_path,
            ],
            capture_output=True, text=True, check=True, timeout=120,
        )
        shutil.move(appended_path, video_path)
        logger.info(f"appended Sahel entrance closing clip: {video_path}")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        detail = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        logger.warning(f"failed to append hospital closing clip: {detail}")
    finally:
        for temp_path in (closing_segment_path, appended_path):
            if os.path.exists(temp_path) and temp_path != video_path:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass


def _deliver_generated_video(video_path: str, dest_name: str) -> None:
    """Copies a finished video into storage/generated_videos/ and, if configured,
    sends it to Telegram. Best-effort and non-fatal on purpose: this runs after the
    video has already been successfully generated, so a copy/network failure here
    must not surface as a task failure — same philosophy as _initialize_edit_project."""
    try:
        dest_dir = utils.storage_dir("generated_videos", create=True)
        dest_path = path.join(dest_dir, dest_name)
        shutil.copy2(video_path, dest_path)
        logger.info(f"saved generated video: {dest_path}")
    except Exception as exc:
        logger.warning(f"could not save generated video to generated_videos/: {exc}")
        return

    try:
        telegram_bot.send_video(dest_path, caption=dest_name)
    except Exception as exc:
        logger.warning(f"telegram delivery raised unexpectedly: {exc}")


def generate_final_videos(
    task_id, params, downloaded_videos, audio_file, subtitle_path, audio_duration,
    quality_stats: dict | None = None,
):
    """`quality_stats` (optional out-param, same shape as material.download_videos's own) is
    filled in-place with the FIRST video's per-render signals (e.g. achieved_lufs) — the Edit
    feature only models one editable video per task (see _initialize_edit_project below), so the
    guided quality critic (roadmap Phase 16) only ever reviews that same first video."""
    final_video_paths = []
    combined_video_paths = []
    warnings = []
    video_music_provider = _VIDEO_MUSIC_PROVIDERS.get(params.bgm_type)
    video_music_requested = (
        video_music_provider is not None
        and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
    )
    # 多视频生成默认会打散素材以增加差异；但“按文案顺序匹配素材”追求的是
    # 时间线稳定性和可解释性，所以开启后所有输出都使用顺序拼接。
    if params.match_materials_to_script:
        video_concat_mode = VideoConcatMode.sequential
    elif params.video_count == 1:
        video_concat_mode = params.video_concat_mode
    else:
        video_concat_mode = VideoConcatMode.random
    video_transition_mode = params.video_transition_mode
    video_cartoon_style = params.video_cartoon_style

    _progress = 50
    for i in range(params.video_count):
        index = i + 1
        combined_video_path = path.join(
            utils.task_dir(task_id), f"combined-{index}.mp4"
        )
        logger.info(f"\n\n## combining video: {index} => {combined_video_path}")
        _, clip_records = video.combine_videos(
            combined_video_path=combined_video_path,
            video_paths=downloaded_videos,
            audio_file=audio_file,
            video_aspect=params.video_aspect,
            video_concat_mode=video_concat_mode,
            video_transition_mode=video_transition_mode,
            max_clip_duration=params.video_clip_duration,
            threads=params.n_threads,
            clip_speed=params.video_clip_speed,
            video_cartoon_style=video_cartoon_style,
            transition_duration=getattr(params, "transition_duration", None) or 0.35,
            motion_enabled=getattr(params, "video_motion_enabled", True),
            color_grade_enabled=getattr(params, "video_color_grade_enabled", True),
            quality_preset=getattr(params, "video_quality_preset", None) or "Balanced",
        )

        _progress += 50 / params.video_count / 2
        sm.state.update_task(task_id, progress=_progress)

        final_video_path = path.join(utils.task_dir(task_id), f"final-{index}.mp4")

        # 视频配乐模式先明确禁用默认 BGM 解析，避免旧任务残留的 bgm_file 被
        # 误用。只有音量大于 0 才生成代理并调用付费 API；0 音量统一跳过。
        bgm_file_override = "" if video_music_provider else None
        if video_music_requested:
            service = video_music_provider["service"]
            display_name = video_music_provider["display_name"]
            warning_code = video_music_provider["warning_code"]
            generated_bgm_path = path.join(
                utils.task_dir(task_id),
                (f"{params.bgm_type}-bgm-{index}{video_music_provider['suffix']}"),
            )
            try:
                service.generate_bgm(
                    video_path=combined_video_path,
                    output_path=generated_bgm_path,
                    video_duration=audio_duration,
                    prompt=_get_video_music_prompt(params),
                )
                bgm_file_override = generated_bgm_path
            except video_music_provider["error_type"] as exc:
                # 视频、旁白和字幕都已生成时，第三方配乐临时失败不应浪费整条
                # 任务。当前视频明确禁用 BGM，并把降级结果返回 WebUI 提醒用户。
                logger.warning(
                    f"{display_name} BGM generation failed: task_id={task_id}, "
                    f"video_index={index}, error={exc}"
                )
                bgm_file_override = ""
                warnings.append({"code": warning_code, "video_index": index})

        logger.info(f"\n\n## generating video: {index} => {final_video_path}")
        video_quality_stats: dict = {}
        bgm_mix_succeeded = video.generate_video(
            video_path=combined_video_path,
            audio_path=audio_file,
            subtitle_path=subtitle_path,
            output_file=final_video_path,
            params=params,
            bgm_file_override=bgm_file_override,
            quality_stats=video_quality_stats,
        )
        if index == 1 and quality_stats is not None:
            quality_stats.update(video_quality_stats)
        # Render Quality Report (roadmap Phase 10): informational only — surfaces a number the
        # mastering pass already computes rather than adding a new analysis engine. Only fires
        # when achieved loudness misses LOUDNORM_TARGET_I by enough to suggest the mastering
        # pass didn't land as intended (e.g. measurement failed and it fell back to single-pass
        # on unusual source audio), not on every normal, small margin of error.
        achieved_lufs = video_quality_stats.get("achieved_lufs")
        if achieved_lufs is not None and (
            abs(achieved_lufs - ffmpeg_filters.LOUDNORM_TARGET_I)
            > _LOUDNESS_OFF_TARGET_DELTA_LUFS
        ):
            warnings.append(
                {
                    "code": "loudness_off_target",
                    "video_index": index,
                    "achieved_lufs": round(achieved_lufs, 1),
                }
            )
        if "canva" in params.video_source:
            _append_hospital_closing_clip(final_video_path, params.video_aspect)
        if (
            video_music_provider is not None
            and bgm_file_override
            and not bgm_mix_succeeded
        ):
            # 第三方已成功返回并通过 FFmpeg 校验，但 MoviePy 最终混音仍可能
            # 因运行环境失败。视频服务会保留无 BGM 成片；API 生成失败时
            # override 为空，因此不会重复追加警告。
            warnings.append(
                {
                    "code": video_music_provider["warning_code"],
                    "video_index": index,
                }
            )

        _progress += 50 / params.video_count / 2
        sm.state.update_task(task_id, progress=_progress)

        final_video_paths.append(final_video_path)
        combined_video_paths.append(combined_video_path)
        _deliver_generated_video(final_video_path, f"{task_id}-{index}.mp4")

        if index == 1:
            # The Edit feature (ProjectManager) models one editable video per task. When
            # video_count > 1, only the first generated video gets a project.json — the
            # others are still produced normally, just without post-generation editing; a
            # multi-variant batch doesn't map cleanly onto a single edit timeline anyway.
            _initialize_edit_project(
                task_id, audio_file, audio_duration, subtitle_path,
                clip_records, final_video_path, combined_video_path,
            )

    return final_video_paths, combined_video_paths, warnings


def _initialize_edit_project(
    task_id, audio_file, audio_duration, subtitle_path, clip_records,
    final_video_path, combined_video_path,
):
    """Builds the Edit feature's initial project.json right after the first video finishes
    generating. Best-effort: the Edit feature is additive, so a failure here (disk full,
    permissions) must not fail video generation that has already succeeded — same
    non-fatal-diagnostic-data philosophy as _enrich_clip_records_with_material_sources."""
    try:
        task_dir = utils.task_dir(task_id)
        audio_dir_for_file = os.path.dirname(audio_file)
        candidate_original = os.path.join(audio_dir_for_file, "original.mp3")
        audio_original_path = (
            candidate_original if os.path.exists(candidate_original) else audio_file
        )
        enriched_clips = _enrich_clip_records_with_material_sources(task_id, clip_records)
        ProjectManager(task_id).initialize(
            audio_original=os.path.relpath(audio_original_path, task_dir),
            audio_working=os.path.relpath(audio_file, task_dir),
            audio_duration=audio_duration,
            subtitle_path=os.path.relpath(subtitle_path, task_dir) if subtitle_path else "",
            clips=enriched_clips,
            export_path=os.path.relpath(final_video_path, task_dir),
            combined_video=os.path.relpath(combined_video_path, task_dir),
        )
    except Exception as exc:
        logger.warning(f"failed to initialize edit project for task {task_id}: {exc}")


def _run_quality_critique(
    task_id: str,
    params,
    shot_plan: list[dict] | None,
    quality_stats: dict | None,
) -> dict | None:
    """Guided quality critic (video-quality roadmap Release 4, Phase 16) — opt-in and off by
    default. Reviews the first video's project.json (the same one _initialize_edit_project just
    wrote) and returns {"summary", "issues", "suggested_actions"} for the results page, or None
    when disabled, there's nothing to review, or anything fails. Best-effort: a render that has
    already succeeded must never be marked failed over this extra, optional review pass — same
    non-fatal-diagnostic-data philosophy as _enrich_clip_records_with_material_sources."""
    if not getattr(params, "enable_quality_critique", False):
        return None
    try:
        pm = ProjectManager(task_id)
        if not pm.exists():
            return None
        project = pm.load()
        clips = project.get("clips") or []
        if not clips:
            return None
        subtitle_path = pm.get_subtitle_path()
        cues = voice.read_subtitle_cues(subtitle_path) if subtitle_path else []

        critique = llm.generate_quality_critique(
            shot_plan=shot_plan,
            quality_stats=quality_stats,
            clips=clips,
            subtitle_cues=cues,
        )
        if not critique:
            return None
        # Suggested actions come from the LLM the same way interpret_edit_request's do — must be
        # validated against the actual project before ever being shown or applied, since a
        # hallucinated clip_id/cue_index would otherwise reach the WebUI's action-preview UI.
        critique["suggested_actions"] = llm.validate_edit_plan(
            clips, cues, critique.get("suggested_actions") or []
        )
        return critique
    except Exception as exc:
        logger.warning(f"quality critique failed, skipping: task_id={task_id}, error={exc}")
        return None


def _load_params_for_task(task_id: str) -> VideoParams | None:
    """Reconstructs VideoParams from script.json — the same round-trip webui/Main.py's
    "Regenerate Task" flow already uses (_load_task_restore_payload). Lets the Edit feature's
    regenerate_clip/regenerate_subtitle_line/reorder_clip work from just a task_id, without the
    original submission's params being passed back in."""
    script_data = task_artifacts.read_script_data(task_id)
    raw_params = script_data.get("params")
    if not isinstance(raw_params, dict):
        return None
    try:
        return VideoParams.model_validate(raw_params)
    except Exception as exc:
        logger.warning(f"failed to reconstruct params for task {task_id}: {exc}")
        return None


def regenerate_clip(task_id: str, clip_id: str, new_search_term: str) -> bool:
    """Replace-one-clip edit (post-generation Edit feature — see ProjectManager, the approved
    plan's Part 2§C). Downloads one replacement clip, forces it to the same duration as the slot
    it's replacing (keeps audio/subtitle sync automatic, no resync needed), recombines just the
    clip list via video.recombine_clips() (no TTS/search re-run for the rest of the video), and
    ONLY on render success commits the new project state — render first, mutate project.json
    second, the transactionality fix from the design review. Returns True on success; any
    failure marks the task failed and leaves project.json untouched.
    """
    pm = ProjectManager(task_id)
    if not pm.acquire_lock():
        _mark_task_failed(task_id, "edit", "another edit is already running for this task")
        return False

    try:
        video_subject = _existing_video_subject(task_id)
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=0)

        try:
            project = pm.load()
        except FileNotFoundError:
            _mark_task_failed(task_id, "edit", "no editable project for this task")
            return False

        clip = next((c for c in project.get("clips", []) if c.get("id") == clip_id), None)
        if clip is None:
            _mark_task_failed(task_id, "edit", f"clip not found: {clip_id}")
            return False

        params = _load_params_for_task(task_id)
        if params is None:
            _mark_task_failed(
                task_id, "edit", "could not reconstruct video parameters for this task"
            )
            return False

        target_duration = float(clip.get("duration") or 0)
        if target_duration <= 0:
            _mark_task_failed(task_id, "edit", f"clip has no usable duration: {clip_id}")
            return False

        task_dir = utils.task_dir(task_id)
        aspect = VideoAspect(params.video_aspect)
        video_width, video_height = aspect.to_resolution()
        cartoon_style_value = getattr(
            params.video_cartoon_style, "value", params.video_cartoon_style
        )

        fetched = material.fetch_single_replacement_clip(
            task_id=task_id,
            search_term=new_search_term,
            target_duration=target_duration,
            video_source=params.video_source or "pexels",
            video_aspect=aspect,
        )
        if fetched is None:
            _mark_task_failed(
                task_id, "edit", f"no replacement clip found for: {new_search_term!r}"
            )
            return False

        source_path = fetched["local_path"]
        try:
            probe_clip = video._open_video_clip_quietly(source_path)
            source_duration = probe_clip.duration
            video.close_clip(probe_clip)
        except Exception as exc:
            _mark_task_failed(task_id, "edit", f"failed to read replacement clip: {exc}")
            return False

        subclip_item = video.SubClippedVideoClip(
            file_path=source_path,
            start_time=0,
            end_time=min(target_duration, source_duration),
            source_file_path=source_path,
        )

        with tempfile.TemporaryDirectory(prefix="mpt-replace-clip-") as scratch_dir:
            temp_clip_path = os.path.join(scratch_dir, "replacement.mp4")
            prepared = video._prepare_clip_for_slot(
                subclip_item,
                video_width,
                video_height,
                1.0,  # replacement clips are not subject to the global clip-speed setting
                target_duration,
                temp_clip_path,
                cartoon_style=cartoon_style_value,
                motion_enabled=getattr(params, "video_motion_enabled", True),
                color_grade_enabled=getattr(params, "video_color_grade_enabled", True),
                quality_preset=getattr(params, "video_quality_preset", None) or "Balanced",
            )
            if prepared is None:
                _mark_task_failed(task_id, "edit", "failed to prepare replacement clip")
                return False

            clip_file_paths = [
                temp_clip_path if c["id"] == clip_id else os.path.join(task_dir, c["file"])
                for c in project["clips"]
            ]
            next_revision = project.get("project_revision", 0) + 1
            audio_file = os.path.join(task_dir, project["audio"]["working"])
            subtitle_path = (
                os.path.join(task_dir, project["subtitle"]) if project.get("subtitle") else ""
            )

            try:
                combined_path, export_path = video.recombine_clips(
                    clip_file_paths=clip_file_paths,
                    audio_file=audio_file,
                    subtitle_path=subtitle_path,
                    output_dir=task_dir,
                    params=params,
                    export_version=next_revision,
                    threads=params.n_threads or 2,
                )
            except Exception as exc:
                _mark_task_failed(task_id, "edit", f"failed to render replacement: {exc}")
                return False

            # Render succeeded — only now is it safe to move the replacement clip into its
            # durable home and commit the new project state.
            final_clip_path = os.path.join(task_dir, "clips", f"clip-{clip_id}.mp4")
            os.makedirs(os.path.dirname(final_clip_path), exist_ok=True)
            shutil.copy2(temp_clip_path, final_clip_path)

        source_record = fetched.get("source_record") or {}
        resolved_term = source_record.get("search_term") or new_search_term
        pm.update_clip(
            clip_id,
            file=os.path.relpath(final_clip_path, task_dir),
            search_term=resolved_term,
            provider=source_record.get("provider"),
            asset_id=source_record.get("asset_id"),
        )
        pm.commit_export(
            os.path.relpath(export_path, task_dir),
            "replace_clip",
            {
                "clip_id": clip_id,
                "from_term": clip.get("search_term"),
                "to_term": resolved_term,
            },
            combined_video=os.path.relpath(combined_path, task_dir),
        )

        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, videos=[export_path],
            video_subject=video_subject,
        )
        return True
    finally:
        pm.release_lock()


def regenerate_subtitle_line(task_id: str, cue_index: int, new_text: str) -> bool:
    """Subtitle text-fix edit (post-generation Edit feature, plan Part 2§D). Writes a NEW
    versioned subtitle file with one cue's text patched (voice.write_subtitle_cue_text — never
    mutates the shared subtitle.srt in place), then re-runs ONLY the mux+subtitle-burn step
    (video.generate_video) against the project's current combined video. Never touches footage,
    TTS, or ffmpeg-concat/search — the cheapest edit type. Same lock/render-before-commit
    discipline as regenerate_clip: the render must succeed on disk before project.json changes.
    """
    pm = ProjectManager(task_id)
    if not pm.acquire_lock():
        _mark_task_failed(task_id, "edit", "another edit is already running for this task")
        return False

    try:
        video_subject = _existing_video_subject(task_id)
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=0)

        try:
            project = pm.load()
        except FileNotFoundError:
            _mark_task_failed(task_id, "edit", "no editable project for this task")
            return False

        params = _load_params_for_task(task_id)
        if params is None:
            _mark_task_failed(
                task_id, "edit", "could not reconstruct video parameters for this task"
            )
            return False

        task_dir = utils.task_dir(task_id)
        subtitle_rel = project.get("subtitle")
        if not subtitle_rel:
            _mark_task_failed(task_id, "edit", "this task has no subtitle file")
            return False
        current_subtitle_path = os.path.join(task_dir, subtitle_rel)

        combined_path = pm.get_combined_video_path()
        if not combined_path or not os.path.exists(combined_path):
            _mark_task_failed(task_id, "edit", "no combined video available to re-render from")
            return False

        next_revision = project.get("project_revision", 0) + 1
        new_subtitle_path = os.path.join(task_dir, "exports", f"subtitle_v{next_revision}.srt")
        old_text = voice.write_subtitle_cue_text(
            current_subtitle_path, new_subtitle_path, cue_index, new_text
        )
        if old_text is None:
            _mark_task_failed(task_id, "edit", f"subtitle cue not found: {cue_index}")
            return False

        audio_file = os.path.join(task_dir, project["audio"]["working"])
        export_path = os.path.join(task_dir, "exports", f"final_v{next_revision}.mp4")
        os.makedirs(os.path.dirname(export_path), exist_ok=True)

        try:
            video.generate_video(
                video_path=combined_path,
                audio_path=audio_file,
                subtitle_path=new_subtitle_path,
                output_file=export_path,
                params=params,
            )
        except Exception as exc:
            _mark_task_failed(task_id, "edit", f"failed to render subtitle fix: {exc}")
            return False
        if not os.path.exists(export_path):
            _mark_task_failed(task_id, "edit", "subtitle re-render produced no output file")
            return False

        pm.commit_export(
            os.path.relpath(export_path, task_dir),
            "edit_subtitle",
            {"cue_index": cue_index, "from_text": old_text, "to_text": new_text},
            subtitle=os.path.relpath(new_subtitle_path, task_dir),
        )

        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, videos=[export_path],
            video_subject=video_subject,
        )
        return True
    finally:
        pm.release_lock()


def reorder_clip(task_id: str, clip_id: str, direction: str) -> bool:
    """Reorder edit (post-generation Edit feature, plan Part 2§F): swaps a clip with its
    immediate neighbor. Duration-preserving — no clip's own length changes, so audio/subtitle
    stay in sync automatically, same guarantee as regenerate_clip. Same lock/render-before-commit
    discipline as regenerate_clip/regenerate_subtitle_line: the swap is computed here only to
    build the render's clip list, and ProjectManager.reorder() (the actual swap+persist) is not
    called until that render has already succeeded on disk.

    UI-level caveat (not enforced here, surfaced by the caller): reordering keeps total duration
    exact, but a clip's footage was originally picked to match the narration playing at its
    ORIGINAL position — moving it can make the visual stop matching what's being said at that
    point in the audio. Content-relevance risk, not a sync bug.
    """
    if direction not in ("up", "down"):
        _mark_task_failed(task_id, "edit", f"invalid reorder direction: {direction}")
        return False

    pm = ProjectManager(task_id)
    if not pm.acquire_lock():
        _mark_task_failed(task_id, "edit", "another edit is already running for this task")
        return False

    try:
        video_subject = _existing_video_subject(task_id)
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=0)

        try:
            project = pm.load()
        except FileNotFoundError:
            _mark_task_failed(task_id, "edit", "no editable project for this task")
            return False

        clips = project.get("clips", [])
        index = next((i for i, c in enumerate(clips) if c.get("id") == clip_id), None)
        if index is None:
            _mark_task_failed(task_id, "edit", f"clip not found: {clip_id}")
            return False
        swap_with = index - 1 if direction == "up" else index + 1
        if swap_with < 0 or swap_with >= len(clips):
            _mark_task_failed(
                task_id, "edit", "cannot move clip past the start/end of the timeline"
            )
            return False

        params = _load_params_for_task(task_id)
        if params is None:
            _mark_task_failed(
                task_id, "edit", "could not reconstruct video parameters for this task"
            )
            return False

        # Proposed new order, built purely to render the candidate output — not persisted yet.
        # pm.reorder() below (after the render succeeds) performs and saves this same swap.
        reordered_clips = list(clips)
        reordered_clips[index], reordered_clips[swap_with] = (
            reordered_clips[swap_with],
            reordered_clips[index],
        )

        task_dir = utils.task_dir(task_id)
        clip_file_paths = [os.path.join(task_dir, c["file"]) for c in reordered_clips]
        audio_file = os.path.join(task_dir, project["audio"]["working"])
        subtitle_path = (
            os.path.join(task_dir, project["subtitle"]) if project.get("subtitle") else ""
        )
        next_revision = project.get("project_revision", 0) + 1

        try:
            combined_path, export_path = video.recombine_clips(
                clip_file_paths=clip_file_paths,
                audio_file=audio_file,
                subtitle_path=subtitle_path,
                output_dir=task_dir,
                params=params,
                export_version=next_revision,
                threads=params.n_threads or 2,
            )
        except Exception as exc:
            _mark_task_failed(task_id, "edit", f"failed to render reordered video: {exc}")
            return False

        # Render succeeded — only now perform and persist the actual swap.
        moved_clip = clips[index]
        pm.reorder(clip_id, direction)
        pm.commit_export(
            os.path.relpath(export_path, task_dir),
            "reorder_clip",
            {
                "clip_id": clip_id,
                "direction": direction,
                "search_term": moved_clip.get("search_term"),
            },
            combined_video=os.path.relpath(combined_path, task_dir),
        )

        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, videos=[export_path],
            video_subject=video_subject,
        )
        return True
    finally:
        pm.release_lock()


def undo_last_edit(task_id: str) -> bool:
    """Undo the most recent edit (post-generation Edit feature, plan Part 2§G). Every edit's
    commit_export() already wrote a full-state snapshot of the revision it replaced (see
    ProjectManager._write_revision_snapshot), and never overwrites a prior export file — so undo
    is a pure restore of that snapshot, no re-render needed: the matching export already exists
    on disk. Same lock discipline as the other edit entry points, though the restore itself is
    effectively instant.
    """
    pm = ProjectManager(task_id)
    if not pm.acquire_lock():
        _mark_task_failed(task_id, "edit", "another edit is already running for this task")
        return False

    try:
        video_subject = _existing_video_subject(task_id)
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=0)

        try:
            project = pm.undo_last_edit()
        except FileNotFoundError:
            _mark_task_failed(task_id, "edit", "no editable project for this task")
            return False
        except ValueError as exc:
            _mark_task_failed(task_id, "edit", str(exc))
            return False

        task_dir = utils.task_dir(task_id)
        exports = project.get("exports", [])
        if not exports:
            _mark_task_failed(task_id, "edit", "restored revision has no export to show")
            return False
        latest_export = os.path.join(task_dir, exports[-1])
        if not os.path.exists(latest_export):
            _mark_task_failed(
                task_id, "edit", f"restored export is missing on disk: {latest_export}"
            )
            return False

        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, videos=[latest_export],
            video_subject=video_subject,
        )
        return True
    finally:
        pm.release_lock()


def restore_to_revision(task_id: str, revision: int) -> bool:
    """Jump to an arbitrary past revision (post-generation Edit feature, plan Part 2§G/§H — the
    WebUI history panel's per-entry "Restore" button, as opposed to undo_last_edit's "step back
    one" shortcut). Same instant-restore mechanism as undo_last_edit: every past revision's full
    state was already snapshotted by a prior commit_export(), so this is just ProjectManager
    swapping project.json to that snapshot — no re-render.
    """
    pm = ProjectManager(task_id)
    if not pm.acquire_lock():
        _mark_task_failed(task_id, "edit", "another edit is already running for this task")
        return False

    try:
        video_subject = _existing_video_subject(task_id)
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=0)

        try:
            project = pm.restore_revision(revision)
        except FileNotFoundError as exc:
            _mark_task_failed(task_id, "edit", str(exc))
            return False

        task_dir = utils.task_dir(task_id)
        exports = project.get("exports", [])
        if not exports:
            _mark_task_failed(task_id, "edit", "restored revision has no export to show")
            return False
        latest_export = os.path.join(task_dir, exports[-1])
        if not os.path.exists(latest_export):
            _mark_task_failed(
                task_id, "edit", f"restored export is missing on disk: {latest_export}"
            )
            return False

        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, videos=[latest_export],
            video_subject=video_subject,
        )
        return True
    finally:
        pm.release_lock()


def apply_edit_plan(task_id: str, actions: list[dict]) -> bool:
    """Executes a validated multi-action edit plan (post-generation Edit feature, plan Part
    2§E — the free-text/LLM path) as ONE atomic commit: every replace_clip and edit_subtitle
    action in the plan is applied together in a single recombine_clips() render and a single
    commit_export(), so a batch produced from one free-text prompt ("replace every beach clip
    and fix the typo in clip 3") undoes as one step, not N. Callers MUST pass the output of
    llm.interpret_edit_request() already filtered through llm.validate_edit_plan() — this
    function trusts clip_id/cue_index values are valid and does not re-validate against the
    project (any action referencing an unknown clip_id/cue_index is silently dropped, same
    fail-safe posture as validate_edit_plan, not re-raised as an error).

    Same render-before-commit discipline as the single-action edit functions: nothing is written
    to project.json until the render has already succeeded on disk.
    """
    pm = ProjectManager(task_id)
    if not pm.acquire_lock():
        _mark_task_failed(task_id, "edit", "another edit is already running for this task")
        return False

    try:
        video_subject = _existing_video_subject(task_id)
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=0)

        try:
            project = pm.load()
        except FileNotFoundError:
            _mark_task_failed(task_id, "edit", "no editable project for this task")
            return False

        params = _load_params_for_task(task_id)
        if params is None:
            _mark_task_failed(
                task_id, "edit", "could not reconstruct video parameters for this task"
            )
            return False

        task_dir = utils.task_dir(task_id)
        clips = project.get("clips", [])
        clip_by_id = {c["id"]: c for c in clips}
        current_subtitle_rel = project.get("subtitle")
        current_subtitle_path = (
            os.path.join(task_dir, current_subtitle_rel) if current_subtitle_rel else ""
        )
        cue_count = (
            len(voice.read_subtitle_cues(current_subtitle_path)) if current_subtitle_path else 0
        )

        # Actions are supposed to already be validate_edit_plan()'s output (see docstring), but
        # this defensively drops any stray out-of-range reference the same way clip_id is
        # filtered below, rather than failing the WHOLE batch (including otherwise-valid clip
        # replacements) over one bad subtitle reference. Last action wins if the plan somehow
        # contains duplicate targets for the same clip_id/cue_index — plain dict overwrite via
        # insertion order.
        replace_actions: dict[str, str] = {}
        subtitle_edits: dict[int, str] = {}
        for action in actions:
            if action.get("action") == "replace_clip" and action.get("clip_id") in clip_by_id:
                replace_actions[action["clip_id"]] = action.get("new_search_term")
            elif action.get("action") == "edit_subtitle" and isinstance(
                action.get("cue_index"), int
            ) and 0 <= action["cue_index"] < cue_count:
                subtitle_edits[action["cue_index"]] = action.get("new_text")

        if not replace_actions and not subtitle_edits:
            _mark_task_failed(task_id, "edit", "edit plan contained no actionable changes")
            return False

        aspect = VideoAspect(params.video_aspect)
        video_width, video_height = aspect.to_resolution()
        cartoon_style_value = getattr(
            params.video_cartoon_style, "value", params.video_cartoon_style
        )

        with tempfile.TemporaryDirectory(prefix="mpt-batch-edit-") as scratch_dir:
            prepared_clips: dict[str, tuple[str, dict]] = {}
            for clip_id, new_search_term in replace_actions.items():
                clip = clip_by_id[clip_id]
                target_duration = float(clip.get("duration") or 0)
                if target_duration <= 0:
                    _mark_task_failed(task_id, "edit", f"clip has no usable duration: {clip_id}")
                    return False

                fetched = material.fetch_single_replacement_clip(
                    task_id=task_id,
                    search_term=new_search_term,
                    target_duration=target_duration,
                    video_source=params.video_source or "pexels",
                    video_aspect=aspect,
                )
                if fetched is None:
                    _mark_task_failed(
                        task_id, "edit", f"no replacement clip found for: {new_search_term!r}"
                    )
                    return False

                source_path = fetched["local_path"]
                try:
                    probe_clip = video._open_video_clip_quietly(source_path)
                    source_duration = probe_clip.duration
                    video.close_clip(probe_clip)
                except Exception as exc:
                    _mark_task_failed(task_id, "edit", f"failed to read replacement clip: {exc}")
                    return False

                subclip_item = video.SubClippedVideoClip(
                    file_path=source_path,
                    start_time=0,
                    end_time=min(target_duration, source_duration),
                    source_file_path=source_path,
                )
                temp_clip_path = os.path.join(scratch_dir, f"replacement-{clip_id}.mp4")
                prepared = video._prepare_clip_for_slot(
                    subclip_item,
                    video_width,
                    video_height,
                    1.0,  # replacement clips are not subject to the global clip-speed setting
                    target_duration,
                    temp_clip_path,
                    cartoon_style=cartoon_style_value,
                    motion_enabled=getattr(params, "video_motion_enabled", True),
                    color_grade_enabled=getattr(params, "video_color_grade_enabled", True),
                    quality_preset=getattr(params, "video_quality_preset", None) or "Balanced",
                )
                if prepared is None:
                    _mark_task_failed(
                        task_id, "edit", f"failed to prepare replacement clip: {clip_id}"
                    )
                    return False
                prepared_clips[clip_id] = (temp_clip_path, fetched.get("source_record") or {})

            clip_file_paths = [
                prepared_clips[c["id"]][0] if c["id"] in prepared_clips
                else os.path.join(task_dir, c["file"])
                for c in clips
            ]

            next_revision = project.get("project_revision", 0) + 1
            audio_file = os.path.join(task_dir, project["audio"]["working"])
            render_subtitle_path = current_subtitle_path
            old_subtitle_texts: dict[int, str] = {}

            if subtitle_edits:
                render_subtitle_path = os.path.join(
                    task_dir, "exports", f"subtitle_v{next_revision}.srt"
                )
                old_subtitle_texts = voice.write_subtitle_cue_texts(
                    current_subtitle_path, render_subtitle_path, subtitle_edits
                )
                if old_subtitle_texts is None:
                    # subtitle_edits was already filtered against cue_count above, so this
                    # should be unreachable outside a concurrent modification — kept as a
                    # non-destructive safety net rather than trusting that can never happen.
                    _mark_task_failed(
                        task_id, "edit", "one or more subtitle cue indices were out of range"
                    )
                    return False

            try:
                combined_path, export_path = video.recombine_clips(
                    clip_file_paths=clip_file_paths,
                    audio_file=audio_file,
                    subtitle_path=render_subtitle_path,
                    output_dir=task_dir,
                    params=params,
                    export_version=next_revision,
                    threads=params.n_threads or 2,
                )
            except Exception as exc:
                _mark_task_failed(task_id, "edit", f"failed to render batch edit: {exc}")
                return False

            # Render succeeded — only now move replacement clips into their durable homes and
            # commit the new project state.
            replaced_summary = []
            for clip_id, (temp_clip_path, source_record) in prepared_clips.items():
                final_clip_path = os.path.join(task_dir, "clips", f"clip-{clip_id}.mp4")
                os.makedirs(os.path.dirname(final_clip_path), exist_ok=True)
                shutil.copy2(temp_clip_path, final_clip_path)
                resolved_term = source_record.get("search_term") or replace_actions[clip_id]
                pm.update_clip(
                    clip_id,
                    file=os.path.relpath(final_clip_path, task_dir),
                    search_term=resolved_term,
                    provider=source_record.get("provider"),
                    asset_id=source_record.get("asset_id"),
                )
                replaced_summary.append({
                    "clip_id": clip_id,
                    "from_term": clip_by_id[clip_id].get("search_term"),
                    "to_term": resolved_term,
                })

        subtitle_summary = [
            {"cue_index": cue_index, "from_text": old_text, "to_text": subtitle_edits[cue_index]}
            for cue_index, old_text in old_subtitle_texts.items()
        ]
        pm.commit_export(
            os.path.relpath(export_path, task_dir),
            "batch_edit",
            {"replaced_clips": replaced_summary, "edited_subtitles": subtitle_summary},
            combined_video=os.path.relpath(combined_path, task_dir),
            subtitle=(
                os.path.relpath(render_subtitle_path, task_dir) if subtitle_edits else None
            ),
        )

        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, videos=[export_path],
            video_subject=video_subject,
        )
        return True
    finally:
        pm.release_lock()


def _patch_cross_post_state(task_id: str, **kwargs) -> bool | None:
    """安全更新发布字段；短暂状态后端故障时有限重试。"""
    for attempt in range(1, _CROSS_POST_STATE_WRITE_ATTEMPTS + 1):
        try:
            return sm.state.patch_task(task_id, **kwargs)
        except Exception as exc:
            # Redis 短暂断连不应让任务永久停留在 pending/processing。发布状态
            # 写入频率很低，这里使用固定次数和短等待即可覆盖瞬时故障，同时
            # 避免后台线程无限阻塞。最后一次失败保留完整堆栈便于定位。
            if attempt >= _CROSS_POST_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    f"failed to update cross-post state after retries, "
                    f"task_id: {task_id}, fields: {', '.join(kwargs)}, "
                    f"attempts: {attempt}, error: {exc}"
                )
                return None

            logger.warning(
                f"retry cross-post state update, task_id: {task_id}, "
                f"fields: {', '.join(kwargs)}, attempt: {attempt}, error: {exc}"
            )
            time.sleep(_CROSS_POST_STATE_RETRY_DELAY_SECONDS)

    return None


def _record_cross_post_failure(
    task_id: str,
    error: Exception,
    results: list[dict] | None = None,
) -> None:
    """尽最大努力保存发布失败；状态后端不可用时由日志保留诊断信息。"""
    updated = _patch_cross_post_state(
        task_id,
        cross_post_state=const.CROSS_POST_STATE_FAILED,
        cross_post_results=results or None,
        cross_post_error=str(error),
        cross_post_owner=None,
    )
    if updated is False:
        logger.warning(f"discard cross-post failure for missing task: {task_id}")


def _ensure_cross_post_terminal_state(task_id: str) -> None:
    """Future 结束后把仍处于活动态的任务收敛为失败。"""
    try:
        task = sm.state.get_task(task_id)
    except Exception as exc:
        # 此处已经是 Future 的最终回调，没有后续同步调用方可以处理异常。
        # 状态后端恢复后，下一次进程启动仍会通过恢复逻辑处理遗留状态。
        logger.exception(
            f"failed to verify final cross-post state, task_id: {task_id}, error: {exc}"
        )
        return

    if not task or task.get("cross_post_state") not in _ACTIVE_CROSS_POST_STATES:
        return

    logger.warning(
        f"cross-post worker ended without terminal state, task_id: {task_id}, "
        f"state: {task.get('cross_post_state')}"
    )
    _record_cross_post_failure(
        task_id,
        RuntimeError("cross-post worker ended without persisting a terminal state"),
        task.get("cross_post_results"),
    )


def recover_interrupted_cross_posts(page_size: int = 100) -> int | None:
    """
    将进程重启后无法恢复的发布任务标记为失败。

    跨平台发布使用当前进程内的线程池，不是持久化任务队列。进程启动时，
    Redis 中残留的 pending/processing 不会自动继续执行；如果继续把它们视为
    运行中，用户将永久无法删除任务。这里分页扫描状态，只处理当前进程没有
    对应 Future 的活动记录，并保留已经生成的视频结果。
    """
    recovered = 0
    page = 1

    while True:
        try:
            tasks, total = sm.state.get_all_tasks(page, page_size)
        except Exception as exc:
            logger.exception(f"failed to recover interrupted cross-post tasks: {exc}")
            return None

        for task in tasks:
            task_id = str(task.get("task_id") or "")
            if (
                not task_id
                or task.get("cross_post_state") not in _ACTIVE_CROSS_POST_STATES
                or _is_cross_post_active_in_process(task_id)
                or _is_cross_post_owner_alive(task.get("cross_post_owner"))
            ):
                continue

            updated = _patch_cross_post_state(
                task_id,
                cross_post_state=const.CROSS_POST_STATE_FAILED,
                cross_post_error=_INTERRUPTED_CROSS_POST_ERROR,
                cross_post_owner=None,
            )
            if updated is True:
                recovered += 1

        if page * page_size >= total or not tasks:
            break
        page += 1

    if recovered:
        logger.warning(f"recovered interrupted cross-post tasks: {recovered}")
    return recovered


def _run_cross_post(
    task_id: str,
    video_paths: tuple[str, ...],
    video_subject: str,
    video_script: str,
    video_language: str,
    platforms: tuple[str, ...],
    youtube_privacy_status: str,
) -> None:
    """后台执行跨平台发布，并只补充发布相关的任务字段。"""
    results = []
    try:
        state_updated = _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_PROCESSING,
            cross_post_error=None,
            cross_post_owner=_cross_post_process_owner,
        )
        if state_updated is not True:
            # False 表示任务已删除，None 表示状态后端暂时不可用。两种情况都
            # 不应继续调用第三方接口，否则用户无法查询或控制这次发布。
            if state_updated is False:
                logger.warning(f"skip cross-post for missing task: {task_id}")
            else:
                _record_cross_post_failure(
                    task_id,
                    RuntimeError("failed to persist cross-post processing state"),
                )
            return

        logger.info(
            f"cross-post started, task_id: {task_id}, platforms: {', '.join(platforms)}"
        )
        youtube_extra = None
        post_title = video_subject or "Check out this video! #shorts #viral"
        if platforms:
            has_youtube = any(platform.startswith("youtube") for platform in platforms)
            social_platform = "youtube_shorts"
            if not has_youtube:
                first = (platforms[0] or "").strip().lower()
                # llm.py resolves unknown ids to its default platform.
                social_platform = _CROSS_POST_SOCIAL_PLATFORMS.get(first, first)
            metadata = llm.generate_social_metadata(
                video_subject=video_subject,
                video_script=video_script,
                language=video_language or "",
                platform=social_platform,
            )
            if has_youtube:
                youtube_extra = {
                    "youtube_title": metadata.get("title", video_subject),
                    "youtube_description": metadata.get("caption", ""),
                    "tags": metadata.get("hashtags", []),
                    "privacyStatus": youtube_privacy_status,
                    "containsSyntheticMedia": True,
                }
            post_title = (
                metadata.get("caption")
                or metadata.get("title")
                or video_subject
                or "Check out this video! #shorts #viral"
            )

        for video_path in video_paths:
            result = upload_post.cross_post_video(
                video_path=video_path,
                title=post_title,
                platforms=list(platforms),
                youtube_extra=youtube_extra,
            )
            if not isinstance(result, dict):
                result = {
                    "success": False,
                    "error": "Upload-Post returned an invalid response",
                }
            results.append(result)

        failures = [result for result in results if not result.get("success")]
        if failures:
            error_messages = [
                str(
                    result.get("error")
                    or result.get("message")
                    or "unknown upload error"
                )
                for result in failures
            ]
            cross_post_state = const.CROSS_POST_STATE_FAILED
            cross_post_error = "; ".join(error_messages)
            logger.warning(
                f"cross-post completed with failures, task_id: {task_id}, "
                f"failed: {len(failures)}, total: {len(results)}"
            )
        else:
            cross_post_state = const.CROSS_POST_STATE_COMPLETE
            cross_post_error = None
            logger.success(
                f"cross-post completed, task_id: {task_id}, videos: {len(results)}"
            )

        state_updated = _patch_cross_post_state(
            task_id,
            cross_post_state=cross_post_state,
            cross_post_results=results,
            cross_post_error=cross_post_error,
            cross_post_owner=None,
        )
        if state_updated is False:
            logger.warning(f"discard cross-post result for missing task: {task_id}")
        elif state_updated is None:
            # 上传已经结束但结果没有持久化时，不能继续保留 processing。
            # 失败状态写入会再次经过有限重试，至少让调用方得到明确终态。
            _record_cross_post_failure(
                task_id,
                RuntimeError("failed to persist final cross-post result"),
                results,
            )
    except Exception as exc:
        # 发布失败只影响发布状态，不能反向覆盖已经完成的视频任务。
        # 异常原文写入任务状态，API 调用方无需访问服务端日志也能定位问题。
        logger.exception(f"cross-post failed, task_id: {task_id}, error: {exc}")
        _record_cross_post_failure(task_id, exc, results)


def _run_cross_post_with_slot(*args) -> None:
    """执行发布任务，并确保成功、失败或异常时都会归还队列容量。"""
    try:
        _run_cross_post(*args)
    except Exception as exc:
        # _run_cross_post 已处理预期异常；这里是最后一道保护，避免未来新增
        # 逻辑抛出的异常只保存在无人读取的 Future 中。
        task_id = str(args[0]) if args else "unknown"
        logger.exception(f"cross-post worker crashed, task_id: {task_id}, error: {exc}")
        if args:
            _record_cross_post_failure(task_id, exc)
    finally:
        _cross_post_slots.release()


def _finalize_cross_post_future(task_id: str, future: Future) -> None:
    """清理 Future 注册，并确保取消、异常和状态写入失败都能收敛。"""
    _unregister_cross_post_future(task_id, future)

    try:
        error = future.exception()
    except CancelledError:
        logger.warning(f"cross-post future was cancelled, task_id: {task_id}")
        # Future 在开始执行前被取消时，worker 的 finally 不会运行，因此需要
        # 在回调中归还队列容量，并把持久化状态改为失败。
        _cross_post_slots.release()
        _record_cross_post_failure(
            task_id,
            RuntimeError("cross-post job was cancelled before execution"),
        )
        return
    except Exception as exc:
        logger.exception(
            f"failed to inspect cross-post future, task_id: {task_id}, error: {exc}"
        )
        _ensure_cross_post_terminal_state(task_id)
        return

    if error is not None:
        logger.error(
            f"cross-post future failed, task_id: {task_id}, "
            f"error: {type(error).__name__}: {error}"
        )

    _ensure_cross_post_terminal_state(task_id)


def _schedule_cross_post(
    task_id: str,
    video_paths: list[str],
    params: VideoParams,
    video_script: str,
    platforms: list[str],
    youtube_privacy_status: str,
) -> str | None:
    """提交后台发布任务；成功返回 None，调度失败返回可查询的错误原因。"""
    if not _cross_post_slots.acquire(blocking=False):
        error = "cross-post queue is full; publishing was skipped"
        logger.warning(
            f"skip cross-post because queue is full, task_id: {task_id}, "
            f"capacity: {_cross_post_max_pending_tasks}"
        )
        _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_FAILED,
            cross_post_error=error,
            cross_post_owner=None,
        )
        return error

    try:
        future = _cross_post_executor.submit(
            _run_cross_post_with_slot,
            task_id,
            tuple(video_paths),
            params.video_subject or "",
            video_script,
            params.video_language or "",
            tuple(platforms),
            youtube_privacy_status,
        )
        _register_cross_post_future(task_id, future)
        future.add_done_callback(partial(_finalize_cross_post_future, task_id))
    except RuntimeError as exc:
        _unregister_cross_post_future(task_id)
        _cross_post_slots.release()
        logger.exception(
            f"failed to schedule cross-post, task_id: {task_id}, error: {exc}"
        )
        _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_FAILED,
            cross_post_error=f"failed to schedule cross-post: {exc}",
            cross_post_owner=None,
        )
        return f"failed to schedule cross-post: {exc}"

    return None


def _run_pipeline(
    task_id,
    params: VideoParams,
    stop_at: str = "video",
    voice_preview: dict | None = None,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    allow_server_file_input: bool = False,
):
    logger.info(f"start task: {task_id}, stop_at: {stop_at}")
    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=5)

    # 只有完整成片流程需要视频配乐供应商。尽早阻止缺少 Key 的完整任务，避免
    # 先消耗 LLM、TTS 和素材服务额度；中间产物接口仍可独立使用。
    video_music_provider = _VIDEO_MUSIC_PROVIDERS.get(params.bgm_type)
    video_music_enabled = (
        stop_at == "video"
        and video_music_provider is not None
        and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
    )
    if video_music_enabled:
        service = video_music_provider["service"]
        display_name = video_music_provider["display_name"]
        if not service.is_enabled():
            return _mark_task_failed(
                task_id,
                "preflight",
                f"{display_name} background music requires an API key",
            )

        # WebUI 会限制输入长度，但 API、CLI 和历史任务可以绕过前端控件。
        # 在生成脚本、配音和素材之前按供应商上限再次校验，避免完整视频合成后
        # 才由第三方请求拒绝。服务层仍保留同一校验，作为直接调用时的最后防线。
        music_prompt = _get_video_music_prompt(params)
        max_prompt_length = int(getattr(service, "MAX_PROMPT_LENGTH", 0) or 0)
        if max_prompt_length and len(music_prompt) > max_prompt_length:
            return _mark_task_failed(
                task_id,
                "preflight",
                (f"{display_name} music prompt exceeds {max_prompt_length} characters"),
            )

        # 供应商可以选择提供不计费的账号前置检查。检查函数只应抛出确定性
        # 错误；网络波动或权限范围无法确认时由服务层记录警告并继续实际生成。
        validate_access = getattr(service, "validate_generation_access", None)
        if callable(validate_access):
            try:
                validate_access()
            except video_music_provider["error_type"] as exc:
                return _mark_task_failed(task_id, "preflight", str(exc))

    # 只有 script/terms 中间产物不需要 FFmpeg（它们不生成音频或视频）。API、
    # CLI 和 WebUI 都通过这个共享入口执行任务，因此在此统一探测，而不是
    # 分别在各个入口重复检查，能保证三条路径的行为一致。放在配乐 Key 校验
    # 之后，是为了不改变那些校验原有的"最先失败"顺序和错误信息。
    if stop_at not in ("script", "terms") and not utils.check_ffmpeg_ready():
        return _mark_task_failed(
            task_id,
            "preflight",
            "ffmpeg is not available; install ffmpeg or set app.ffmpeg_path "
            "in config.toml to a working ffmpeg executable",
        )

    # 1. Generate script
    video_script = generate_script(task_id, params)
    if not video_script or "Error: " in video_script:
        error = (
            video_script.removeprefix("Error: ").strip()
            if isinstance(video_script, str) and "Error: " in video_script
            else "failed to generate video script"
        )
        return _mark_task_failed(task_id, "script", error)

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=10)

    if stop_at == "script":
        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, script=video_script
        )
        return {"script": video_script}

    # 2. Generate terms
    video_terms = ""
    shot_plan: list[dict] = []
    if params.video_source != "local":
        video_terms = generate_terms(task_id, params, video_script)
        if not video_terms:
            return _mark_task_failed(
                task_id,
                "terms",
                "failed to generate video search terms",
            )
        shot_plan = generate_shot_plan(task_id, params, video_script)

    save_script_data(task_id, video_script, video_terms, params)

    if stop_at == "terms":
        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, terms=video_terms
        )
        return {"script": video_script, "terms": video_terms}

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=20)

    # 3. Generate audio
    audio_file, audio_duration, sub_maker = generate_audio(
        task_id,
        params,
        video_script,
        voice_preview=voice_preview,
        allow_server_file_input=allow_server_file_input,
    )
    if not audio_file:
        return _mark_task_failed(
            task_id,
            "audio",
            "failed to prepare narration audio",
        )

    # params.target_video_length is the prime controller of total video length (see schema.py) —
    # applied here, right after audio exists and before anything downstream consumes its
    # duration, so search/assembly/mux never even see the uncapped length.
    audio_file, audio_duration, length_capped = _apply_video_length_cap(
        task_id, audio_file, audio_duration, params
    )

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=30)

    if stop_at == "audio":
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            audio_file=audio_file,
        )
        return {"audio_file": audio_file, "audio_duration": audio_duration}

    # 4. Generate subtitle
    subtitle_path = generate_subtitle(
        task_id, params, video_script, sub_maker, audio_file
    )
    if length_capped:
        # The edge-tts subtitle provider builds cues from sub_maker's full, untrimmed
        # word-boundary timing regardless of which audio file path was passed in, so it still
        # needs this explicit trim; the whisper provider (which re-transcribes audio_file
        # directly) already produced a correctly-short file, and trimming is a safe no-op there.
        voice.trim_subtitle_file(subtitle_path, params.target_video_length)

    if stop_at == "subtitle":
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            subtitle_path=subtitle_path,
        )
        return {"subtitle_path": subtitle_path}

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=40)

    # 5. Get video materials
    material_quality_stats: dict = {}
    downloaded_videos = get_video_materials(
        task_id,
        params,
        video_terms,
        audio_duration,
        loomloom_video_request=loomloom_video_request,
        quality_stats=material_quality_stats,
        shot_plan=shot_plan,
    )
    if not downloaded_videos:
        return _mark_task_failed(
            task_id,
            "materials",
            "failed to prepare video materials",
        )

    if stop_at == "materials":
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            materials=downloaded_videos,
        )
        return {"materials": downloaded_videos}

    if stop_at == "preview":
        # Quick preview render (roadmap Phase 12): a short slice of the real material through
        # the same combine_videos/generate_video pipeline as the full render, so the user can
        # sanity-check transitions/grading/audio before committing to a full, potentially much
        # longer render on this CPU-only machine. Reuses the script/terms/audio/materials
        # already produced above rather than a separate mini-pipeline.
        preview_path = video.generate_preview_video(
            video_paths=downloaded_videos,
            audio_file=audio_file,
            output_dir=utils.task_dir(task_id),
            params=params,
        )
        if not preview_path:
            return _mark_task_failed(
                task_id,
                "preview",
                "failed to generate preview video",
            )
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            preview=preview_path,
        )
        return {"preview": preview_path}

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=50)

    # 仅完整视频生成流程才需要处理视频拼接模式；
    # 这样可以避免 /subtitle 和 /audio 这类请求访问不存在的字段。
    if type(params.video_concat_mode) is str:
        params.video_concat_mode = VideoConcatMode(params.video_concat_mode)

    # 6. Generate final videos
    video_quality_stats: dict = {}
    final_video_paths, combined_video_paths, generation_warnings = (
        generate_final_videos(
            task_id,
            params,
            downloaded_videos,
            audio_file,
            subtitle_path,
            audio_duration,
            quality_stats=video_quality_stats,
        )
    )

    if not final_video_paths:
        return _mark_task_failed(
            task_id,
            "video",
            "failed to generate final video",
        )

    # Render Quality Report (roadmap Phase 10): material fetching is shared across every video
    # in this task (see get_video_materials/generate_final_videos above), so this is a task-level
    # signal rather than one per video_index. Only fires above the threshold — a couple of
    # filtered duplicates is normal and not worth a warning; several suggests this subject's
    # search results genuinely lacked variety.
    duplicates_filtered = material_quality_stats.get("duplicates_filtered", 0)
    if duplicates_filtered >= _HIGH_DUPLICATE_RATE_THRESHOLD:
        generation_warnings = [
            *generation_warnings,
            {"code": "high_duplicate_rate", "count": duplicates_filtered},
        ]

    logger.success(
        f"task {task_id} finished, generated {len(final_video_paths)} videos."
    )

    # Guided quality critic (roadmap Phase 16): opt-in, off by default. Reviews the shot plan +
    # this render's own quality signals (Phase 10's material-level duplicates_filtered merged
    # with this video's achieved_lufs) against the first video's just-written project.json.
    combined_quality_stats = {**material_quality_stats, **video_quality_stats}
    quality_critique = _run_quality_critique(
        task_id, params, shot_plan, combined_quality_stats
    )

    # 7. 先完成视频生成任务，再按需提交跨平台发布。第三方上传可能耗时
    # 数分钟，不应阻塞视频结果返回，也不能反向影响已经生成的成片。
    cross_post_enabled = (
        upload_post.upload_post_service.is_configured()
        and upload_post.upload_post_service.auto_upload
    )
    platforms = (
        list(upload_post.upload_post_service.platforms) if cross_post_enabled else []
    )
    should_cross_post = cross_post_enabled and bool(platforms)
    if cross_post_enabled and not platforms:
        logger.warning(
            f"skip cross-post because no platforms are configured, task_id: {task_id}"
        )
    cross_post_state = const.CROSS_POST_STATE_PENDING if should_cross_post else None

    kwargs = {
        "videos": final_video_paths,
        "combined_videos": combined_video_paths,
        "script": video_script,
        "terms": video_terms,
        "audio_file": audio_file,
        "audio_duration": audio_duration,
        "subtitle_path": subtitle_path,
        "materials": downloaded_videos,
        "cross_post_state": cross_post_state,
        "cross_post_results": None,
        "cross_post_error": None,
        "cross_post_owner": _cross_post_process_owner if should_cross_post else None,
        "warnings": generation_warnings or None,
        "quality_critique": quality_critique,
    }
    sm.state.update_task(
        task_id, state=const.TASK_STATE_COMPLETE, progress=100, **kwargs
    )

    if should_cross_post:
        scheduling_error = _schedule_cross_post(
            task_id=task_id,
            video_paths=final_video_paths,
            params=params,
            video_script=video_script,
            platforms=platforms,
            youtube_privacy_status=(
                upload_post.upload_post_service.youtube_privacy_status
            ),
        )
        # 队列满或线程池关闭属于同步可知的调度失败。任务状态已经由调度函数
        # 更新，这里同步修正返回快照，避免调用方收到与后续查询不一致的 pending。
        if scheduling_error:
            kwargs["cross_post_state"] = const.CROSS_POST_STATE_FAILED
            kwargs["cross_post_error"] = scheduling_error
            kwargs["cross_post_owner"] = None

    return kwargs


def start(
    task_id,
    params: VideoParams,
    stop_at: str = "video",
    voice_preview: dict | None = None,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    allow_server_file_input: bool = False,
):
    """
    执行任务流水线，并确保未预期异常也会转换成可查询的失败状态。

    ``allow_server_file_input`` 只供本机 CLI 使用。HTTP API 和 WebUI 必须保持
    默认值，让自定义音频始终受当前任务目录约束。
    """
    try:
        return _run_pipeline(
            task_id,
            params,
            stop_at=stop_at,
            voice_preview=voice_preview,
            loomloom_video_request=loomloom_video_request,
            allow_server_file_input=allow_server_file_input,
        )
    except Exception as exc:
        logger.exception(
            f"unexpected task pipeline failure, task_id: {task_id}, error: {exc}"
        )
        return _mark_task_failed(
            task_id,
            "pipeline",
            f"{type(exc).__name__}: {exc}",
        )


if __name__ == "__main__":
    task_id = "task_id"
    params = VideoParams(
        video_subject="金钱的作用",
        voice_name="zh-CN-XiaoyiNeural-Female",
        voice_rate=1.0,
    )
    start(task_id, params, stop_at="video")
