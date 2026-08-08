from typing import Optional

import cv2
import numpy as np
from moviepy import Clip, ColorClip, CompositeVideoClip, vfx
from PIL import Image


# FadeIn
def fadein_transition(clip: Clip, t: float) -> Clip:
    return clip.with_effects([vfx.FadeIn(t)])


# FadeOut
def fadeout_transition(clip: Clip, t: float) -> Clip:
    return clip.with_effects([vfx.FadeOut(t)])


# SlideIn
def slidein_transition(clip: Clip, t: float, side: str) -> Clip:
    width, height = clip.size

    # MoviePy 内置 SlideIn 在当前这条处理链里对全屏素材不稳定，
    # 会出现“逻辑上应用了转场，但画面几乎看不出变化”的情况。
    # 这里改成显式黑底 + 位移动画，保证转场效果可见且行为可控。
    def position(current_time: float):
        progress = min(max(current_time / max(t, 0.001), 0), 1)

        if side == "left":
            return (-width + width * progress, 0)
        if side == "right":
            return (width - width * progress, 0)
        if side == "top":
            return (0, -height + height * progress)
        if side == "bottom":
            return (0, height - height * progress)
        return (0, 0)

    background = ColorClip(size=(width, height), color=(0, 0, 0)).with_duration(
        clip.duration
    )
    moving_clip = clip.with_position(position)
    return CompositeVideoClip([background, moving_clip], size=(width, height)).with_duration(
        clip.duration
    )


# SlideOut
def slideout_transition(clip: Clip, t: float, side: str) -> Clip:
    width, height = clip.size
    transition_start = max(clip.duration - t, 0)

    # SlideOut 同样改成显式位移，保证片段末尾能稳定滑出画面。
    def position(current_time: float):
        if current_time <= transition_start:
            return (0, 0)

        progress = min(
            max((current_time - transition_start) / max(t, 0.001), 0), 1
        )

        if side == "left":
            return (-width * progress, 0)
        if side == "right":
            return (width * progress, 0)
        if side == "top":
            return (0, -height * progress)
        if side == "bottom":
            return (0, height * progress)
        return (0, 0)

    background = ColorClip(size=(width, height), color=(0, 0, 0)).with_duration(
        clip.duration
    )
    moving_clip = clip.with_position(position)
    return CompositeVideoClip([background, moving_clip], size=(width, height)).with_duration(
        clip.duration
    )


# 保留原始设计的 20% 缩放幅度，让三秒左右的短片也有清晰可见的 Ken Burns 运动感。
# 缩放稳定性由下方的亚像素中心采样保证，不通过削弱效果幅度来掩盖源视频编码闪烁。
_ZOOM_MAX_SCALE = 1.2


def _zoom_frame(frame: np.ndarray, scale_factor: float) -> np.ndarray:
    """使用亚像素中心裁剪实现无黑边且稳定的缩放效果。

    不能先把裁剪宽高转换为整数：缩放比例连续变化时，整数边界会按不同步长跳动，
    并在奇偶尺寸切换时改变半像素采样相位，最终表现为画面抖动。Pillow 的 EXTENT
    变换可以直接接收浮点边界，在固定输出画布上完成亚像素采样；左右、上下边界
    始终围绕同一个浮点中心对称，因此适用于整段视频持续缓慢缩放的场景。
    """
    if scale_factor <= 0:
        raise ValueError("scale_factor must be greater than zero")

    # 1 倍缩放直接返回原帧，避免无意义的重采样造成首帧轻微模糊。
    if abs(scale_factor - 1.0) < 1e-9:
        return frame

    height, width = frame.shape[:2]
    crop_width = width / scale_factor
    crop_height = height / scale_factor
    left = (width - crop_width) / 2
    top = (height - crop_height) / 2
    right = left + crop_width
    bottom = top + crop_height

    image = Image.fromarray(frame)
    transformed = image.transform(
        (width, height),
        Image.Transform.EXTENT,
        (left, top, right, bottom),
        # 视频连续缩放更关注相邻帧的一致性。BICUBIC/LANCZOS 虽然单帧更锐利，
        # 但高频纹理跨越采样网格时容易出现振铃和亮度闪烁；BILINEAR 更柔和，
        # 能以少量锐度损失换取更稳定的动态观感。
        resample=Image.Resampling.BILINEAR,
    )
    return np.asarray(transformed)


