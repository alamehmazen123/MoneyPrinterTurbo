import os
import random
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from moviepy import (
    ImageClip,
    VideoFileClip,
)

# add project root to python path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.config import config
from app.models.schema import MaterialInfo, VideoTransitionMode
from app.services import render_cache
from app.services import video as vd
from app.utils import utils

resources_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "resources")


class _FakeMoviePyClip:
    """为最终混音单测提供最小 MoviePy 接口，避免 CI 真实编码大型视频。"""

    def __init__(self, *, duration=5, fps=44100):
        self.duration = duration
        self.fps = fps
        self.close_calls = 0
        self.with_audio_result = self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self):
        self.close_calls += 1

    def with_effects(self, _effects):
        return self

    def with_audio(self, _audio):
        return self.with_audio_result


class TestVideoService(unittest.TestCase):
    def setUp(self):
        self.original_app_config = dict(config.app)
        self.test_img_path = os.path.join(resources_dir, "1.png")
        vd._runtime_disabled_video_codecs.clear()
        vd._ffmpeg_encoder_exists.cache_clear()

    def tearDown(self):
        config.app.clear()
        config.app.update(self.original_app_config)
        vd._runtime_disabled_video_codecs.clear()
        vd._ffmpeg_encoder_exists.cache_clear()

    def test_delete_files_deduplicates_paths_and_ignores_missing_files(self):
        """
        循环片段会让同一路径在拼接列表中重复出现，清理时每个路径只能删除一次。

        已不存在的文件属于幂等清理的正常状态，不应再产生误导用户的失败日志。
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            existing_file = os.path.join(temp_dir, "temp-clip-1.mp4")
            missing_file = os.path.join(temp_dir, "already-removed.mp4")
            Path(existing_file).write_bytes(b"temporary clip")

            original_remove = os.remove
            with (
                patch.object(vd.os, "remove", wraps=original_remove) as remove,
                patch.object(vd.logger, "warning") as warning,
            ):
                vd.delete_files(
                    [
                        existing_file,
                        existing_file,
                        missing_file,
                        missing_file,
                    ]
                )

        self.assertEqual(
            [item.args[0] for item in remove.call_args_list],
            [existing_file, missing_file],
        )
        warning.assert_not_called()

    def test_delete_files_logs_actionable_os_errors(self):
        """权限等真实清理失败必须保留路径和系统错误，方便定位残留文件。"""
        with (
            patch.object(
                vd.os,
                "remove",
                side_effect=PermissionError("permission denied"),
            ),
            patch.object(vd.logger, "warning") as warning,
        ):
            vd.delete_files(["protected-temp-clip.mp4"])

        warning.assert_called_once()
        message = warning.call_args.args[0]
        self.assertIn("protected-temp-clip.mp4", message)
        self.assertIn("permission denied", message)

    def test_generate_video_reports_successful_bgm_mix_and_closes_sources(self):
        """BGM 混合成功后应返回 True，并释放所有原始文件 reader。"""
        params = vd.VideoParams(
            video_subject="test",
            subtitle_enabled=False,
            bgm_type="sonilo",
        )
        source_video = _FakeMoviePyClip()
        voice_source = _FakeMoviePyClip()
        bgm_source = _FakeMoviePyClip()
        mixed_audio = _FakeMoviePyClip(fps=48000)
        final_video = _FakeMoviePyClip()
        source_video.with_audio_result = final_video

        with (
            patch.object(
                vd, "_open_video_clip_quietly", return_value=source_video
            ),
            patch.object(
                vd, "AudioFileClip", side_effect=[voice_source, bgm_source]
            ),
            patch.object(vd, "CompositeAudioClip", return_value=mixed_audio),
            patch.object(vd, "_write_videofile_with_codec_fallback") as writer,
            patch.object(vd, "_get_configured_video_codec", return_value="libx264"),
        ):
            result = vd.generate_video(
                video_path="combined.mp4",
                audio_path="voice.mp3",
                subtitle_path="",
                output_file="final.mp4",
                params=params,
                bgm_file_override="sonilo.m4a",
            )

        self.assertTrue(result)
        writer.assert_called_once()
        self.assertEqual(writer.call_args.kwargs["audio_fps"], 48000)
        self.assertEqual(source_video.close_calls, 1)
        self.assertEqual(voice_source.close_calls, 1)
        self.assertEqual(bgm_source.close_calls, 1)
        self.assertEqual(final_video.close_calls, 1)

    def test_generate_video_keeps_output_and_reports_failed_bgm_mix(self):
        """BGM 打开失败时仍应只写一次无 BGM 视频，并返回 False。"""
        params = vd.VideoParams(
            video_subject="test",
            subtitle_enabled=False,
            bgm_type="sonilo",
        )
        source_video = _FakeMoviePyClip()
        voice_source = _FakeMoviePyClip()
        final_video = _FakeMoviePyClip()
        source_video.with_audio_result = final_video

        with (
            patch.object(
                vd, "_open_video_clip_quietly", return_value=source_video
            ),
            patch.object(
                vd,
                "AudioFileClip",
                side_effect=[voice_source, RuntimeError("invalid BGM")],
            ),
            patch.object(vd, "CompositeAudioClip") as composite_audio,
            patch.object(vd, "_write_videofile_with_codec_fallback") as writer,
            patch.object(vd, "_get_configured_video_codec", return_value="libx264"),
            patch.object(vd.logger, "exception") as log_exception,
        ):
            result = vd.generate_video(
                video_path="combined.mp4",
                audio_path="voice.mp3",
                subtitle_path="",
                output_file="final.mp4",
                params=params,
                bgm_file_override="broken.m4a",
            )

        self.assertFalse(result)
        writer.assert_called_once()
        composite_audio.assert_not_called()
        log_exception.assert_called_once()
        self.assertEqual(source_video.close_calls, 1)
        self.assertEqual(voice_source.close_calls, 1)
        self.assertEqual(final_video.close_calls, 1)

    def test_generate_video_skips_every_bgm_source_when_volume_is_zero(self):
        """0 音量必须在解析文件前统一短路当前来源和未来提供商。"""
        test_cases = [
            ("random", None),
            ("custom", None),
            ("sonilo", "sonilo.m4a"),
            ("future_provider", "future-provider.wav"),
        ]
        for bgm_type, bgm_override in test_cases:
            with self.subTest(bgm_type=bgm_type):
                params = vd.VideoParams(
                    video_subject="test",
                    subtitle_enabled=False,
                    bgm_type=bgm_type,
                    bgm_file="missing-background.mp3",
                    bgm_volume=0.0,
                )
                source_video = _FakeMoviePyClip()
                voice_source = _FakeMoviePyClip()
                final_video = _FakeMoviePyClip()
                source_video.with_audio_result = final_video

                with (
                    patch.object(
                        vd,
                        "_open_video_clip_quietly",
                        return_value=source_video,
                    ),
                    patch.object(
                        vd, "AudioFileClip", return_value=voice_source
                    ) as audio_file_clip,
                    patch.object(vd, "get_bgm_file") as get_bgm_file,
                    patch.object(vd, "CompositeAudioClip") as composite_audio,
                    patch.object(
                        vd, "_write_videofile_with_codec_fallback"
                    ) as writer,
                    patch.object(
                        vd, "_get_configured_video_codec", return_value="libx264"
                    ),
                ):
                    result = vd.generate_video(
                        video_path="combined.mp4",
                        audio_path="voice.mp3",
                        subtitle_path="",
                        output_file="final.mp4",
                        params=params,
                        bgm_file_override=bgm_override,
                    )

                self.assertTrue(result)
                audio_file_clip.assert_called_once_with("voice.mp3")
                get_bgm_file.assert_not_called()
                composite_audio.assert_not_called()
                writer.assert_called_once()
                self.assertEqual(source_video.close_calls, 1)
                self.assertEqual(voice_source.close_calls, 1)
                self.assertEqual(final_video.close_calls, 1)

    def test_generate_video_chooses_looping_by_bgm_file_source(self):
        """默认曲库需要循环，任务层提供的时长适配文件不应依赖提供商名称。"""
        test_cases = [
            ("random", None, True),
            ("custom", None, True),
            ("sonilo", "sonilo.m4a", False),
            ("future_provider", "future-provider.wav", False),
        ]
        for bgm_type, bgm_override, should_loop in test_cases:
            with self.subTest(bgm_type=bgm_type, bgm_override=bgm_override):
                params = vd.VideoParams(
                    video_subject="test",
                    subtitle_enabled=False,
                    bgm_type=bgm_type,
                    bgm_file="library.mp3",
                    bgm_volume=0.2,
                )
                source_video = _FakeMoviePyClip()
                voice_source = _FakeMoviePyClip()
                bgm_source = _FakeMoviePyClip()
                mixed_audio = _FakeMoviePyClip()
                final_video = _FakeMoviePyClip()
                source_video.with_audio_result = final_video

                with (
                    patch.object(
                        vd,
                        "_open_video_clip_quietly",
                        return_value=source_video,
                    ),
                    patch.object(
                        vd,
                        "AudioFileClip",
                        side_effect=[voice_source, bgm_source],
                    ),
                    patch.object(vd, "get_bgm_file", return_value="library.mp3"),
                    patch.object(vd, "CompositeAudioClip", return_value=mixed_audio),
                    patch.object(vd.afx, "AudioLoop") as audio_loop,
                    patch.object(vd, "_write_videofile_with_codec_fallback"),
                    patch.object(
                        vd, "_get_configured_video_codec", return_value="libx264"
                    ),
                ):
                    result = vd.generate_video(
                        video_path="combined.mp4",
                        audio_path="voice.mp3",
                        subtitle_path="",
                        output_file="final.mp4",
                        params=params,
                        bgm_file_override=bgm_override,
                    )

                self.assertTrue(result)
                if should_loop:
                    audio_loop.assert_called_once_with(duration=source_video.duration)
                else:
                    audio_loop.assert_not_called()

    def test_generate_video_includes_logo_overlay_without_subtitles(self):
        """Regression test: the logo composite must NOT be nested inside the subtitle-only
        branch — before the refactor, a logo with subtitles disabled would have been silently
        skipped since CompositeVideoClip() was only ever called inside `if subtitle_path...`."""
        params = vd.VideoParams(
            video_subject="test",
            subtitle_enabled=False,
            bgm_type="",
            logo_enabled=True,
            logo_file="/fake/logo.png",
        )
        source_video = _FakeMoviePyClip()
        voice_source = _FakeMoviePyClip()
        composited = _FakeMoviePyClip()
        final_video = _FakeMoviePyClip()
        composited.with_audio_result = final_video
        fake_logo_clip = _FakeMoviePyClip()

        with (
            patch.object(vd, "_open_video_clip_quietly", return_value=source_video),
            patch.object(vd, "AudioFileClip", return_value=voice_source),
            patch.object(
                vd.logo_service, "resolve_logo_file", return_value="/fake/logo.png"
            ),
            patch.object(vd, "_build_logo_clip", return_value=fake_logo_clip) as build_logo,
            patch.object(vd, "CompositeVideoClip", return_value=composited) as composite,
            patch.object(vd, "_write_videofile_with_codec_fallback") as writer,
            patch.object(vd, "_get_configured_video_codec", return_value="libx264"),
        ):
            result = vd.generate_video(
                video_path="combined.mp4",
                audio_path="voice.mp3",
                subtitle_path="",
                output_file="final.mp4",
                params=params,
            )

        self.assertTrue(result)
        composite.assert_called_once_with([source_video, fake_logo_clip])
        build_logo.assert_called_once()
        self.assertEqual(build_logo.call_args.args[0], "/fake/logo.png")
        self.assertEqual(build_logo.call_args.args[3], "top_right")
        writer.assert_called_once()
        self.assertEqual(composited.close_calls, 1)

    def test_generate_video_skips_composite_when_no_subtitle_and_no_logo(self):
        """The common case (no subtitles, no logo) must not call CompositeVideoClip at all —
        behavior unchanged from before the logo feature existed."""
        params = vd.VideoParams(
            video_subject="test", subtitle_enabled=False, bgm_type="", logo_enabled=False,
        )
        source_video = _FakeMoviePyClip()
        voice_source = _FakeMoviePyClip()
        final_video = _FakeMoviePyClip()
        source_video.with_audio_result = final_video

        with (
            patch.object(vd, "_open_video_clip_quietly", return_value=source_video),
            patch.object(vd, "AudioFileClip", return_value=voice_source),
            patch.object(vd, "CompositeVideoClip") as composite,
            patch.object(vd, "_write_videofile_with_codec_fallback") as writer,
            patch.object(vd, "_get_configured_video_codec", return_value="libx264"),
        ):
            result = vd.generate_video(
                video_path="combined.mp4",
                audio_path="voice.mp3",
                subtitle_path="",
                output_file="final.mp4",
                params=params,
            )

        self.assertTrue(result)
        composite.assert_not_called()
        writer.assert_called_once()

    def test_generate_video_skips_logo_gracefully_when_path_is_invalid(self):
        """An unresolvable logo_file (e.g. tampered/outside the uploaded-logo directory) must
        degrade to "no overlay," never fail the whole render."""
        params = vd.VideoParams(
            video_subject="test",
            subtitle_enabled=False,
            bgm_type="",
            logo_enabled=True,
            logo_file="../../etc/passwd.png",
        )
        source_video = _FakeMoviePyClip()
        voice_source = _FakeMoviePyClip()
        final_video = _FakeMoviePyClip()
        source_video.with_audio_result = final_video

        with (
            patch.object(vd, "_open_video_clip_quietly", return_value=source_video),
            patch.object(vd, "AudioFileClip", return_value=voice_source),
            patch.object(
                vd.logo_service,
                "resolve_logo_file",
                side_effect=ValueError("unsupported logo file path"),
            ),
            patch.object(vd, "CompositeVideoClip") as composite,
            patch.object(vd, "_write_videofile_with_codec_fallback") as writer,
            patch.object(vd, "_get_configured_video_codec", return_value="libx264"),
        ):
            result = vd.generate_video(
                video_path="combined.mp4",
                audio_path="voice.mp3",
                subtitle_path="",
                output_file="final.mp4",
                params=params,
            )

        self.assertTrue(result)
        composite.assert_not_called()
        writer.assert_called_once()

    def test_build_logo_clip_positions_all_four_corners_within_bounds(self):
        """Real ImageClip/resize/position math (no mocking) — confirms the logo never lands
        outside the video frame and preserves aspect ratio when scaled."""
        video_width, video_height = 1080, 1920
        for position in ("top_left", "top_right", "bottom_left", "bottom_right"):
            with self.subTest(position=position):
                clip = vd._build_logo_clip(
                    self.test_img_path, video_width, video_height, position,
                    scale_pct=0.15, margin_pct=3.0, opacity=0.8, duration=5.0,
                )
                self.assertIsNotNone(clip)
                x, y = clip.pos(0)
                self.assertGreaterEqual(x, 0)
                self.assertGreaterEqual(y, 0)
                self.assertLessEqual(x + clip.w, video_width)
                self.assertLessEqual(y + clip.h, video_height)
                self.assertAlmostEqual(clip.w, video_width * 0.15, delta=1)
                self.assertEqual(clip.duration, 5.0)
                clip.close()

    def test_build_logo_clip_returns_none_for_unreadable_file(self):
        clip = vd._build_logo_clip(
            "/definitely/does/not/exist.png", 1080, 1920, "top_right",
            scale_pct=0.15, margin_pct=3.0, opacity=1.0, duration=5.0,
        )
        self.assertIsNone(clip)

    def test_preprocess_video(self):
        if not os.path.exists(self.test_img_path):
            self.fail(f"test image not found: {self.test_img_path}")

        local_videos_dir = utils.storage_dir("local_videos", create=True)
        safe_img_path = os.path.join(local_videos_dir, "test-preprocess-1.png")
        shutil.copy2(self.test_img_path, safe_img_path)

        # test preprocess_video function
        m = MaterialInfo()
        m.url = os.path.basename(safe_img_path)
        m.provider = "local"
        print(m)

        try:
            materials = vd.preprocess_video([m], clip_duration=4)
            print(materials)

            # verify result
            self.assertIsNotNone(materials)
            self.assertEqual(len(materials), 1)
            self.assertTrue(materials[0].url.endswith(".mp4"))

            # moviepy get video info
            clip = VideoFileClip(materials[0].url)
            try:
                print(clip)
            finally:
                clip.close()

            # clean generated test video file
            if os.path.exists(materials[0].url):
                os.remove(materials[0].url)
        finally:
            if os.path.exists(safe_img_path):
                os.remove(safe_img_path)

    def test_preprocess_video_rejects_material_outside_local_videos(self):
        """
        local 素材路径来自 API 参数，不能允许任意绝对路径进入 MoviePy。
        这里验证非 local_videos 白名单目录内的路径会被跳过，避免任意文件读取。
        """
        m = MaterialInfo(provider="local", url=self.test_img_path)

        materials = vd.preprocess_video([m], clip_duration=4)

        self.assertEqual(materials, [])

    def test_get_bgm_file_accepts_song_directory_filename(self):
        """
        BGM 列表接口现在只暴露文件名；生成视频时应能把文件名安全解析回
        resource/songs 白名单目录，保持正常使用路径可用。
        """
        song_dir = utils.song_dir()
        bgm_path = os.path.join(song_dir, "test-safe-bgm.mp3")
        Path(bgm_path).write_bytes(b"fake-mp3")

        try:
            self.assertEqual(vd.get_bgm_file(bgm_file="test-safe-bgm.mp3"), bgm_path)
        finally:
            if os.path.exists(bgm_path):
                os.remove(bgm_path)

    def test_get_bgm_file_accepts_project_relative_song_path(self):
        """
        用户在 WebUI 中可能直接填写 ./resource/songs/xxx.mp3。该路径虽然是
        项目根目录相对路径，但实际文件仍在 resource/songs 白名单目录内，
        应该被接受，避免自定义背景音乐被误判为不存在。
        """
        song_dir = utils.song_dir()
        bgm_path = os.path.join(song_dir, "test-relative-bgm.mp3")
        Path(bgm_path).write_bytes(b"fake-mp3")

        try:
            self.assertEqual(
                vd.get_bgm_file(bgm_file="./resource/songs/test-relative-bgm.mp3"),
                bgm_path,
            )
        finally:
            if os.path.exists(bgm_path):
                os.remove(bgm_path)

    def test_get_bgm_file_rejects_path_outside_song_directory(self):
        """
        用户传入的 bgm_file 不能直接作为本地路径打开，否则可能读取系统文件。
        即使外部文件存在，也必须因为不在 songs 目录内被拒绝。
        """
        with tempfile.NamedTemporaryFile(suffix=".mp3") as temp_bgm:
            self.assertEqual(vd.get_bgm_file(bgm_file=temp_bgm.name), "")

    def test_get_ffmpeg_binary_uses_configured_env_path(self):
        """配置中显式指定 ffmpeg 时，应优先使用该路径。"""
        with patch.dict(os.environ, {"IMAGEIO_FFMPEG_EXE": "/tmp/custom-ffmpeg"}, clear=True):
            self.assertEqual(utils.get_ffmpeg_binary(), "/tmp/custom-ffmpeg")

    def test_get_ffmpeg_binary_falls_back_to_imageio_ffmpeg(self):
        """
        Windows 便携包里系统 PATH 可能没有 ffmpeg，但 moviepy 依赖的
        imageio-ffmpeg 通常会提供可执行文件。这里验证该兜底路径可用。
        """
        fake_imageio_ffmpeg = types.SimpleNamespace(
            get_ffmpeg_exe=lambda: "/tmp/bundled-ffmpeg"
        )

        with patch.dict(os.environ, {}, clear=True), patch.object(
            utils.shutil, "which", return_value=None
        ), patch.dict(sys.modules, {"imageio_ffmpeg": fake_imageio_ffmpeg}):
            self.assertEqual(utils.get_ffmpeg_binary(), "/tmp/bundled-ffmpeg")

    def test_get_effective_video_codec_falls_back_when_encoder_missing(self):
        """
        用户选择的硬件编码器必须先经过 FFmpeg encoder 列表检测。检测不到
        时直接回退 libx264，避免生成任务在写文件阶段才失败。
        """
        config.app["video_codec"] = "h264_nvenc"

        with patch.object(vd, "_ffmpeg_encoder_exists", return_value=False):
            self.assertEqual(vd._get_effective_video_codec(), "libx264")

    def test_get_configured_video_codec_uses_stable_default_when_unset(self):
        """
        WebUI 的“默认”模式不会持久化 video_codec。后端必须在配置缺失时继续
        明确返回 libx264，不能把空值直接交给 MoviePy 或 FFmpeg 自行决定。
        """
        config.app.pop("video_codec", None)

        self.assertEqual(vd._get_configured_video_codec(), "libx264")

    def test_get_configured_video_codec_preserves_explicit_libx264(self):
        """
        用户明确选择 libx264 时需要保持固定选择。它与“跟随项目默认策略”当前
        结果相同，但配置语义不同，未来调整默认值时不能影响显式选择。
        """
        config.app["video_codec"] = "libx264"

        self.assertEqual(vd._get_configured_video_codec(), "libx264")

    def test_ffmpeg_encoder_exists_falls_back_when_probe_fails(self):
        """
        Windows 上用户配置的 ffmpeg 可能因为路径损坏、权限或杀软拦截而无法
        正常执行。encoder 探测失败时必须返回 False，让上层稳定回退 libx264。
        """
        with patch.object(
            vd.subprocess,
            "run",
            side_effect=OSError("permission denied"),
        ):
            self.assertFalse(vd._ffmpeg_encoder_exists("C:/ffmpeg/bin/ffmpeg.exe", "h264_nvenc"))

    def test_write_videofile_falls_back_after_runtime_encoder_failure(self):
        """
        FFmpeg 声明支持某个硬件编码器，不代表当前显卡或驱动一定可用。
        首次实际编码失败后，应立即用 libx264 重试，并在本进程禁用该编码器。
        """

        class _FakeClip:
            def __init__(self):
                self.codecs = []

            def write_videofile(self, output_file, codec, **kwargs):
                self.codecs.append(codec)
                if codec == "h264_nvenc":
                    raise RuntimeError("nvenc device not available")

        fake_clip = _FakeClip()

        with patch.object(vd, "_ffmpeg_encoder_exists", return_value=True):
            used_codec = vd._write_videofile_with_codec_fallback(
                fake_clip,
                "/tmp/fake.mp4",
                codec="h264_nvenc",
                logger=None,
                fps=30,
            )

        self.assertEqual(used_codec, "libx264")
        self.assertEqual(fake_clip.codecs, ["h264_nvenc", "libx264"])
        self.assertIn("h264_nvenc", vd._runtime_disabled_video_codecs)

    def test_write_videofile_does_not_disable_codec_when_fallback_also_fails(self):
        """
        如果 libx264 兜底也失败，失败原因更可能是输出路径、权限、文件占用等
        通用问题，不能误判为硬件编码器不可用。
        """

        class _FakeClip:
            def write_videofile(self, output_file, codec, **kwargs):
                raise RuntimeError(f"{codec} cannot write output")

        with patch.object(vd, "_ffmpeg_encoder_exists", return_value=True):
            with self.assertRaises(RuntimeError):
                vd._write_videofile_with_codec_fallback(
                    _FakeClip(),
                    "/tmp/fake.mp4",
                    codec="h264_nvenc",
                    logger=None,
                    fps=30,
                )

        self.assertNotIn("h264_nvenc", vd._runtime_disabled_video_codecs)

    def test_format_ffmpeg_concat_path_normalizes_windows_path(self):
        """
        concat demuxer 的文件列表对 Windows 反斜杠较敏感，写入 list 前统一
        转成正斜杠，并继续保留单引号转义。
        """
        with patch.object(
            vd.os.path,
            "abspath",
            return_value=r"C:\Users\Test User's Videos\clip.mp4",
        ):
            self.assertEqual(
                vd._format_ffmpeg_concat_path(
                    r"C:\Users\Test User's Videos\clip.mp4"
                ),
                "C:/Users/Test User'\\''s Videos/clip.mp4",
            )

    def test_concat_video_clips_falls_back_after_runtime_encoder_failure(self):
        """
        最终 ffmpeg concat 阶段也要具备同样的回退能力。这里用 mock 模拟
        h264_nvenc 编码失败，确认会自动再用 libx264 执行一次。
        """
        config.app["video_codec"] = "h264_nvenc"

        def fake_run(command, capture_output, text, check):
            codec_index = command.index("-c:v") + 1
            codec = command[codec_index]
            if codec == "h264_nvenc":
                return types.SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="nvenc device not available",
                )
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            clip_file = os.path.join(temp_dir, "clip.mp4")
            output_file = os.path.join(temp_dir, "combined.mp4")
            Path(clip_file).write_bytes(b"fake")

            with patch.object(vd, "_ffmpeg_encoder_exists", return_value=True):
                with patch.object(vd.subprocess, "run", side_effect=fake_run) as run:
                    vd.concat_video_clips_with_ffmpeg(
                        clip_files=[clip_file],
                        output_file=output_file,
                        threads=1,
                        output_dir=temp_dir,
                    )

        used_codecs = [
            call.args[0][call.args[0].index("-c:v") + 1]
            for call in run.call_args_list
        ]
        self.assertEqual(used_codecs, ["h264_nvenc", "libx264"])
        self.assertIn("h264_nvenc", vd._runtime_disabled_video_codecs)

    def test_concat_video_clips_does_not_disable_codec_when_fallback_also_fails(self):
        """
        concat 阶段如果 libx264 也失败，说明可能是输入 list、路径或输出权限
        问题，不能把硬件编码器加入运行时禁用列表。
        """
        config.app["video_codec"] = "h264_nvenc"

        def fake_run(command, capture_output, text, check):
            codec_index = command.index("-c:v") + 1
            codec = command[codec_index]
            return types.SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=f"{codec} cannot write output",
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            clip_file = os.path.join(temp_dir, "clip.mp4")
            output_file = os.path.join(temp_dir, "combined.mp4")
            Path(clip_file).write_bytes(b"fake")

            with patch.object(vd, "_ffmpeg_encoder_exists", return_value=True):
                with patch.object(vd.subprocess, "run", side_effect=fake_run):
                    with self.assertRaises(RuntimeError):
                        vd.concat_video_clips_with_ffmpeg(
                            clip_files=[clip_file],
                            output_file=output_file,
                            threads=1,
                            output_dir=temp_dir,
                        )

        self.assertNotIn("h264_nvenc", vd._runtime_disabled_video_codecs)

    def test_concat_video_clips_adds_vf_when_video_filter_given(self):
        """video-quality roadmap Phase 4 step 2: the hard-cut concat path already re-encodes,
        so the shared grade + grain rides along as a -vf flag with no extra ffmpeg pass."""

        def fake_run(command, capture_output, text, check):
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            clip_file = os.path.join(temp_dir, "clip.mp4")
            output_file = os.path.join(temp_dir, "combined.mp4")
            Path(clip_file).write_bytes(b"fake")

            with patch.object(vd.subprocess, "run", side_effect=fake_run) as run:
                vd.concat_video_clips_with_ffmpeg(
                    clip_files=[clip_file],
                    output_file=output_file,
                    threads=1,
                    output_dir=temp_dir,
                    video_filter="eq=contrast=1.08,noise=alls=6:allf=t",
                )

        command = run.call_args.args[0]
        self.assertEqual(
            command[command.index("-vf") + 1], "eq=contrast=1.08,noise=alls=6:allf=t"
        )

    def test_concat_video_clips_omits_vf_when_no_video_filter_given(self):
        def fake_run(command, capture_output, text, check):
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            clip_file = os.path.join(temp_dir, "clip.mp4")
            output_file = os.path.join(temp_dir, "combined.mp4")
            Path(clip_file).write_bytes(b"fake")

            with patch.object(vd.subprocess, "run", side_effect=fake_run) as run:
                vd.concat_video_clips_with_ffmpeg(
                    clip_files=[clip_file],
                    output_file=output_file,
                    threads=1,
                    output_dir=temp_dir,
                )

        command = run.call_args.args[0]
        self.assertNotIn("-vf", command)

    def test_concat_video_clips_applies_the_requested_quality_preset(self):
        """video-quality roadmap Phase 6/11: encode speed/quality rides along on this already-
        re-encoding path as -preset/-crf, defaulting to Balanced when unspecified."""

        def fake_run(command, capture_output, text, check):
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            clip_file = os.path.join(temp_dir, "clip.mp4")
            output_file = os.path.join(temp_dir, "combined.mp4")
            Path(clip_file).write_bytes(b"fake")

            with patch.object(vd.subprocess, "run", side_effect=fake_run) as run:
                vd.concat_video_clips_with_ffmpeg(
                    clip_files=[clip_file],
                    output_file=output_file,
                    threads=1,
                    output_dir=temp_dir,
                    quality_preset="Fast",
                )

        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-preset") + 1], "veryfast")
        self.assertEqual(command[command.index("-crf") + 1], "26")

    def test_concat_video_clips_defaults_to_balanced_quality(self):
        def fake_run(command, capture_output, text, check):
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            clip_file = os.path.join(temp_dir, "clip.mp4")
            output_file = os.path.join(temp_dir, "combined.mp4")
            Path(clip_file).write_bytes(b"fake")

            with patch.object(vd.subprocess, "run", side_effect=fake_run) as run:
                vd.concat_video_clips_with_ffmpeg(
                    clip_files=[clip_file],
                    output_file=output_file,
                    threads=1,
                    output_dir=temp_dir,
                )

        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-preset") + 1], "medium")
        self.assertEqual(command[command.index("-crf") + 1], "23")

    def test_xfade_concat_builds_one_input_per_clip_and_maps_the_output_label(self):
        """xfade_concat_video_clips_with_ffmpeg() — video-quality roadmap Phase 1's real
        crossfade concat. Verifies the constructed ffmpeg command shape (one -i per clip, the
        filter_complex graph, and -map of the final output label) without a real ffmpeg call."""
        with tempfile.TemporaryDirectory() as temp_dir:
            clip_files = [
                os.path.join(temp_dir, "clip-1.mp4"),
                os.path.join(temp_dir, "clip-2.mp4"),
                os.path.join(temp_dir, "clip-3.mp4"),
            ]
            for clip_file in clip_files:
                Path(clip_file).write_bytes(b"fake")
            output_file = os.path.join(temp_dir, "combined.mp4")

            with patch.object(vd.subprocess, "run") as run:
                run.return_value = types.SimpleNamespace(returncode=0, stdout="", stderr="")
                vd.xfade_concat_video_clips_with_ffmpeg(
                    clip_files=clip_files,
                    clip_durations=[4.0, 6.0, 5.0],
                    transition_mode="FadeIn",
                    transition_duration=0.35,
                    output_file=output_file,
                    threads=2,
                    output_dir=temp_dir,
                    max_duration=14.0,
                )

            command = run.call_args.args[0]
            input_indices = [i for i, arg in enumerate(command) if arg == "-i"]
            self.assertEqual(len(input_indices), 3)
            for index, clip_file in zip(input_indices, clip_files):
                self.assertEqual(command[index + 1], clip_file)
            filter_complex = command[command.index("-filter_complex") + 1]
            self.assertEqual(filter_complex.count("xfade="), 2)
            self.assertEqual(command[command.index("-map") + 1], "[vout]")
            self.assertIn("-t", command)
            self.assertEqual(command[command.index("-t") + 1], "14.000")

    def test_xfade_concat_chains_the_shared_grade_filter_onto_the_final_label(self):
        """video-quality roadmap Phase 4 step 2: an optional video_filter (the shared grade +
        grain) must be chained onto the xfade graph's own final label, and -map must follow it
        to the new, relabeled output rather than the pre-grade [vout]."""
        with tempfile.TemporaryDirectory() as temp_dir:
            clip_files = [
                os.path.join(temp_dir, "clip-1.mp4"),
                os.path.join(temp_dir, "clip-2.mp4"),
            ]
            for clip_file in clip_files:
                Path(clip_file).write_bytes(b"fake")
            output_file = os.path.join(temp_dir, "combined.mp4")

            with patch.object(vd.subprocess, "run") as run:
                run.return_value = types.SimpleNamespace(returncode=0, stdout="", stderr="")
                vd.xfade_concat_video_clips_with_ffmpeg(
                    clip_files=clip_files,
                    clip_durations=[4.0, 6.0],
                    transition_mode="FadeIn",
                    transition_duration=0.35,
                    output_file=output_file,
                    threads=2,
                    output_dir=temp_dir,
                    video_filter="eq=contrast=1.08",
                )

            command = run.call_args.args[0]
            filter_complex = command[command.index("-filter_complex") + 1]
            self.assertIn(";[vout]eq=contrast=1.08[vout_graded]", filter_complex)
            self.assertEqual(command[command.index("-map") + 1], "[vout_graded]")

    def test_xfade_concat_applies_the_requested_quality_preset(self):
        """video-quality roadmap Phase 6/11: same -preset/-crf contract as the hard-cut path."""
        with tempfile.TemporaryDirectory() as temp_dir:
            clip_files = [
                os.path.join(temp_dir, "clip-1.mp4"),
                os.path.join(temp_dir, "clip-2.mp4"),
            ]
            for clip_file in clip_files:
                Path(clip_file).write_bytes(b"fake")
            output_file = os.path.join(temp_dir, "combined.mp4")

            with patch.object(vd.subprocess, "run") as run:
                run.return_value = types.SimpleNamespace(returncode=0, stdout="", stderr="")
                vd.xfade_concat_video_clips_with_ffmpeg(
                    clip_files=clip_files,
                    clip_durations=[4.0, 6.0],
                    transition_mode="FadeIn",
                    transition_duration=0.35,
                    output_file=output_file,
                    threads=2,
                    output_dir=temp_dir,
                    quality_preset="Professional",
                )

            command = run.call_args.args[0]
            self.assertEqual(command[command.index("-preset") + 1], "slow")
            self.assertEqual(command[command.index("-crf") + 1], "19")

    def test_xfade_concat_falls_back_after_runtime_encoder_failure(self):
        """Same codec-fallback contract as the hard-cut concat path (see
        test_concat_video_clips_falls_back_after_runtime_encoder_failure) — a hardware encoder
        failing must not fail the whole render, and must get disabled for the rest of the
        process after libx264 confirms it can write the file."""
        config.app["video_codec"] = "h264_nvenc"

        def fake_run(command, capture_output, text, check):
            codec = command[command.index("-c:v") + 1]
            if codec == "h264_nvenc":
                return types.SimpleNamespace(
                    returncode=1, stdout="", stderr="nvenc device not available"
                )
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            clip_files = [
                os.path.join(temp_dir, "clip-1.mp4"),
                os.path.join(temp_dir, "clip-2.mp4"),
            ]
            for clip_file in clip_files:
                Path(clip_file).write_bytes(b"fake")
            output_file = os.path.join(temp_dir, "combined.mp4")

            with patch.object(vd, "_ffmpeg_encoder_exists", return_value=True):
                with patch.object(vd.subprocess, "run", side_effect=fake_run) as run:
                    vd.xfade_concat_video_clips_with_ffmpeg(
                        clip_files=clip_files,
                        clip_durations=[4.0, 6.0],
                        transition_mode="FadeIn",
                        transition_duration=0.35,
                        output_file=output_file,
                        threads=2,
                        output_dir=temp_dir,
                    )

        used_codecs = [
            call.args[0][call.args[0].index("-c:v") + 1] for call in run.call_args_list
        ]
        self.assertEqual(used_codecs, ["h264_nvenc", "libx264"])
        self.assertIn("h264_nvenc", vd._runtime_disabled_video_codecs)

    class _FakeAudioClip:
        duration = 10.0

        def close(self):
            pass

    def test_combine_videos_uses_hard_cut_concat_when_transition_mode_is_none(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(vd, "AudioFileClip", return_value=self._FakeAudioClip()),
                patch.object(vd, "_open_video_clip_quietly") as open_clip,
                patch.object(vd, "close_clip"),
                patch.object(vd, "_prepare_clip_for_slot") as prepare_slot,
                patch.object(vd, "concat_video_clips_with_ffmpeg") as hard_cut,
                patch.object(vd, "xfade_concat_video_clips_with_ffmpeg") as xfade,
                patch.object(vd, "_generate_clip_thumbnail", return_value=False),
            ):
                source_clip = MagicMock()
                source_clip.duration = 10.0
                source_clip.size = (1080, 1920)
                open_clip.return_value = source_clip

                prepared = vd.SubClippedVideoClip(
                    file_path=os.path.join(temp_dir, "clip-001.mp4"),
                    duration=10.0,
                    width=1080,
                    height=1920,
                )
                prepare_slot.return_value = prepared

                vd.combine_videos(
                    combined_video_path=os.path.join(temp_dir, "combined.mp4"),
                    video_paths=["material.mp4"],
                    audio_file=os.path.join(temp_dir, "audio.mp3"),
                    video_transition_mode=None,
                )

            hard_cut.assert_called_once()
            xfade.assert_not_called()

    def test_combine_videos_uses_xfade_concat_when_transition_mode_is_set(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(vd, "AudioFileClip", return_value=self._FakeAudioClip()),
                patch.object(vd, "_open_video_clip_quietly") as open_clip,
                patch.object(vd, "close_clip"),
                patch.object(vd, "_prepare_clip_for_slot") as prepare_slot,
                patch.object(vd, "concat_video_clips_with_ffmpeg") as hard_cut,
                patch.object(vd, "xfade_concat_video_clips_with_ffmpeg") as xfade,
                patch.object(vd, "_generate_clip_thumbnail", return_value=False),
            ):
                source_clip = MagicMock()
                source_clip.duration = 10.0
                source_clip.size = (1080, 1920)
                open_clip.return_value = source_clip

                prepared = vd.SubClippedVideoClip(
                    file_path=os.path.join(temp_dir, "clip-001.mp4"),
                    duration=10.0,
                    width=1080,
                    height=1920,
                )
                prepare_slot.return_value = prepared

                vd.combine_videos(
                    combined_video_path=os.path.join(temp_dir, "combined.mp4"),
                    video_paths=["material.mp4"],
                    audio_file=os.path.join(temp_dir, "audio.mp3"),
                    video_transition_mode=VideoTransitionMode.fade_in,
                    transition_duration=0.4,
                )

            xfade.assert_called_once()
            hard_cut.assert_not_called()
            self.assertEqual(xfade.call_args.kwargs["transition_mode"], "FadeIn")
            self.assertEqual(xfade.call_args.kwargs["transition_duration"], 0.4)

    class _ShortFakeAudioClip:
        """3s audio (vs. the shared _FakeAudioClip's 10s) so, combined with sequential concat
        mode, exactly one subclipped item is produced — keeping these two render-cache wiring
        tests' call-count assertions simple and unambiguous."""

        duration = 3.0

        def close(self):
            pass

    def test_combine_videos_stores_a_render_cache_entry_on_a_miss(self):
        """video-quality roadmap Phase 17: a cache miss still renders normally, and the
        resulting clip is stored in the render cache for next time."""
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(vd, "AudioFileClip", return_value=self._ShortFakeAudioClip()),
                patch.object(vd, "_open_video_clip_quietly") as open_clip,
                patch.object(vd, "close_clip"),
                patch.object(vd, "_prepare_clip_for_slot") as prepare_slot,
                patch.object(vd, "concat_video_clips_with_ffmpeg"),
                patch.object(vd, "_generate_clip_thumbnail", return_value=False),
                patch.object(
                    vd.render_cache, "get_cached_clip", return_value=None
                ) as get_cached,
                patch.object(vd.render_cache, "store_cached_clip") as store_cached,
            ):
                source_clip = MagicMock()
                source_clip.duration = 10.0
                source_clip.size = (1080, 1920)
                open_clip.return_value = source_clip

                clip_file = os.path.join(temp_dir, "clip-001.mp4")
                prepared = vd.SubClippedVideoClip(
                    file_path=clip_file, duration=10.0, width=1080, height=1920,
                )
                prepare_slot.return_value = prepared

                vd.combine_videos(
                    combined_video_path=os.path.join(temp_dir, "combined.mp4"),
                    video_paths=["material.mp4"],
                    audio_file=os.path.join(temp_dir, "audio.mp3"),
                    video_concat_mode=vd.VideoConcatMode.sequential,
                    video_transition_mode=None,
                )

            get_cached.assert_called_once()
            prepare_slot.assert_called_once()
            store_cached.assert_called_once()
            self.assertEqual(store_cached.call_args.kwargs["rendered_path"], clip_file)
            self.assertEqual(store_cached.call_args.kwargs["duration"], 10.0)

    def test_combine_videos_reuses_a_render_cache_hit_without_re_rendering(self):
        """video-quality roadmap Phase 17: a cache hit copies the cached file into the clip
        slot and skips _prepare_clip_for_slot (the expensive ffmpeg encode) entirely."""
        with tempfile.TemporaryDirectory() as temp_dir:
            cached_file = os.path.join(temp_dir, "cached-clip.mp4")
            with open(cached_file, "wb") as f:
                f.write(b"cached clip bytes")

            with (
                patch.object(vd, "AudioFileClip", return_value=self._ShortFakeAudioClip()),
                patch.object(vd, "_open_video_clip_quietly") as open_clip,
                patch.object(vd, "close_clip"),
                patch.object(vd, "_prepare_clip_for_slot") as prepare_slot,
                patch.object(vd, "concat_video_clips_with_ffmpeg"),
                patch.object(vd, "_generate_clip_thumbnail", return_value=False),
                patch.object(
                    vd.render_cache,
                    "get_cached_clip",
                    return_value=vd.render_cache.CachedClip(
                        file_path=cached_file, duration=7.5, width=1080, height=1920,
                    ),
                ),
                patch.object(vd.render_cache, "store_cached_clip") as store_cached,
            ):
                source_clip = MagicMock()
                source_clip.duration = 10.0
                source_clip.size = (1080, 1920)
                open_clip.return_value = source_clip

                clip_file = os.path.join(temp_dir, "clips", "clip-001.mp4")

                _, clip_records = vd.combine_videos(
                    combined_video_path=os.path.join(temp_dir, "combined.mp4"),
                    video_paths=["material.mp4"],
                    audio_file=os.path.join(temp_dir, "audio.mp3"),
                    video_concat_mode=vd.VideoConcatMode.sequential,
                    video_transition_mode=None,
                )

            prepare_slot.assert_not_called()
            store_cached.assert_not_called()
            self.assertEqual(len(clip_records), 1)
            self.assertEqual(clip_records[0]["duration"], 7.5)
            self.assertTrue(os.path.isfile(clip_file))
            with open(clip_file, "rb") as f:
                self.assertEqual(f.read(), b"cached clip bytes")

    def test_open_video_clip_quietly_suppresses_moviepy_stdout(self):
        """
        MoviePy 2.1.x 的 FFMPEG_VideoReader 会直接向 stdout 打印 metadata
        和 ffmpeg 命令。项目服务层应屏蔽这类依赖库噪声，避免用户把
        `audio_found: False` 误判为最终视频没有音频。
        """
        # 测试只关心服务层是否屏蔽 MoviePy 的读取噪声，不应长期保存一份由 PNG
        # 编码而来的二进制 MP4 fixture。运行时生成短视频既能保持测试独立，也能
        # 避免 fixture 因不同编码参数产生帧间闪烁后被误用于视觉效果验证。
        image_path = os.path.join(resources_dir, "1.png")
        with tempfile.TemporaryDirectory() as temp_dir:
            video_path = os.path.join(temp_dir, "image-fixture.mp4")
            source_clip = ImageClip(image_path).with_duration(0.2)
            try:
                source_clip.write_videofile(
                    video_path,
                    codec="libx264",
                    fps=5,
                    audio=False,
                    logger=None,
                )
            finally:
                source_clip.close()

            stdout = StringIO()
            with redirect_stdout(stdout):
                clip = vd._open_video_clip_quietly(video_path)

            try:
                self.assertEqual(stdout.getvalue(), "")
                self.assertIsNone(clip.audio)
                self.assertGreater(clip.duration, 0)
            finally:
                vd.close_clip(clip)

    def test_combine_videos_closes_audio_clip_when_duration_read_fails(self):
        """
        `combine_videos()` 只需要读取旁白音频时长。即使读取 duration
        时发生异常，也必须关闭 AudioFileClip，避免文件句柄泄漏。
        """

        class _FakeAudioReader:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class _BrokenAudioClip:
            def __init__(self):
                self.reader = _FakeAudioReader()

            @property
            def duration(self):
                raise RuntimeError("failed to read duration")

        fake_audio_clip = _BrokenAudioClip()

        with patch.object(vd, "AudioFileClip", return_value=fake_audio_clip):
            with self.assertRaises(RuntimeError):
                vd.combine_videos(
                    combined_video_path="/tmp/unused-combined.mp4",
                    video_paths=[],
                    audio_file="/tmp/unused-audio.mp3",
                )

        self.assertTrue(fake_audio_clip.reader.closed)

    def test_combine_videos_handles_none_transition_mode(self):
        """
        Ensure `combine_videos` safely handles
        `video_transition_mode=None`.
        """
        class _FakeAudioClip:
            @property
            def duration(self):
                return 10.0

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as temp_dir:
            combined_video_path = os.path.join(temp_dir, "combined.mp4")
            audio_file = os.path.join(temp_dir, "audio.mp3")

            with patch.object(vd, "AudioFileClip", return_value=_FakeAudioClip()):
                # Use empty video_paths to avoid heavy video processing while
                # still exercising transition mode normalization logic.
                result_path, clip_records = vd.combine_videos(
                    combined_video_path=combined_video_path,
                    video_paths=[],
                    audio_file=audio_file,
                    video_transition_mode=None,
                )
                self.assertEqual(result_path, combined_video_path)
                self.assertEqual(clip_records, [])

    def _capture_source_ranges_for_clip_speed(
        self,
        *,
        source_duration,
        audio_duration,
        clip_speed,
        max_clip_duration=3,
        pacing_rng=None,
    ):
        """使用轻量假视频记录 combine_videos 实际读取的源时间范围。"""

        source_ranges = []
        written_durations = []

        class _FakeAudioClip:
            duration = audio_duration

            def close(self):
                pass

        class _FakeVideoClip:
            def __init__(self, duration, records_source_range=False):
                self.duration = duration
                self.size = (1080, 1920)
                self.w = 1080
                self.h = 1920
                self.records_source_range = records_source_range

            def subclipped(self, start_time, end_time):
                # 只记录直接从源文件读取的范围。变速后的安全裁剪也会调用
                # subclipped，但它不代表新的源时间段，不能混入断层判断。
                if self.records_source_range:
                    source_ranges.append((start_time, end_time))
                return _FakeVideoClip(end_time - start_time)

            def with_speed_scaled(self, factor):
                return _FakeVideoClip(self.duration / factor)

            def close(self):
                pass

        def _open_fake_video_clip(_video_path):
            return _FakeVideoClip(source_duration, records_source_range=True)

        def _capture_written_clip(clip, *_args, **_kwargs):
            written_durations.append(clip.duration)

        patches = [
            patch.object(vd, "AudioFileClip", return_value=_FakeAudioClip()),
            patch.object(
                vd,
                "_open_video_clip_quietly",
                side_effect=_open_fake_video_clip,
            ),
            patch.object(
                vd,
                "_write_videofile_with_codec_fallback",
                side_effect=_capture_written_clip,
            ),
            # random 模式默认会打乱同一源视频的切片。这里保持生成顺序，
            # 才能精确验证相邻源时间段是否连续。
            patch.object(
                vd,
                "_prioritize_unique_source_clips",
                side_effect=lambda subclipped_items, concat_mode: subclipped_items,
            ),
            patch.object(vd, "concat_video_clips_with_ffmpeg"),
            patch.object(vd, "delete_files"),
        ]
        # Pacing variation (Phase 7) randomizes each segment's length — orthogonal to what most
        # callers of this helper verify (exact speed-scaling math), so pin it to a no-op (return
        # the average unchanged) by default rather than asserting against a random draw. Callers
        # that want to exercise the variation itself pass a seeded local random.Random — never
        # global random.seed(), which would leak into unrelated tests running in this process.
        if pacing_rng is None:
            patches.append(
                patch.object(
                    vd.ffmpeg_filters,
                    "pick_clip_hold_duration",
                    side_effect=lambda average, *_args, **_kwargs: average,
                )
            )
        else:
            # Replicates pick_clip_hold_duration's own math directly (rather than delegating to
            # the real function) — patch.object mutates the attribute on the shared module
            # object, so calling through vd.ffmpeg_filters (or any other reference to the same
            # module) from inside this side_effect would recurse into the mock itself.
            patches.append(
                patch.object(
                    vd.ffmpeg_filters,
                    "pick_clip_hold_duration",
                    side_effect=lambda average, *_args, **_kwargs: max(
                        average * pacing_rng.uniform(0.7, 1.3),
                        vd.ffmpeg_filters._MIN_CLIP_HOLD_SECONDS,
                    ),
                )
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            combined_video_path = os.path.join(temp_dir, "combined.mp4")
            with ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                vd.combine_videos(
                    combined_video_path=combined_video_path,
                    video_paths=["clip.mp4"],
                    audio_file="audio.mp3",
                    video_concat_mode=vd.VideoConcatMode.random,
                    max_clip_duration=max_clip_duration,
                    clip_speed=clip_speed,
                    # This helper's fake clip only stubs subclipped/with_speed_scaled/close —
                    # camera motion (Phase 3) and color normalization (Phase 4) are orthogonal
                    # to what it verifies (source-range/speed math), so keep both off rather
                    # than widening the fake's surface.
                    motion_enabled=False,
                    color_grade_enabled=False,
                )

        return source_ranges, written_durations

    def test_combine_videos_slow_speed_keeps_source_timeline_continuous(self):
        """0.5 倍慢放应连续读取 1.5 秒源片段，不能跳过中间画面。"""

        source_ranges, written_durations = self._capture_source_ranges_for_clip_speed(
            source_duration=4.0,
            audio_duration=5.9,
            clip_speed=0.5,
        )

        self.assertEqual(source_ranges, [(0, 1.5), (1.5, 3.0)])
        self.assertEqual(written_durations, [3.0, 3.0])

    def test_combine_videos_fast_speed_reads_enough_source_content(self):
        """2 倍快放应读取 6 秒源画面，使最终片段仍保持 3 秒。"""

        source_ranges, written_durations = self._capture_source_ranges_for_clip_speed(
            source_duration=8.0,
            audio_duration=2.9,
            clip_speed=2.0,
        )

        self.assertEqual(source_ranges, [(0, 6.0)])
        self.assertEqual(written_durations, [3.0])

    def test_combine_videos_varies_clip_hold_durations_around_the_configured_average(self):
        """video-quality roadmap Phase 7: without pinning pick_clip_hold_duration to a no-op
        (unlike the speed-math tests above), a long enough source should get chunked into
        segments of varying length — not the old "every cut is exactly N seconds" behavior —
        while staying contiguous (no skipped or overlapping source frames). Uses a local seeded
        random.Random rather than global random.seed(), which would leak into unrelated tests
        sharing this process."""
        source_ranges, _written_durations = self._capture_source_ranges_for_clip_speed(
            source_duration=30.0,
            audio_duration=25.0,
            clip_speed=1.0,
            max_clip_duration=3,
            pacing_rng=random.Random(1234),
        )

        self.assertGreater(len(source_ranges), 3)
        for (_, prev_end), (next_start, _) in zip(source_ranges, source_ranges[1:]):
            self.assertEqual(prev_end, next_start)

        segment_lengths = {round(end - start, 6) for start, end in source_ranges[:-1]}
        self.assertGreater(
            len(segment_lengths), 1,
            "expected varied segment lengths, got the same duration every time",
        )
        for start, end in source_ranges[:-1]:
            length = end - start
            self.assertGreaterEqual(length, 3.0 * 0.7 - 1e-6)
            self.assertLessEqual(length, 3.0 * 1.3 + 1e-6)

    def test_combine_videos_keeps_small_duration_safety_margin(self):
        """
        音频和素材累计时长刚好相等时，仍应继续追加一个短片段作为安全余量。

        FFmpeg 按帧率拼接后可能让最终视频比理论时长短几十毫秒。如果这里
        在 10.0s == 10.0s 时立即停止，成片末尾就可能出现音频还在播放但
        视频素材已经结束的边界问题。
        """

        class _FakeAudioClip:
            duration = 10.0

            def close(self):
                pass

        class _FakeVideoClip:
            def __init__(self, duration):
                self.duration = duration
                self.size = (1080, 1920)
                self.w = 1080
                self.h = 1920

            def subclipped(self, start_time, end_time):
                return _FakeVideoClip(end_time - start_time)

        video_durations = {
            "clip-1.mp4": 3.0,
            "clip-2.mp4": 4.0,
            "clip-3.mp4": 3.0,
            "clip-4.mp4": 2.0,
        }

        def _open_fake_video_clip(video_path):
            return _FakeVideoClip(video_durations[video_path])

        with tempfile.TemporaryDirectory() as temp_dir:
            combined_video_path = os.path.join(temp_dir, "combined.mp4")

            with patch.object(vd, "AudioFileClip", return_value=_FakeAudioClip()):
                with patch.object(
                    vd, "_open_video_clip_quietly", side_effect=_open_fake_video_clip
                ):
                    with patch.object(
                        vd, "_write_videofile_with_codec_fallback"
                    ) as write_mock:
                        with patch.object(vd, "concat_video_clips_with_ffmpeg") as concat_mock:
                            with patch.object(vd, "delete_files"):
                                result_path, clip_records = vd.combine_videos(
                                    combined_video_path=combined_video_path,
                                    video_paths=list(video_durations.keys()),
                                    audio_file=os.path.join(temp_dir, "audio.mp3"),
                                    video_aspect=vd.VideoAspect.portrait,
                                    video_concat_mode=vd.VideoConcatMode.sequential,
                                    video_transition_mode=None,
                                    max_clip_duration=10,
                                    # This fake clip only stubs subclipped() — camera motion
                                    # (Phase 3) and color normalization (Phase 4) are orthogonal
                                    # to what this test verifies (the safety-margin clip count),
                                    # so keep both off.
                                    motion_enabled=False,
                                    color_grade_enabled=False,
                                )

        self.assertEqual(result_path, combined_video_path)
        self.assertEqual(write_mock.call_count, 4)
        self.assertEqual(len(clip_records), 4)
        self.assertEqual(concat_mock.call_args.kwargs["max_duration"], 10.0)

    def test_concat_video_clips_limits_output_to_audio_duration(self):
        """最终拼接时应裁到音频时长，避免安全余量带来明显静音尾巴。"""

        def fake_run(command, capture_output, text, check):
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            clip_file = os.path.join(temp_dir, "clip.mp4")
            output_file = os.path.join(temp_dir, "combined.mp4")
            Path(clip_file).write_bytes(b"fake")

            with patch.object(vd.subprocess, "run", side_effect=fake_run) as run:
                vd.concat_video_clips_with_ffmpeg(
                    clip_files=[clip_file],
                    output_file=output_file,
                    threads=1,
                    output_dir=temp_dir,
                    max_duration=10.0,
                )

        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-t") + 1], "10.000")
        self.assertLess(command.index("-t"), command.index(output_file))

    def test_prioritize_unique_source_clips_uses_each_source_before_reuse(self):
        """
        随机模式下，一个长素材会被拆成多个片段。调度层应先让每个源素材
        至少出现一次，再使用同一源素材的其他切片，降低用户感知到的重复。
        """
        clips = [
            vd.SubClippedVideoClip("a.mp4", 0, 4, source_file_path="a.mp4"),
            vd.SubClippedVideoClip("a.mp4", 4, 8, source_file_path="a.mp4"),
            vd.SubClippedVideoClip("b.mp4", 0, 4, source_file_path="b.mp4"),
            vd.SubClippedVideoClip("b.mp4", 4, 8, source_file_path="b.mp4"),
            vd.SubClippedVideoClip("c.mp4", 0, 4, source_file_path="c.mp4"),
        ]

        ordered_clips = vd._prioritize_unique_source_clips(
            subclipped_items=clips,
            concat_mode=vd.VideoConcatMode.random,
        )

        self.assertCountEqual(ordered_clips, clips)
        first_round_sources = [clip.source_file_path for clip in ordered_clips[:3]]
        self.assertCountEqual(first_round_sources, ["a.mp4", "b.mp4", "c.mp4"])

    def test_prioritize_unique_source_clips_keeps_sequential_order(self):
        """
        顺序模式本身只取每个素材的首段，不应被随机调度逻辑改变顺序。
        """
        clips = [
            vd.SubClippedVideoClip("a.mp4", 0, 4, source_file_path="a.mp4"),
            vd.SubClippedVideoClip("b.mp4", 0, 4, source_file_path="b.mp4"),
            vd.SubClippedVideoClip("c.mp4", 0, 4, source_file_path="c.mp4"),
        ]

        ordered_clips = vd._prioritize_unique_source_clips(
            subclipped_items=clips,
            concat_mode=vd.VideoConcatMode.sequential,
        )

        self.assertEqual(ordered_clips, clips)

    def test_prioritize_unique_source_clips_prefers_long_primary_clip(self):
        """
        同一个源素材的最后一个切片可能短于目标片段时长。首轮去重时应优先
        选择较长片段，否则会因为累计时长不足而提前复用素材。
        """
        short_tail = vd.SubClippedVideoClip(
            "a.mp4", 6, 6.5, source_file_path="a.mp4"
        )
        full_clip = vd.SubClippedVideoClip(
            "a.mp4", 0, 3, source_file_path="a.mp4"
        )
        other_source = vd.SubClippedVideoClip(
            "b.mp4", 0, 3, source_file_path="b.mp4"
        )

        ordered_clips = vd._prioritize_unique_source_clips(
            subclipped_items=[short_tail, full_clip, other_source],
            concat_mode=vd.VideoConcatMode.random,
        )

        first_a_clip = next(
            clip for clip in ordered_clips if clip.source_file_path == "a.mp4"
        )
        self.assertEqual(first_a_clip, full_clip)
    
    def test_wrap_text(self):
        """test text wrapping function (this fork only ships Arabic/English fonts)"""
        try:
            font_path = os.path.join(utils.font_dir(), "tahoma.ttf")
            if not os.path.exists(font_path):
                self.fail(f"font file not found: {font_path}")

            # test english text wrapping
            test_text_en = "This is a test text for wrapping long sentences in english language"

            wrapped_text_en, text_height_en = vd.wrap_text(
                text=test_text_en,
                max_width=300,
                font=font_path,
                fontsize=30
            )
            print(wrapped_text_en, text_height_en)
            # verify text is wrapped
            self.assertIn("\n", wrapped_text_en)

            # test arabic text wrapping
            test_text_ar = "هذا نص تجريبي لاختبار التفاف الجمل الطويلة باللغة العربية ضمن العرض المتاح"
            wrapped_text_ar, text_height_ar = vd.wrap_text(
                text=test_text_ar,
                max_width=300,
                font=font_path,
                fontsize=30
            )
            print(wrapped_text_ar, text_height_ar)
            # verify arabic text is wrapped
            self.assertIn("\n", wrapped_text_ar)
        except Exception as e:
            self.fail(f"test wrap_text failed: {str(e)}")

    def test_wrap_text_uses_stable_line_metrics_for_all_bundled_fonts(self):
        """
        字幕高度必须来自字体自身的 ascent/descent，而不能取决于当前文字。

        不含 g/j/p/q/y 的拉丁文本只有大写字母和 x-height，Pillow 的字形
        bbox 会比字体真实行高短很多；多行时误差累积，最终会裁掉最后一行。
        这里遍历全部内置字体，并同时覆盖含下伸部与不含下伸部的英文文本，
        防止以后重新引入“按当前字形墨迹计算行高”的实现。
        """
        font_size = 60
        max_width = 360
        text_cases = {
            "without_descenders": "A man survived the Hiroshima atomic bomb blast",
            "with_descenders": "Typing quickly brings joyful progress",
        }
        font_paths = sorted(
            path
            for path in Path(utils.font_dir()).iterdir()
            if path.suffix.lower() in {".ttf", ".ttc"}
        )

        self.assertTrue(font_paths, "expected bundled subtitle fonts")
        for font_path in font_paths:
            font = vd.ImageFont.truetype(str(font_path), font_size)
            expected_line_height = sum(font.getmetrics())
            for case_name, text in text_cases.items():
                with self.subTest(font=font_path.name, case=case_name):
                    wrapped_text, text_height = vd.wrap_text(
                        text=text,
                        max_width=max_width,
                        font=str(font_path),
                        fontsize=font_size,
                    )
                    line_count = wrapped_text.count("\n") + 1

                    self.assertGreater(line_count, 1)
                    self.assertEqual(
                        text_height,
                        line_count * expected_line_height,
                    )

    def test_wrap_text_counts_existing_subtitle_line_breaks(self):
        """
        SRT 文本可能已经包含人工换行；即使每行都不需要再次折行，高度也必须
        按最终两行计算。否则宽画面上的短句会绕过自动换行分支并再次裁掉末行。
        """
        font_size = 60
        font_path = os.path.join(utils.font_dir(), "MicrosoftYaHeiBold.ttc")
        if not os.path.isfile(font_path):
            # This fork ships only resource/fonts/tahoma(.bd).ttf for Arabic
            # narration and deliberately drops the large CJK font files upstream
            # ships (dozens to 50+MB each).
            self.skipTest("font not bundled in this fork: MicrosoftYaHeiBold.ttc")
        text = "SAFE TEXT\nMORE SAFE"
        font = vd.ImageFont.truetype(font_path, font_size)

        wrapped_text, text_height = vd.wrap_text(
            text=text,
            max_width=972,
            font=font_path,
            fontsize=font_size,
        )

        self.assertEqual(wrapped_text, text)
        self.assertEqual(text_height, 2 * sum(font.getmetrics()))

    def test_small_subtitle_with_thick_stroke_keeps_a_bottom_margin(self):
        """
        小字号配粗描边是最容易重新触底的比例边界。遍历全部内置字体并读取
        MoviePy 的真实 mask，确保额外高度至少容纳向上下扩张的完整描边。
        """
        font_size = 24
        stroke_width = 6
        max_width = 240
        text = "A man survived the Hiroshima atomic bomb blast"
        font_paths = sorted(
            path
            for path in Path(utils.font_dir()).iterdir()
            if path.suffix.lower() in {".ttf", ".ttc"}
        )

        for font_path in font_paths:
            with self.subTest(font=font_path.name):
                wrapped_text, text_height = vd.wrap_text(
                    text=text,
                    max_width=max_width,
                    font=str(font_path),
                    fontsize=font_size,
                )
                line_count = wrapped_text.count("\n") + 1
                interline = int(font_size * 0.25)
                vertical_padding = int(font_size * 0.35)
                stroke_padding = stroke_width * 2 * line_count
                clip_height = int(
                    text_height
                    + vertical_padding
                    + interline * line_count
                    + stroke_padding
                )
                text_clip = vd.TextClip(
                    text=wrapped_text,
                    font=str(font_path),
                    font_size=font_size,
                    color="#FFFFFF",
                    stroke_color="#000000",
                    stroke_width=stroke_width,
                    interline=interline,
                    size=(max_width, clip_height),
                    text_align="center",
                )
                try:
                    mask = text_clip.mask.get_frame(0)
                    visible_rows, _ = vd.np.where(mask > 0.01)

                    self.assertGreater(len(visible_rows), 0)
                    self.assertLess(int(visible_rows.max()), clip_height - 1)
                finally:
                    text_clip.close()

    def test_multilingual_textclip_last_line_keeps_a_visible_bottom_margin(self):
        """
        使用 MoviePy 真实绘制多语种字幕，确保最后一行没有贴到画布底边。

        仅检查 wrap_text() 返回值会漏掉 Pillow/MoviePy 在 baseline、描边和
        行间距上的组合差异，因此这里直接读取 TextClip 的透明 mask。覆盖文本
        均由对应内置字体完整支持，包括英文、越南语、泰语、简繁中文、俄语
        和希腊语；只要可见像素触及最后一行，就说明仍存在静默裁切风险。
        """
        font_size = 60
        max_width = 360
        interline = int(font_size * 0.25)
        vertical_padding = int(font_size * 0.35)
        stroke_width = 2
        cases = (
            (
                "english_without_descenders",
                "BeVietnamPro-Bold.ttf",
                "A man survived the Hiroshima atomic bomb blast",
            ),
            (
                "vietnamese",
                "BeVietnamPro-Medium.ttf",
                "Tôi vẫn luôn tin vào một tương lai tươi sáng",
            ),
            (
                "thai",
                "Charm-Regular.ttf",
                "นี่คือข้อความสำหรับตรวจสอบบรรทัดสุดท้ายของคำบรรยาย",
            ),
            (
                "simplified_chinese",
                "MicrosoftYaHeiBold.ttc",
                "这是一个用于检查字幕最后一行是否完整显示的测试句子",
            ),
            (
                "traditional_chinese",
                "STHeitiMedium.ttc",
                "這是一個用於檢查字幕最後一行是否完整顯示的測試句子",
            ),
            (
                "cyrillic",
                "MicrosoftYaHeiNormal.ttc",
                "Это текст для проверки последней строки субтитров",
            ),
            (
                "greek",
                "STHeitiLight.ttc",
                "Αυτό είναι κείμενο για τον έλεγχο της τελευταίας γραμμής",
            ),
        )

        for language, font_name, text in cases:
            font_path = os.path.join(utils.font_dir(), font_name)
            with self.subTest(language=language, font=font_name):
                if not os.path.isfile(font_path):
                    # This fork ships only resource/fonts/tahoma(.bd).ttf for Arabic
                    # narration and deliberately drops the large multilingual/CJK
                    # font files upstream ships (dozens to 50+MB each). Skip rather
                    # than reintroduce that binary bloat just to cover scripts this
                    # fork doesn't render.
                    self.skipTest(f"font not bundled in this fork: {font_name}")
                self.assertTrue(vd.subtitle_font_supports_text(font_path, text))
                wrapped_text, text_height = vd.wrap_text(
                    text=text,
                    max_width=max_width,
                    font=font_path,
                    fontsize=font_size,
                )
                line_count = wrapped_text.count("\n") + 1
                stroke_padding = stroke_width * 2 * line_count
                clip_height = int(
                    text_height
                    + vertical_padding
                    + interline * line_count
                    + stroke_padding
                )
                text_clip = vd.TextClip(
                    text=wrapped_text,
                    font=font_path,
                    font_size=font_size,
                    color="#FFFFFF",
                    stroke_color="#000000",
                    stroke_width=stroke_width,
                    interline=interline,
                    size=(max_width, clip_height),
                    text_align="center",
                )
                try:
                    mask = text_clip.mask.get_frame(0)
                    visible_rows, _ = vd.np.where(mask > 0.01)

                    self.assertGreater(line_count, 1)
                    self.assertGreater(len(visible_rows), 0)
                    self.assertLess(int(visible_rows.max()), clip_height - 1)
                finally:
                    text_clip.close()

    def test_rounded_subtitle_background_clip_has_transparent_corners(self):
        """
        圆角字幕背景只在用户显式开启时使用。这里直接验证生成的 RGBA
        背景具备透明圆角和半透明中心，避免后续改动把圆角效果退化成实心矩形。
        """
        clip = vd._rounded_subtitle_background_clip(
            width=120,
            height=48,
            color="#123456",
            alpha=140,
            radius=16,
        )
        try:
            frame = clip.get_frame(0)
            mask = clip.mask.get_frame(0)

            self.assertEqual(frame.shape[0:2], (48, 120))
            self.assertEqual(tuple(frame[24, 60]), (18, 52, 86))
            self.assertEqual(mask[0, 0], 0)
            self.assertGreater(mask[24, 60], 0.5)
            self.assertLess(mask[24, 60], 0.6)
        finally:
            clip.close()

    def test_get_temp_audio_dir_returns_system_temp_on_windows(self):
        with patch("sys.platform", "win32"):
            result = vd._get_temp_audio_dir("/some/output/dir")
            self.assertEqual(result, tempfile.gettempdir())

    def test_get_temp_audio_dir_returns_output_dir_on_non_windows(self):
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform):
                with patch("sys.platform", platform):
                    result = vd._get_temp_audio_dir("/some/output/dir")
                    self.assertEqual(result, "/some/output/dir")


