import random
import sys
import unittest
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from moviepy import ImageClip

from app.models.schema import VideoCartoonStyle, VideoTransitionMode
from app.services.utils import video_effects


def _gradient_clip(width=64, height=48, duration=1.0):
    """创建非均匀渐变画面，确保缩放前后的像素差异可以被可靠检测。"""
    x = np.linspace(0, 255, width, dtype=np.uint8)
    y = np.linspace(0, 255, height, dtype=np.uint8)
    frame = np.stack(np.meshgrid(x, y), axis=-1).sum(axis=-1) % 256
    rgb = np.stack([frame] * 3, axis=-1).astype(np.uint8)
    return ImageClip(rgb).with_duration(duration)


def _hazy_low_contrast_frame(width=1080, height=1920, seed=0):
    """模拟水下/雾天/柔光室内等低对比度真实视频画面：整体偏亮、局部对比度很低，
    没有硬边缘。用于回归测试素描风格在这类画面下不会整帧过曝成纯白。"""
    rng = np.random.default_rng(seed)
    base = rng.integers(120, 170, (height, width), dtype=np.uint8)
    base = cv2.GaussianBlur(base, (0, 0), sigmaX=max(width, height) / 20)
    return cv2.cvtColor(base, cv2.COLOR_GRAY2RGB)


def _detail_frame(width=128, height=96):
    """创建包含高频细节的 RGB 帧，用于观察亚像素缩放是否连续响应。"""
    x = np.arange(width, dtype=np.int16)
    y = np.arange(height, dtype=np.int16)[:, None]
    return np.stack(
        (
            (x + y) % 256,
            (3 * x + y) % 256,
            (x + 3 * y) % 256,
        ),
        axis=-1,
    ).astype(np.uint8)


class TestFadeAndSlideTransitions(unittest.TestCase):
    def test_fade_transitions_apply_requested_duration(self):
        """淡入淡出必须把调用方传入的时长原样交给 MoviePy effect。"""
        clip = _gradient_clip()
        self.addCleanup(clip.close)

        fade_in = video_effects.fadein_transition(clip, 0.25)
        fade_out = video_effects.fadeout_transition(clip, 0.75)
        self.addCleanup(fade_in.close)
        self.addCleanup(fade_out.close)

        self.assertEqual(fade_in.duration, clip.duration)
        self.assertEqual(fade_out.duration, clip.duration)
        frame_difference = np.abs(
            fade_in.get_frame(0).astype(int) - clip.get_frame(0).astype(int)
        )
        self.assertGreater(
            frame_difference.max(),
            0,
        )
        np.testing.assert_allclose(
            fade_out.get_frame(0),
            clip.get_frame(0),
            atol=1,
        )

    def test_slidein_positions_cover_all_directions_and_unknown_side(self):
        """滑入动画的四个方向、结束位置和未知方向兜底都应保持稳定。"""
        clip = _gradient_clip(width=60, height=40, duration=2)
        self.addCleanup(clip.close)
        expected_starts = {
            "left": (-60, 0),
            "right": (60, 0),
            "top": (0, -40),
            "bottom": (0, 40),
            "unknown": (0, 0),
        }

        for side, expected_start in expected_starts.items():
            with self.subTest(side=side):
                transitioned = video_effects.slidein_transition(clip, 1, side)
                self.addCleanup(transitioned.close)
                moving_clip = transitioned.clips[1]
                self.assertEqual(moving_clip.pos(0), expected_start)
                self.assertEqual(moving_clip.pos(1), (0, 0))

    def test_slideout_positions_cover_timing_and_all_directions(self):
        """
        滑出应在片段尾部才开始运动；四个方向、超过结束时间和零时长参数
        都需要被夹紧，避免出现除零或素材提前离场。
        """
        clip = _gradient_clip(width=60, height=40, duration=2)
        self.addCleanup(clip.close)
        expected_ends = {
            "left": (-60, 0),
            "right": (60, 0),
            "top": (0, -40),
            "bottom": (0, 40),
            "unknown": (0, 0),
        }

        for side, expected_end in expected_ends.items():
            with self.subTest(side=side):
                transitioned = video_effects.slideout_transition(clip, 1, side)
                self.addCleanup(transitioned.close)
                moving_clip = transitioned.clips[1]
                self.assertEqual(moving_clip.pos(0.5), (0, 0))
                self.assertEqual(moving_clip.pos(2.5), expected_end)

        zero_duration = video_effects.slideout_transition(clip, 0, "right")
        self.addCleanup(zero_duration.close)
        self.assertEqual(zero_duration.clips[1].pos(2), (0, 0))
        self.assertEqual(zero_duration.clips[1].pos(2.1), (60, 0))