def zoomin_transition(clip: Clip, t: float) -> Clip:
    """在整个片段内从原始画面平滑放大到 1.2 倍。"""
    # t 暂时保留，用于与其它转场函数保持统一调用签名；缩放需要覆盖完整片段，
    # 否则短暂缩放结束后画面会突然静止，不适合静态或低运动量素材。
    _ = t
    duration = max(clip.duration, 0.001)

    def scale_effect(get_frame, current_time: float):
        progress = min(max(current_time / duration, 0), 1)
        scale_factor = 1 + (_ZOOM_MAX_SCALE - 1) * progress
        return _zoom_frame(get_frame(current_time), scale_factor)

    return clip.transform(scale_effect)


def zoomout_transition(clip: Clip, t: float) -> Clip:
    """在整个片段内从 1.2 倍平滑缩小到原始画面。"""
    # 与 zoomin_transition 一致，t 仅用于兼容统一的转场调用接口。
    _ = t
    duration = max(clip.duration, 0.001)

    def scale_effect(get_frame, current_time: float):
        progress = min(max(current_time / duration, 0), 1)
        scale_factor = _ZOOM_MAX_SCALE - (_ZOOM_MAX_SCALE - 1) * progress
        return _zoom_frame(get_frame(current_time), scale_factor)

    return clip.transform(scale_effect)


# ---------------------------------------------------------------------------
# Cartoon style filters
#
# Ported from the classical-CV recipes in github.com/Bhar07gavi/Cartoonify's
# ai/cartoonify.py (no AI models — that repo also offers AnimeGAN ONNX models for some
# styles, deliberately not used here to keep this CPU-friendly and dependency-light).
# ---------------------------------------------------------------------------

# Heavier filters (bilateral filter, k-means) run on a downscaled copy of the frame and get
# resized back up, mirroring Cartoonify's own ai/video_cartoon.py performance choice — running
# them at full HD/portrait resolution on every frame of every clip would make renders
# impractically slow on CPU-only hardware.
_CARTOON_WORKING_MAX_WIDTH = 720


def _resize_for_cartoon(frame: np.ndarray, max_width: int) -> np.ndarray:
    height, width = frame.shape[:2]
    if width <= max_width:
        return frame
    scale = max_width / width
    return cv2.resize(
        frame, (int(width * scale), int(height * scale)), interpolation=cv2.INTER_AREA
    )


def _resize_back(frame: np.ndarray, target_shape) -> np.ndarray:
    target_height, target_width = target_shape[:2]
    if frame.shape[0] == target_height and frame.shape[1] == target_width:
        return frame
    return cv2.resize(frame, (target_width, target_height), interpolation=cv2.INTER_LINEAR)


def _edge_mask(gray: np.ndarray, median_blur_size: int, block_size: int, c: int) -> np.ndarray:
    blurred = cv2.medianBlur(gray, median_blur_size)
    return cv2.adaptiveThreshold(
        blurred, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, block_size, c
    )


def _classic_cartoon_frame(frame: np.ndarray) -> np.ndarray:
    """Standard bilateral-filter cartoon: bilaterally smoothed color, masked by a black edge
    outline pulled from an adaptive-threshold pass on the grayscale frame."""
    small = _resize_for_cartoon(frame, _CARTOON_WORKING_MAX_WIDTH)
    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
    edges = _edge_mask(gray, median_blur_size=5, block_size=9, c=5)
    color = cv2.bilateralFilter(small, d=7, sigmaColor=60, sigmaSpace=60)
    cartoon = cv2.bitwise_and(color, cv2.cvtColor(edges, cv2.COLOR_GRAY2RGB))
    return _resize_back(cartoon, frame.shape)