class TestRecombineClips(unittest.TestCase):
    """recombine_clips() — the post-generation Edit feature's re-assembly path (see the
    approved plan, Part 2§B). Reuses concat_video_clips_with_ffmpeg + generate_video verbatim;
    these tests exercise it with real short ffmpeg-generated clips/audio rather than mocks,
    since its whole job is gluing two already-well-tested functions together correctly."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        ffmpeg = utils.get_ffmpeg_binary()
        import subprocess

        self.clip1 = os.path.join(self.tmp_dir, "clip-001.mp4")
        self.clip2 = os.path.join(self.tmp_dir, "clip-002.mp4")
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=red:s=1080x1920:d=2", self.clip1],
            check=True, capture_output=True,
        )
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=blue:s=1080x1920:d=2", self.clip2],
            check=True, capture_output=True,
        )
        self.audio = os.path.join(self.tmp_dir, "audio.mp3")
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=4", self.audio],
            check=True, capture_output=True,
        )
        self.subtitle = os.path.join(self.tmp_dir, "subtitle.srt")
        with open(self.subtitle, "w", encoding="utf-8") as f:
            f.write(
                "1\n00:00:00,000 --> 00:00:02,000\nHello\n\n"
                "2\n00:00:02,000 --> 00:00:04,000\nWorld\n"
            )
        self.params = vd.VideoParams(
            video_subject="x", video_script="x", subtitle_enabled=True, video_aspect="9:16",
        )

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_recombine_clips_writes_to_exports_with_version_in_filename(self):
        combined_path, export_path = vd.recombine_clips(
            clip_file_paths=[self.clip1, self.clip2],
            audio_file=self.audio,
            subtitle_path=self.subtitle,
            output_dir=self.tmp_dir,
            params=self.params,
            export_version=3,
        )

        self.assertTrue(os.path.exists(export_path))
        self.assertEqual(os.path.basename(export_path), "final_v3.mp4")
        self.assertEqual(os.path.basename(os.path.dirname(export_path)), "exports")
        # The pre-subtitle combined video must also be persisted (not a scratch temp file) —
        # a later subtitle-only fix needs it to re-burn from without re-running concat.
        self.assertTrue(os.path.exists(combined_path))
        self.assertEqual(os.path.basename(combined_path), "combined_v3.mp4")
        self.assertEqual(os.path.basename(os.path.dirname(combined_path)), "exports")

    def test_recombine_clips_produces_a_playable_video_matching_clip_durations(self):
        from moviepy import VideoFileClip

        _combined_path, export_path = vd.recombine_clips(
            clip_file_paths=[self.clip1, self.clip2],
            audio_file=self.audio,
            subtitle_path=self.subtitle,
            output_dir=self.tmp_dir,
            params=self.params,
            export_version=1,
        )

        clip = VideoFileClip(export_path)
        try:
            # Two 2s clips concatenated, muxed against 4s of audio.
            self.assertAlmostEqual(clip.duration, 4.0, delta=0.5)
        finally:
            vd.close_clip(clip)

    def test_recombine_clips_does_not_touch_the_original_final_video(self):
        # The original generation's own final-1.mp4 must stay exactly where the rest of the
        # WebUI (task state, download buttons) already expects it — only edit-produced
        # revisions live under exports/.
        original_final = os.path.join(self.tmp_dir, "final-1.mp4")
        with open(original_final, "wb") as f:
            f.write(b"original video bytes - must survive untouched")

        vd.recombine_clips(
            clip_file_paths=[self.clip1, self.clip2],
            audio_file=self.audio,
            subtitle_path=self.subtitle,
            output_dir=self.tmp_dir,
            params=self.params,
            export_version=2,
        )

        with open(original_final, "rb") as f:
            self.assertEqual(f.read(), b"original video bytes - must survive untouched")

    def test_recombine_clips_does_not_leave_stray_files_in_output_dir_root(self):
        # Both outputs belong under exports/ — neither should leak into output_dir's root
        # (where the original generation's own final-N.mp4/combined-N.mp4 already live).
        before = set(os.listdir(self.tmp_dir))

        vd.recombine_clips(
            clip_file_paths=[self.clip1, self.clip2],
            audio_file=self.audio,
            subtitle_path=self.subtitle,
            output_dir=self.tmp_dir,
            params=self.params,
            export_version=1,
        )

        after = set(os.listdir(self.tmp_dir))
        self.assertEqual(after - before, {"exports"})

        exports_dir = os.path.join(self.tmp_dir, "exports")
        exported_files = sorted(os.listdir(exports_dir))
        self.assertEqual(exported_files, ["combined_v1.mp4", "final_v1.mp4"])


class TestGeneratePreviewVideo(unittest.TestCase):
    """generate_preview_video() — video-quality roadmap Phase 12. Reuses combine_videos +
    generate_video verbatim (both already well-tested), so these tests exercise it with real
    short ffmpeg-generated clips/audio, matching TestRecombineClips's convention, rather than
    mocking the two functions being glued together."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        ffmpeg = utils.get_ffmpeg_binary()
        self.clip1 = os.path.join(self.tmp_dir, "clip-001.mp4")
        self.clip2 = os.path.join(self.tmp_dir, "clip-002.mp4")
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=red:s=640x360:d=8", self.clip1],
            check=True, capture_output=True,
        )
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=blue:s=640x360:d=8", self.clip2],
            check=True, capture_output=True,
        )
        self.audio = os.path.join(self.tmp_dir, "audio.mp3")
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=30", self.audio],
            check=True, capture_output=True,
        )
        self.params = vd.VideoParams(video_subject="x", video_aspect="9:16")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_produces_a_short_preview_at_the_configured_aspect(self):
        result = vd.generate_preview_video(
            video_paths=[self.clip1, self.clip2],
            audio_file=self.audio,
            output_dir=self.tmp_dir,
            params=self.params,
        )
        self.assertIsNotNone(result)
        self.assertTrue(os.path.exists(result))

        clip = VideoFileClip(result)
        try:
            self.assertAlmostEqual(
                clip.duration, vd.DEFAULT_PREVIEW_DURATION_SECONDS, delta=1.0
            )
            self.assertEqual(clip.size, [1080, 1920])
        finally:
            vd.close_clip(clip)

    def test_respects_a_custom_preview_duration(self):
        result = vd.generate_preview_video(
            video_paths=[self.clip1, self.clip2],
            audio_file=self.audio,
            output_dir=self.tmp_dir,
            params=self.params,
            preview_duration=5.0,
        )
        clip = VideoFileClip(result)
        try:
            self.assertAlmostEqual(clip.duration, 5.0, delta=1.0)
        finally:
            vd.close_clip(clip)

    def test_leaves_no_stray_intermediate_files(self):
        vd.generate_preview_video(
            video_paths=[self.clip1, self.clip2],
            audio_file=self.audio,
            output_dir=self.tmp_dir,
            params=self.params,
        )
        leftovers = [f for f in os.listdir(self.tmp_dir) if f.startswith(".preview")]
        self.assertEqual(leftovers, [])

    def test_returns_none_for_empty_video_paths(self):
        result = vd.generate_preview_video(
            video_paths=[],
            audio_file=self.audio,
            output_dir=self.tmp_dir,
            params=self.params,
        )
        self.assertIsNone(result)

    def test_returns_none_and_does_not_raise_on_missing_audio_file(self):
        result = vd.generate_preview_video(
            video_paths=[self.clip1],
            audio_file=os.path.join(self.tmp_dir, "does-not-exist.mp3"),
            output_dir=self.tmp_dir,
            params=self.params,
        )
        self.assertIsNone(result)
        leftovers = [f for f in os.listdir(self.tmp_dir) if f.startswith(".preview")]
        self.assertEqual(leftovers, [])