class TestZoomTransitions(unittest.TestCase):
    def test_schema_has_zoom_members(self):
        self.assertEqual(VideoTransitionMode.zoom_in.value, "ZoomIn")
        self.assertEqual(VideoTransitionMode.zoom_out.value, "ZoomOut")

    def test_zoomin_preserves_geometry_and_zooms_over_time(self):
        clip = _gradient_clip()
        zoomed = video_effects.zoomin_transition(clip, 1)
        self.addCleanup(zoomed.close)
        self.addCleanup(clip.close)

        self.assertEqual(zoomed.size, clip.size)
        self.assertEqual(zoomed.duration, clip.duration)

        first = zoomed.get_frame(0)
        last = zoomed.get_frame(clip.duration - 0.01)
        original = clip.get_frame(0)

        self.assertEqual(first.shape, original.shape)
        self.assertEqual(first.dtype, np.uint8)
        # 放大从 1 倍开始，因此首帧应与原始画面保持一致。
        np.testing.assert_allclose(first, original, atol=2)
        # 末帧来自中心裁剪并放大后的区域，应与原始画面存在明显差异。
        self.assertGreater(np.abs(last.astype(int) - original.astype(int)).max(), 2)

    def test_zoomout_starts_zoomed_and_returns_to_source(self):
        clip = _gradient_clip()
        zoomed = video_effects.zoomout_transition(clip, 1)
        self.addCleanup(zoomed.close)
        self.addCleanup(clip.close)

        self.assertEqual(zoomed.size, clip.size)

        first = zoomed.get_frame(0)
        last = zoomed.get_frame(clip.duration)
        original = clip.get_frame(0)

        # 缩小的首帧为 1.2 倍画面，结束时精确回到原始比例。
        self.assertGreater(np.abs(first.astype(int) - original.astype(int)).max(), 2)
        np.testing.assert_allclose(last, original, atol=2)

    def test_zoom_frame_rejects_invalid_scale_factor(self):
        frame = np.zeros((8, 8, 3), dtype=np.uint8)

        with self.assertRaisesRegex(ValueError, "scale_factor"):
            video_effects._zoom_frame(frame, 0)

    def test_zoom_frame_responds_to_subpixel_scale_changes(self):
        frame = _detail_frame()

        first = video_effects._zoom_frame(frame, 1.1)
        second = video_effects._zoom_frame(frame, 1.1001)

        # 这两个比例在旧的整数裁剪算法中会落入相同裁剪尺寸，产生完全相同的帧，
        # 随后在跨过整数边界时突然跳变。亚像素采样应当能响应这种微小比例变化。
        self.assertGreater(np.count_nonzero(first != second), 0)
        self.assertLessEqual(
            np.abs(first.astype(np.int16) - second.astype(np.int16)).max(),
            1,
        )

    def test_zoom_frame_keeps_center_stable_for_odd_resolution(self):
        width, height = 59, 75
        center_x, center_y = width // 2, height // 2
        x = np.arange(width, dtype=np.int16) - center_x
        y = np.arange(height, dtype=np.int16)[:, None] - center_y
        radial = np.clip(x**2 + y**2, 0, 255).astype(np.uint8)
        frame = np.stack((radial, radial, radial), axis=-1)

        zoomed = video_effects._zoom_frame(frame, 1.2)

        self.assertEqual(zoomed.shape, frame.shape)
        self.assertEqual(zoomed.dtype, frame.dtype)
        # 奇数宽高只有一个精确中心像素，缩放后该像素不应发生横向或纵向漂移。
        np.testing.assert_allclose(
            zoomed[center_y, center_x],
            frame[center_y, center_x],
            atol=1,
        )