def _sketch_frame(frame: np.ndarray) -> np.ndarray:
    """Pencil-sketch effect: CLAHE contrast boost, then invert/blur/color-dodge blend against
    the grayscale (Cartoonify's sketch style), then a percentile contrast stretch.

    The plain color-dodge blend (ported near-verbatim from Cartoonify) only produces visible
    shading where the source already has strong local contrast. Real video footage is often
    hazy/flat-lit (overcast outdoor shots, underwater, soft indoor lighting) — on that kind of
    frame the divide clips to near-pure white almost everywhere, rendering as a blank page
    instead of a sketch. CLAHE (local histogram equalization) manufactures enough gradient for
    the dodge blend to have something to draw even on flat source material, and the percentile
    stretch afterwards (1st/99th percentile, not global min/max — a single stray dark pixel
    would otherwise defeat a min/max stretch) restores visible line contrast in the result.

    The (21, 21) blur kernel was tuned for small photos; at full video resolution (e.g.
    1080x1920) it's relatively tiny, so downscaling to the shared working width first (like
    every other style here) keeps its effective strength consistent regardless of the source
    video's resolution."""
    small = _resize_for_cartoon(frame, _CARTOON_WORKING_MAX_WIDTH)
    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
    gray = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(gray)
    inverted = 255 - gray
    blurred = cv2.GaussianBlur(inverted, (21, 21), 0)
    inverted_blur = 255 - blurred
    sketch = cv2.divide(gray, inverted_blur, scale=256.0)
    low, high = np.percentile(sketch, [1, 99])
    sketch = np.clip(
        (sketch.astype(np.float32) - low) * (255.0 / max(high - low, 1.0)), 0, 255
    ).astype(np.uint8)
    sketch_rgb = cv2.cvtColor(sketch, cv2.COLOR_GRAY2RGB)
    return _resize_back(sketch_rgb, frame.shape)


def _comic_frame(frame: np.ndarray) -> np.ndarray:
    """Bolder edges and higher contrast/saturation than the classic style, for a comic-book
    look. Edge and color-boost parameters ported from Cartoonify's comic post-process."""
    small = _resize_for_cartoon(frame, _CARTOON_WORKING_MAX_WIDTH)
    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
    edges = _edge_mask(gray, median_blur_size=7, block_size=9, c=7)
    color = cv2.bilateralFilter(small, d=9, sigmaColor=80, sigmaSpace=80)
    color = cv2.convertScaleAbs(color, alpha=1.25, beta=15)
    cartoon = cv2.bitwise_and(color, cv2.cvtColor(edges, cv2.COLOR_GRAY2RGB))
    return _resize_back(cartoon, frame.shape)


_MINIMAL_KMEANS_K = 8


def _minimal_frame(frame: np.ndarray) -> np.ndarray:
    """Subtle, clean cartoon look: bilateral smoothing followed by k-means color quantization,
    ported from Cartoonify's "minimal" post-process."""
    small = _resize_for_cartoon(frame, _CARTOON_WORKING_MAX_WIDTH)
    smoothed = cv2.bilateralFilter(small, d=15, sigmaColor=80, sigmaSpace=80)

    samples = smoothed.reshape((-1, 3)).astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 10, 1.0)
    _, labels, centers = cv2.kmeans(
        samples, _MINIMAL_KMEANS_K, None, criteria, 3, cv2.KMEANS_RANDOM_CENTERS
    )
    quantized = np.uint8(centers)[labels.flatten()].reshape(smoothed.shape)
    return _resize_back(quantized, frame.shape)


def _watercolor_frame(frame: np.ndarray) -> np.ndarray:
    """Soft, edge-preserved painterly look via OpenCV's edge-preserving filter, ported from
    Cartoonify's watercolor post-process."""
    small = _resize_for_cartoon(frame, _CARTOON_WORKING_MAX_WIDTH)
    watercolor = cv2.edgePreservingFilter(small, flags=1, sigma_s=60, sigma_r=0.4)
    return _resize_back(watercolor, frame.shape)


# Keyed by VideoCartoonStyle's raw string .value (not the enum itself) — matches this module's
# existing convention where transition dispatch happens in video.py off plain string values,
# keeping this utils module decoupled from app.models.schema.
_CARTOON_FRAME_FUNCS = {
    "Classic": _classic_cartoon_frame,
    "Sketch": _sketch_frame,
    "Comic": _comic_frame,
    "Minimal": _minimal_frame,
    "Watercolor": _watercolor_frame,
}


def apply_cartoon_style(clip: Clip, style: Optional[str]) -> Clip:
    frame_func = _CARTOON_FRAME_FUNCS.get(style)
    if frame_func is None:
        return clip
    return clip.transform(lambda get_frame, t: frame_func(get_frame(t)))