class TestMaterialResolutionTolerance(unittest.TestCase):
    def test_accepts_material_at_the_nominal_minimum(self):
        self.assertTrue(vd.is_material_resolution_acceptable(480, 480))

    def test_accepts_whatsapp_recompressed_portrait_clip(self):
        # WhatsApp delivers 9:16 clips as 478x850, two pixels under the
        # nominal 480 minimum. Rejecting them fails the whole task.
        self.assertTrue(vd.is_material_resolution_acceptable(478, 850))

    def test_accepts_material_exactly_at_the_tolerance_bound(self):
        bound = vd._MIN_MATERIAL_DIMENSION - vd._MIN_DIMENSION_TOLERANCE
        self.assertTrue(vd.is_material_resolution_acceptable(bound, bound))

    def test_rejects_material_just_below_the_tolerance_bound(self):
        bound = vd._MIN_MATERIAL_DIMENSION - vd._MIN_DIMENSION_TOLERANCE
        self.assertFalse(vd.is_material_resolution_acceptable(bound - 1, 850))
        self.assertFalse(vd.is_material_resolution_acceptable(850, bound - 1))

    def test_rejects_genuinely_low_resolution_material(self):
        self.assertFalse(vd.is_material_resolution_acceptable(320, 240))


class TestCoverResizeDimensions(unittest.TestCase):
    """_cover_resize_dimensions() — the "fill the frame, crop the overflow" sizing used by
    _prepare_clip_for_slot instead of the old "fit inside, pad with black bars" behavior (video
    quality roadmap Phase 2). The property that matters: the result must always cover the
    target on both axes, never leave room that would need padding."""

    def _assert_covers(self, clip_w, clip_h, target_w, target_h):
        new_w, new_h = vd._cover_resize_dimensions(clip_w, clip_h, target_w, target_h)
        self.assertGreaterEqual(new_w, target_w)
        self.assertGreaterEqual(new_h, target_h)
        return new_w, new_h

    def test_landscape_clip_into_portrait_target_covers_both_axes(self):
        # A 16:9 clip (e.g. 1920x1080) dropped into a 9:16 target (1080x1920) — the classic
        # case that used to produce huge black bars top and bottom under "contain".
        new_w, new_h = self._assert_covers(1920, 1080, 1080, 1920)
        # Covering a portrait target with a landscape source means scaling by height and
        # letting width overflow far past the target — not the old contain behavior (which
        # would have scaled by width down to 1080x607).
        self.assertGreater(new_w, 1080)
        self.assertEqual(new_h, 1920)

    def test_portrait_clip_into_landscape_target_covers_both_axes(self):
        new_w, new_h = self._assert_covers(1080, 1920, 1920, 1080)
        self.assertEqual(new_w, 1920)
        self.assertGreater(new_h, 1080)

    def test_matching_aspect_ratio_scales_exactly_to_target(self):
        new_w, new_h = self._assert_covers(1280, 720, 1920, 1080)
        self.assertEqual((new_w, new_h), (1920, 1080))

    def test_slightly_off_aspect_ratio_still_covers(self):
        # WhatsApp-recompressed near-9:16 footage (478x850) is a real case this pipeline
        # already special-cases elsewhere (see TestMaterialResolutionTolerance above) — cover
        # sizing must handle a near-but-not-exact aspect ratio without underfilling either axis.
        self._assert_covers(478, 850, 1080, 1920)