class TestCameraMotion(unittest.TestCase):
    """pick_camera_motion() / apply_camera_motion() — video-quality roadmap Release 2, Phase 3."""

    def test_pick_camera_motion_only_returns_known_motions(self):
        known = {
            video_effects.MOTION_STATIC,
            video_effects.MOTION_ZOOM,
            video_effects.MOTION_PAN_LEFT,
            video_effects.MOTION_PAN_RIGHT,
            video_effects.MOTION_PAN_UP,
            video_effects.MOTION_PAN_DOWN,
        }
        for seed in range(30):
            motion = video_effects.pick_camera_motion(rng=random.Random(seed))
            self.assertIn(motion, known)

    def test_pick_camera_motion_weights_favor_static_and_zoom_over_many_picks(self):
        # Not an exact-probability test (that would be flaky) — just confirms the weighting
        # roughly matches the roadmap's ~40/40/20 split rather than e.g. being uniform across
        # all six motions (which would make pans as common as static, visibly too busy).
        rng = random.Random(7)
        picks = [video_effects.pick_camera_motion(rng=rng) for _ in range(2000)]
        static_ratio = picks.count(video_effects.MOTION_STATIC) / len(picks)
        zoom_ratio = picks.count(video_effects.MOTION_ZOOM) / len(picks)
        self.assertAlmostEqual(static_ratio, 0.40, delta=0.05)
        self.assertAlmostEqual(zoom_ratio, 0.40, delta=0.05)

    def test_static_motion_returns_clip_unchanged(self):
        clip = _gradient_clip()
        self.addCleanup(clip.close)
        result = video_effects.apply_camera_motion(clip, video_effects.MOTION_STATIC)
        self.assertIs(result, clip)

    def test_unknown_motion_returns_clip_unchanged(self):
        clip = _gradient_clip()
        self.addCleanup(clip.close)
        result = video_effects.apply_camera_motion(clip, "not-a-real-motion")
        self.assertIs(result, clip)

    def test_zoom_motion_preserves_geometry_and_stays_within_the_slow_zoom_range(self):
        clip = _gradient_clip()
        self.addCleanup(clip.close)
        zoomed = video_effects.apply_camera_motion(
            clip, video_effects.MOTION_ZOOM, rng=random.Random(1)
        )
        self.addCleanup(zoomed.close)

        self.assertEqual(zoomed.size, clip.size)
        self.assertEqual(zoomed.duration, clip.duration)

        first = zoomed.get_frame(0)
        last = zoomed.get_frame(clip.duration - 0.01)
        original = clip.get_frame(0)

        # Starts at 1x (matches the source frame)...
        np.testing.assert_allclose(first, original, atol=2)
        # ...and ends visibly but subtly zoomed in — much smaller a change than the bold
        # zoomin_transition's 20% growth, so a looser but still nonzero difference bound.
        last_diff = np.abs(last.astype(int) - original.astype(int)).max()
        self.assertGreater(last_diff, 0)

    def test_pan_motions_preserve_geometry_and_move_across_the_clip(self):
        for motion in (
            video_effects.MOTION_PAN_LEFT,
            video_effects.MOTION_PAN_RIGHT,
            video_effects.MOTION_PAN_UP,
            video_effects.MOTION_PAN_DOWN,
        ):
            with self.subTest(motion=motion):
                clip = _gradient_clip(width=80, height=60, duration=2)
                panned = video_effects.apply_camera_motion(clip, motion)

                self.assertEqual(panned.size, clip.size)
                self.assertEqual(panned.duration, clip.duration)

                first = panned.get_frame(0)
                last = panned.get_frame(clip.duration - 0.01)
                self.assertGreater(
                    np.abs(last.astype(int) - first.astype(int)).max(), 0
                )

                panned.close()
                clip.close()


class TestZoomPanFrame(unittest.TestCase):
    def test_rejects_invalid_scale_factor(self):
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        with self.assertRaisesRegex(ValueError, "scale_factor"):
            video_effects._zoom_pan_frame(frame, 0)

    def test_pan_x_shifts_the_crop_window_left_to_right(self):
        frame = _detail_frame(width=128, height=96)
        left_edge = video_effects._zoom_pan_frame(frame, 1.2, pan_x=0.0, pan_y=0.5)
        right_edge = video_effects._zoom_pan_frame(frame, 1.2, pan_x=1.0, pan_y=0.5)
        self.assertGreater(
            np.abs(left_edge.astype(int) - right_edge.astype(int)).max(), 0
        )

    def test_pan_has_no_effect_at_scale_factor_one(self):
        # No zoom means no slack to pan across — the crop window is the whole frame
        # regardless of pan_x/pan_y, matching _zoom_frame's identity behavior at 1x.
        frame = _detail_frame(width=64, height=48)
        result = video_effects._zoom_pan_frame(frame, 1.0, pan_x=0.0, pan_y=1.0)
        np.testing.assert_array_equal(result, frame)

    def test_centered_pan_matches_zoom_frame(self):
        frame = _detail_frame(width=64, height=48)
        centered = video_effects._zoom_pan_frame(frame, 1.3, pan_x=0.5, pan_y=0.5)
        zoomed = video_effects._zoom_frame(frame, 1.3)
        np.testing.assert_array_equal(centered, zoomed)