class TestPrepareClipForSlotQualityPreset(unittest.TestCase):
    """_prepare_clip_for_slot()'s quality_preset wiring — video-quality roadmap Phase 6/11.
    Runs the real subclip/resize/motion/color pipeline against a real generated source clip
    (matching TestDuckBgmClip/TestApplyAudioMastering's convention), but patches only the final
    write so this stays a fast, deterministic unit test rather than a real encode."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        ffmpeg = utils.get_ffmpeg_binary()
        self.src = os.path.join(self.tmp_dir, "src.mp4")
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=red:s=320x240:d=2", self.src],
            check=True, capture_output=True,
        )
        self.item = vd.SubClippedVideoClip(
            file_path=self.src, start_time=0, end_time=2,
            width=320, height=240, source_file_path=self.src,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_passes_the_requested_quality_preset_encode_args_to_the_writer(self):
        out = os.path.join(self.tmp_dir, "out.mp4")
        with patch.object(vd, "_write_videofile_with_codec_fallback") as writer:
            vd._prepare_clip_for_slot(
                self.item, 320, 240, 1.0, 5, out,
                motion_enabled=False, color_grade_enabled=False,
                quality_preset="Professional",
            )
        self.assertEqual(writer.call_args.kwargs["preset"], "slow")
        self.assertEqual(writer.call_args.kwargs["ffmpeg_params"], ["-crf", "19"])

    def test_defaults_to_balanced_quality_when_unspecified(self):
        out = os.path.join(self.tmp_dir, "out.mp4")
        with patch.object(vd, "_write_videofile_with_codec_fallback") as writer:
            vd._prepare_clip_for_slot(
                self.item, 320, 240, 1.0, 5, out,
                motion_enabled=False, color_grade_enabled=False,
            )
        self.assertEqual(writer.call_args.kwargs["preset"], "medium")
        self.assertEqual(writer.call_args.kwargs["ffmpeg_params"], ["-crf", "23"])


class TestRenderCacheEndToEnd(unittest.TestCase):
    """video-quality roadmap Release 4, Phase 17 — a real round trip: _prepare_clip_for_slot
    genuinely encodes a source clip once, render_cache stores it, and a second lookup with the
    same inputs returns a byte-identical file without encoding again. Real ffmpeg throughout
    (no mocked writer), matching TestPrepareClipForSlotQualityPreset/TestDuckBgmClip's
    convention for functions whose whole job is producing real media."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        ffmpeg = utils.get_ffmpeg_binary()
        self.src = os.path.join(self.tmp_dir, "src.mp4")
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=2", self.src],
            check=True, capture_output=True,
        )
        self.item = vd.SubClippedVideoClip(
            file_path=self.src, start_time=0, end_time=2,
            width=320, height=240, source_file_path=self.src,
        )
        self.cache_dir = os.path.join(self.tmp_dir, "cache_render")
        self.storage_patch = patch.object(
            render_cache.utils, "storage_dir", return_value=self.cache_dir
        )
        self.storage_patch.start()

    def tearDown(self):
        self.storage_patch.stop()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _cache_key(self):
        return render_cache.compute_cache_key(
            source_file_path=self.item.source_file_path,
            start_time=self.item.start_time,
            end_time=self.item.end_time,
            video_width=320,
            video_height=240,
            normalized_clip_speed=1.0,
            max_clip_duration=5,
            cartoon_style=None,
            motion_enabled=False,
            color_grade_enabled=False,
            quality_preset="Balanced",
        )

    def test_cache_miss_then_hit_returns_byte_identical_render(self):
        cache_key = self._cache_key()
        self.assertIsNone(render_cache.get_cached_clip(cache_key))

        first_out = os.path.join(self.tmp_dir, "first.mp4")
        prepared = vd._prepare_clip_for_slot(
            self.item, 320, 240, 1.0, 5, first_out,
            motion_enabled=False, color_grade_enabled=False,
        )
        self.assertIsNotNone(prepared)
        render_cache.store_cached_clip(
            cache_key,
            rendered_path=prepared.file_path,
            duration=prepared.duration,
            width=prepared.width,
            height=prepared.height,
        )

        cached = render_cache.get_cached_clip(cache_key)
        self.assertIsNotNone(cached)
        self.assertEqual(cached.duration, prepared.duration)
        with open(first_out, "rb") as f:
            original_bytes = f.read()
        with open(cached.file_path, "rb") as f:
            cached_bytes = f.read()
        self.assertEqual(original_bytes, cached_bytes)
        self.assertGreater(len(cached_bytes), 0)

    def test_different_motion_setting_is_a_cache_miss(self):
        """Sanity check on the key composition itself — flipping a real processing input must
        not collide with the original key."""
        original_key = self._cache_key()
        first_out = os.path.join(self.tmp_dir, "first.mp4")
        prepared = vd._prepare_clip_for_slot(
            self.item, 320, 240, 1.0, 5, first_out,
            motion_enabled=False, color_grade_enabled=False,
        )
        render_cache.store_cached_clip(
            original_key, rendered_path=prepared.file_path,
            duration=prepared.duration, width=prepared.width, height=prepared.height,
        )

        motion_key = render_cache.compute_cache_key(
            source_file_path=self.item.source_file_path,
            start_time=self.item.start_time,
            end_time=self.item.end_time,
            video_width=320,
            video_height=240,
            normalized_clip_speed=1.0,
            max_clip_duration=5,
            cartoon_style=None,
            motion_enabled=True,
            color_grade_enabled=False,
            quality_preset="Balanced",
        )
        self.assertNotEqual(original_key, motion_key)
        self.assertIsNone(render_cache.get_cached_clip(motion_key))