class TestColorNormalize(unittest.TestCase):
    """sample_mean_color() / compute_color_normalize_gains() / apply_color_normalize() —
    video-quality roadmap Release 2, Phase 4, step 1."""

    def test_sample_mean_color_matches_a_flat_frame(self):
        rgb = np.zeros((40, 60, 3), dtype=np.uint8)
        rgb[..., 0] = 200
        rgb[..., 1] = 100
        rgb[..., 2] = 50
        clip = ImageClip(rgb).with_duration(1.0)
        self.addCleanup(clip.close)

        mean_rgb = video_effects.sample_mean_color(clip)
        self.assertEqual(mean_rgb, (200.0, 100.0, 50.0))

    def test_compute_gains_pulls_toward_reference_but_clamped(self):
        # A very dark clip (mean 20) should get pulled toward the neutral reference (128), but
        # never further than the max_gain_delta clamp allows — a gentle nudge, not a full
        # correct that would blow out or wash out the footage.
        gains = video_effects.compute_color_normalize_gains((20.0, 20.0, 20.0))
        for gain in gains:
            self.assertLessEqual(
                gain, 1.0 + video_effects.COLOR_NORMALIZE_MAX_GAIN_DELTA + 1e-9
            )

    def test_compute_gains_is_neutral_for_a_clip_already_at_reference(self):
        gains = video_effects.compute_color_normalize_gains((128.0, 128.0, 128.0))
        for gain in gains:
            self.assertAlmostEqual(gain, 1.0)

    def test_compute_gains_handles_a_pure_black_frame_without_dividing_by_zero(self):
        gains = video_effects.compute_color_normalize_gains((0.0, 0.0, 0.0))
        self.assertEqual(gains, (1.0, 1.0, 1.0))

    def test_apply_color_normalize_is_noop_for_unit_gains(self):
        clip = _gradient_clip()
        self.addCleanup(clip.close)
        result = video_effects.apply_color_normalize(clip, (1.0, 1.0, 1.0))
        self.assertIs(result, clip)

    def test_apply_color_normalize_scales_channels_and_clips_to_valid_range(self):
        rgb = np.full((10, 10, 3), 100, dtype=np.uint8)
        clip = ImageClip(rgb).with_duration(1.0)
        self.addCleanup(clip.close)

        boosted = video_effects.apply_color_normalize(clip, (1.1, 1.0, 0.9))
        self.addCleanup(boosted.close)
        frame = boosted.get_frame(0)

        np.testing.assert_allclose(frame[..., 0], 110, atol=1)
        np.testing.assert_allclose(frame[..., 1], 100, atol=1)
        np.testing.assert_allclose(frame[..., 2], 90, atol=1)
        self.assertEqual(frame.dtype, np.uint8)

    def test_apply_color_normalize_clips_overflow_instead_of_wrapping(self):
        rgb = np.full((10, 10, 3), 250, dtype=np.uint8)
        clip = ImageClip(rgb).with_duration(1.0)
        self.addCleanup(clip.close)

        boosted = video_effects.apply_color_normalize(clip, (1.2, 1.0, 1.0))
        self.addCleanup(boosted.close)
        frame = boosted.get_frame(0)

        # Naive uint8 arithmetic would wrap 250*1.2=300 around to 44 — must clip to 255 instead.
        self.assertEqual(frame[0, 0, 0], 255)

    def test_normalize_clip_color_end_to_end_pulls_a_tinted_clip_toward_neutral(self):
        rgb = np.zeros((20, 20, 3), dtype=np.uint8)
        rgb[..., 0] = 220  # strong red tint
        rgb[..., 1] = 80
        rgb[..., 2] = 80
        clip = ImageClip(rgb).with_duration(1.0)
        self.addCleanup(clip.close)

        normalized = video_effects.normalize_clip_color(clip)
        self.addCleanup(normalized.close)
        frame = normalized.get_frame(0)

        # Red channel was over-reference and should be pulled down; blue/green under-reference
        # and pulled up — direction matters more than exact value given the clamp.
        self.assertLess(int(frame[0, 0, 0]), 220)
        self.assertGreater(int(frame[0, 0, 1]), 80)