class TestDuckBgmClip(unittest.TestCase):
    """_duck_bgm_clip() — video quality roadmap Phase 5. Uses a real short BGM file and real
    ffmpeg subprocess calls (not mocks), matching this file's TestRecombineClips convention for
    functions whose whole job is shelling out to ffmpeg correctly."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        ffmpeg = utils.get_ffmpeg_binary()
        self.bgm_file = os.path.join(self.tmp_dir, "bgm.wav")
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=4", self.bgm_file],
            check=True, capture_output=True,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_no_speech_windows_returns_none_without_rendering(self):
        # MagicMock(spec=[]) has no callable attributes at all — if the function tried to
        # render or duck anything, calling write_audiofile on it would raise AttributeError.
        result = vd._duck_bgm_clip(MagicMock(spec=[]), [], self.tmp_dir)
        self.assertIsNone(result)

    def test_ducks_real_bgm_file_and_returns_a_playable_result(self):
        bgm_clip = vd.AudioFileClip(self.bgm_file)
        try:
            result = vd._duck_bgm_clip(bgm_clip, [(1.0, 2.0)], self.tmp_dir)
            self.assertIsNotNone(result)
            self.assertTrue(os.path.exists(result))

            ducked = vd.AudioFileClip(result)
            try:
                self.assertAlmostEqual(ducked.duration, 4.0, delta=0.5)
            finally:
                ducked.close()
        finally:
            bgm_clip.close()

        # No stray prelim-render temp file should survive.
        leftovers = [f for f in os.listdir(self.tmp_dir) if f.startswith(".bgm-prelim-")]
        self.assertEqual(leftovers, [])

    def test_write_failure_degrades_to_none_without_raising(self):
        failing_clip = MagicMock()
        failing_clip.write_audiofile.side_effect = OSError("disk full")
        result = vd._duck_bgm_clip(failing_clip, [(1.0, 2.0)], self.tmp_dir)
        self.assertIsNone(result)


class TestApplyAudioMastering(unittest.TestCase):
    """_apply_audio_mastering() — video quality roadmap Phase 5's post-process loudnorm +
    limiter pass. Real ffmpeg subprocess calls against a real short generated clip, matching
    TestRecombineClips/TestDuckBgmClip's convention for ffmpeg-shelling functions."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        ffmpeg = utils.get_ffmpeg_binary()
        self.video_file = os.path.join(self.tmp_dir, "video.mp4")
        subprocess.run(
            [
                ffmpeg, "-y",
                "-f", "lavfi", "-i", "color=c=red:s=640x360:d=3",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                "-shortest", "-c:v", "libx264", "-c:a", "aac",
                self.video_file,
            ],
            check=True, capture_output=True,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_masters_audio_in_place_and_preserves_video_duration(self):
        vd._apply_audio_mastering(self.video_file)

        self.assertTrue(os.path.exists(self.video_file))
        clip = VideoFileClip(self.video_file)
        try:
            self.assertAlmostEqual(clip.duration, 3.0, delta=0.5)
        finally:
            vd.close_clip(clip)

        leftovers = [f for f in os.listdir(self.tmp_dir) if f.endswith(".mastered.mp4")]
        self.assertEqual(leftovers, [])

    def test_missing_input_file_degrades_without_raising(self):
        missing_path = os.path.join(self.tmp_dir, "does-not-exist.mp4")
        result = vd._apply_audio_mastering(missing_path)  # must not raise
        self.assertIsNone(result)

        leftovers = [f for f in os.listdir(self.tmp_dir) if f.endswith(".mastered.mp4")]
        self.assertEqual(leftovers, [])

    def test_returns_the_achieved_lufs_close_to_target(self):
        """video-quality roadmap Phase 10: the Render Quality Report reads this return value
        back to know whether mastering actually landed near LOUDNORM_TARGET_I — verified here
        against a real ffmpeg two-pass run, not a mocked value."""
        achieved = vd._apply_audio_mastering(self.video_file)
        self.assertIsNotNone(achieved)
        self.assertAlmostEqual(achieved, vd.ffmpeg_filters.LOUDNORM_TARGET_I, delta=1.0)


if __name__ == "__main__":
    unittest.main()