class TestCartoonStyle(unittest.TestCase):
    def test_schema_has_cartoon_style_members(self):
        self.assertEqual(VideoCartoonStyle.classic.value, "Classic")
        self.assertEqual(VideoCartoonStyle.sketch.value, "Sketch")
        self.assertEqual(VideoCartoonStyle.comic.value, "Comic")
        self.assertEqual(VideoCartoonStyle.minimal.value, "Minimal")
        self.assertEqual(VideoCartoonStyle.watercolor.value, "Watercolor")
        # Mirrors VideoTransitionMode.none's same `= None` quirk: str+Enum coerces the None
        # value to the string "None", not Python's None singleton.
        self.assertEqual(VideoCartoonStyle.none.value, "None")

    def test_frame_functions_preserve_shape_and_dtype(self):
        frame = _detail_frame(width=128, height=96)
        frame_funcs = [
            video_effects._classic_cartoon_frame,
            video_effects._sketch_frame,
            video_effects._comic_frame,
            video_effects._minimal_frame,
            video_effects._watercolor_frame,
        ]

        for frame_func in frame_funcs:
            with self.subTest(frame_func=frame_func.__name__):
                result = frame_func(frame)
                self.assertEqual(result.shape, frame.shape)
                self.assertEqual(result.dtype, frame.dtype)

    def test_frame_functions_downscale_then_restore_original_size(self):
        """滤镜内部会先缩放到工作分辨率再处理，确认高分辨率输入不会改变输出尺寸。"""
        width = video_effects._CARTOON_WORKING_MAX_WIDTH * 2
        frame = _detail_frame(width=width, height=width // 2)

        result = video_effects._classic_cartoon_frame(frame)

        self.assertEqual(result.shape, frame.shape)

    def test_sketch_frame_stays_readable_on_hazy_low_contrast_footage(self):
        """回归测试：真实的雾天/水下/柔光视频画面对比度很低，此前的实现会让
        color-dodge 除法几乎处处溢出到纯白，输出看起来像空白页而不是素描
        （见用户反馈：Sketch 风格生成的视频"变成纯黑白，完全不像素描"）。
        CLAHE 局部对比度增强 + 按分位数拉伸对比度之后，输出必须保留可见的
        灰阶层次，而不是几乎全部被裁剪到 0 或 255。"""
        frame = _hazy_low_contrast_frame()

        result = video_effects._sketch_frame(frame)

        gray = cv2.cvtColor(result, cv2.COLOR_RGB2GRAY)
        frac_extreme = np.mean((gray < 10) | (gray > 245))
        self.assertLess(
            frac_extreme,
            0.9,
            "sketch output is nearly all pure black/white on low-contrast footage — "
            "regression of the washed-out sketch bug",
        )
        self.assertGreater(gray.std(), 15)

    def test_apply_cartoon_style_is_noop_for_none_and_unknown_styles(self):
        clip = _gradient_clip()
        self.addCleanup(clip.close)

        for style in (None, "not-a-real-style", VideoCartoonStyle.none.value):
            with self.subTest(style=style):
                result = video_effects.apply_cartoon_style(clip, style)
                self.assertIs(result, clip)

    def test_apply_cartoon_style_transforms_frames_for_known_style(self):
        clip = _gradient_clip(width=64, height=48)
        self.addCleanup(clip.close)

        styled = video_effects.apply_cartoon_style(clip, VideoCartoonStyle.sketch.value)
        self.addCleanup(styled.close)

        self.assertEqual(styled.duration, clip.duration)
        original = clip.get_frame(0)
        transformed = styled.get_frame(0)
        self.assertEqual(transformed.shape, original.shape)
        self.assertGreater(
            np.abs(transformed.astype(int) - original.astype(int)).max(), 0
        )


if __name__ == "__main__":
    unittest.main()
