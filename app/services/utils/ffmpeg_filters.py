"""ffmpeg filter-graph construction, kept separate from app/services/video.py's orchestration
code — see the video-quality roadmap's "Architecture note": as more processing stages
(crossfade, motion, color) get added, building one giant `filter_complex` string inline gets
unmaintainable fast. This module holds pure, unit-testable graph-building functions; video.py
is the only caller that actually shells out to ffmpeg.

Currently home to Phase 1 (real crossfades between clips) of that roadmap: replaces the old
"bake a fade/slide/zoom into each clip, then hard-concat with the `concat` demuxer" approach
(zero blending between adjacent clips' pixels) with a single `xfade` filter chain that actually
cross-dissolves each clip into the next.
"""

from __future__ import annotations

import json
import random
import re
from typing import Any, List, Sequence, Tuple

# ffmpeg's built-in xfade transition names (58 total as of ffmpeg 8.x) — this is the curated
# subset actually used here, not the full list. See `ffmpeg -h filter=xfade`.
XFADE_FADE = "fade"
XFADE_FADEBLACK = "fadeblack"
XFADE_DISSOLVE = "dissolve"
XFADE_ZOOM_IN = "zoomin"
XFADE_CIRCLE_CROP = "circlecrop"
XFADE_SLIDE_LEFT = "slideleft"
XFADE_SLIDE_RIGHT = "slideright"
XFADE_SLIDE_UP = "slideup"
XFADE_SLIDE_DOWN = "slidedown"
XFADE_SMOOTH_LEFT = "smoothleft"
XFADE_SMOOTH_RIGHT = "smoothright"
XFADE_WIPE_LEFT = "wipeleft"
XFADE_WIPE_RIGHT = "wiperight"
XFADE_CIRCLE_OPEN = "circleopen"

_SLIDE_DIRECTIONS = (XFADE_SLIDE_LEFT, XFADE_SLIDE_RIGHT, XFADE_SLIDE_UP, XFADE_SLIDE_DOWN)

# Mirrors the meaning of the existing VideoTransitionMode enum (app/models/schema.py), now
# expressed as boundary-crossfade types instead of a per-clip baked effect. "none" isn't in
# this table — the caller keeps using the old hard-cut demuxer concat for that mode, since
# "no transition" doesn't need a filter graph at all.
TRANSITION_MODE_TO_XFADE = {
    "FadeIn": (XFADE_FADE,),
    "FadeOut": (XFADE_FADEBLACK,),
    "SlideIn": _SLIDE_DIRECTIONS,
    "SlideOut": _SLIDE_DIRECTIONS,
    "ZoomIn": (XFADE_ZOOM_IN,),
    "ZoomOut": (XFADE_CIRCLE_CROP,),
}

# The pool Shuffle (and any mode not in the table above) picks from, boundary by boundary.
SHUFFLE_XFADE_POOL = (
    XFADE_FADE,
    XFADE_DISSOLVE,
    XFADE_SLIDE_LEFT,
    XFADE_SLIDE_RIGHT,
    XFADE_SLIDE_UP,
    XFADE_SLIDE_DOWN,
    XFADE_ZOOM_IN,
    XFADE_CIRCLE_OPEN,
    XFADE_SMOOTH_LEFT,
    XFADE_SMOOTH_RIGHT,
    XFADE_WIPE_LEFT,
    XFADE_WIPE_RIGHT,
)

# Below this, an xfade overlap is either not worth doing (imperceptible) or risks exceeding a
# very short clip's own duration.
MIN_TRANSITION_DURATION_SECONDS = 0.1


def pick_boundary_transitions(
    transition_mode: str, boundary_count: int, rng: random.Random | None = None
) -> List[str]:
    """Returns one xfade transition name per boundary between adjacent clips (len ==
    boundary_count == number of clips - 1). For a fixed mode (FadeIn, ZoomIn, ...), every
    boundary gets a type from that mode's small set, still varied via the anti-repetition rule
    below when the set has more than one option (e.g. SlideIn's 4 directions). For "Shuffle" (or
    any unrecognized mode), picks randomly per boundary from the full curated pool.

    Anti-repetition rule: never pick the same transition type as the immediately preceding
    boundary when there's another option available — avoids a monotonous "fade, fade, fade"
    run without needing any semantic analysis of what the clips actually show.
    """
    if boundary_count <= 0:
        return []

    rng = rng or random.Random()
    pool = TRANSITION_MODE_TO_XFADE.get(transition_mode, SHUFFLE_XFADE_POOL)

    transitions: List[str] = []
    previous: str | None = None
    for _ in range(boundary_count):
        candidates = [t for t in pool if t != previous] or list(pool)
        choice = rng.choice(candidates)
        transitions.append(choice)
        previous = choice
    return transitions


def clamp_transition_durations(
    clip_durations: Sequence[float], requested_duration: float
) -> List[float]:
    """Returns one effective transition duration per boundary, each clamped so the crossfade
    never exceeds 40% of either adjacent clip's own duration — an xfade longer than one of its
    two inputs is an ffmpeg error, and even at 40% a very short clip (e.g. a final short loop
    filler) would otherwise eat itself alive. Never returns a value below
    MIN_TRANSITION_DURATION_SECONDS; a boundary whose clips are too short even for the minimum
    gets 0.0, signaling "hard cut this one boundary" to the caller.
    """
    durations: List[float] = []
    for left, right in zip(clip_durations, clip_durations[1:]):
        cap = min(left, right) * 0.4
        if cap < MIN_TRANSITION_DURATION_SECONDS:
            durations.append(0.0)
        else:
            durations.append(min(requested_duration, cap))
    return durations


def build_xfade_filter_complex(
    clip_durations: Sequence[float],
    transitions: Sequence[str],
    transition_durations: Sequence[float],
) -> tuple[str, str]:
    """Builds the `-filter_complex` graph that crossfades N clips (inputs `0:v`..`(N-1):v`) into
    one output stream. Returns (filter_complex_string, output_label) — output_label is always
    "vout", already stripped of brackets for direct use in a `-map` argument.

    A boundary whose transition_durations entry is 0.0 (see clamp_transition_durations) still
    gets an xfade call with duration=0 rather than being skipped — ffmpeg handles a zero-length
    crossfade as an ordinary hard cut, so the whole chain stays one filter graph instead of
    needing to special-case a mix of xfade'd and demuxer-concat'd segments.

    Offset math: xfade's `offset` is where in the *accumulated* stream's timeline (not the
    original per-clip timeline) the next crossfade should start blending — `duration` seconds
    before the accumulated stream's current end, since each successful xfade shortens the
    running total by its own duration (the overlapping region is shared, not doubled).
    """
    n = len(clip_durations)
    if n == 0:
        raise ValueError("clip_durations must not be empty")
    if n == 1:
        # Nothing to crossfade — the caller can just map input 0 straight through, but for a
        # uniform interface we still hand back a (trivial) graph.
        return "[0:v]null[vout]", "vout"
    if len(transitions) != n - 1 or len(transition_durations) != n - 1:
        raise ValueError(
            "transitions and transition_durations must each have exactly "
            "len(clip_durations) - 1 entries (one per boundary)"
        )

    parts: List[str] = []
    accumulated_duration = clip_durations[0]
    previous_label = "0:v"

    for index in range(1, n):
        transition_duration = transition_durations[index - 1]
        offset = max(0.0, accumulated_duration - transition_duration)
        output_label = "vout" if index == n - 1 else f"vxf{index}"
        parts.append(
            f"[{previous_label}][{index}:v]xfade="
            f"transition={transitions[index - 1]}:"
            f"duration={transition_duration:.3f}:"
            f"offset={offset:.3f}[{output_label}]"
        )
        accumulated_duration = accumulated_duration + clip_durations[index] - transition_duration
        previous_label = output_label

    return ";".join(parts), "vout"


def append_output_filter(
    filter_complex: str, output_label: str, extra_filter: str
) -> Tuple[str, str]:
    """Chains one more filter stage onto an existing filter_complex graph's final output label
    (e.g. build_xfade_filter_complex's own return value), producing a new final label. Reused by
    Phase 4's shared grade — applied once at the concat step rather than per clip, so it's one
    extra stage on whichever label the graph already ends on, xfade or the trivial single-clip
    passthrough alike. extra_filter is a plain filter chain like "eq=...,curves=..." with no
    brackets of its own; a falsy extra_filter returns the input unchanged.
    """
    if not extra_filter:
        return filter_complex, output_label
    new_label = f"{output_label}_graded"
    return f"{filter_complex};[{output_label}]{extra_filter}[{new_label}]", new_label


# ---------------------------------------------------------------------------
# Phase 4 step 2: shared grade + grain, applied once on the assembled output (not per clip) —
# step 1 (per-clip color normalization) lives in video_effects.py since it operates on raw
# frames via MoviePy, not an ffmpeg filter string.
# ---------------------------------------------------------------------------

# Same restrained contrast/saturation/brightness values already used in this project's manual
# ffmpeg grading pipeline for Sahel videos (see canva.md), now applied automatically to every
# render instead of by hand.
SHARED_GRADE_CONTRAST = 1.08
SHARED_GRADE_SATURATION = 1.12
SHARED_GRADE_BRIGHTNESS = 0.01
SHARED_GRADE_CURVES_PRESET = "medium_contrast"
# ffmpeg's noise filter uses a 0-100 strength scale; kept low so the grain reads as a subtle
# shared "one camera" texture across clips from different sources, not visible static/dirt.
GRAIN_STRENGTH = 6


def build_shared_grade_filter(add_grain: bool = True) -> str:
    """The one grade applied uniformly to the whole assembled video (as opposed to per-clip
    normalization, which nudges each clip individually toward a shared reference first). Adding
    a very subtle temporal grain on top is an old, cheap color-grading trick — clips from
    different source cameras read as "one camera" far more convincingly with a shared grain pass
    than with color-matching alone."""
    grade = (
        f"eq=contrast={SHARED_GRADE_CONTRAST}:saturation={SHARED_GRADE_SATURATION}:"
        f"brightness={SHARED_GRADE_BRIGHTNESS},curves=preset={SHARED_GRADE_CURVES_PRESET}"
    )
    if add_grain:
        grade += f",noise=alls={GRAIN_STRENGTH}:allf=t"
    return grade


# ---------------------------------------------------------------------------
# Phase 6/11: quality presets — bundles encode speed/quality (x264-style -preset/-crf) into
# three named presets rather than exposing a raw CRF number. Fast/Balanced/Professional also
# seed transition_duration/motion/color-grade WebUI defaults (see webui/Main.py), but those stay
# independently overridable VideoParams fields; encode quality has no other control surface, so
# it's driven directly by VideoParams.video_quality_preset at every encode call site.
# ---------------------------------------------------------------------------

QUALITY_PRESET_FAST = "Fast"
QUALITY_PRESET_BALANCED = "Balanced"
QUALITY_PRESET_PROFESSIONAL = "Professional"

# x264/x265 preset names trade encode time for compression efficiency at a given CRF; CRF trades
# file size for perceptual quality (lower = better, roughly +/-3 doubles/halves encode time).
# "medium"/23 matches libx264's own upstream defaults — Balanced is a no-op vs. today's
# pre-Phase-6 behavior, only Fast/Professional actually change anything.
_ENCODE_QUALITY_SETTINGS = {
    QUALITY_PRESET_FAST: {"preset": "veryfast", "crf": "26"},
    QUALITY_PRESET_BALANCED: {"preset": "medium", "crf": "23"},
    QUALITY_PRESET_PROFESSIONAL: {"preset": "slow", "crf": "19"},
}


def get_encode_quality_settings(quality_preset: str) -> Tuple[str, str]:
    """Returns (x264-style preset, crf) for quality_preset, falling back to Balanced's settings
    for an unrecognized value (e.g. None from an older saved VideoParams)."""
    settings = _ENCODE_QUALITY_SETTINGS.get(
        quality_preset, _ENCODE_QUALITY_SETTINGS[QUALITY_PRESET_BALANCED]
    )
    return settings["preset"], settings["crf"]


def build_encode_quality_args(quality_preset: str) -> List[str]:
    """-preset/-crf ffmpeg args for a raw subprocess ffmpeg command (video.py's concat
    functions). MoviePy's own write_videofile call sites use get_encode_quality_settings
    directly instead, since MoviePy already has its own preset= kwarg plus ffmpeg_params for
    anything else — see _write_videofile_with_codec_fallback's call sites."""
    preset, crf = get_encode_quality_settings(quality_preset)
    return ["-preset", preset, "-crf", crf]


# ---------------------------------------------------------------------------
# Phase 5: audio mastering — loudness normalization, limiter, BGM ducking
# ---------------------------------------------------------------------------

# -14 LUFS integrated loudness is a common target for mobile/social short-form video (louder
# than streaming music's -14 to -16 LUFS convention would be too hot; broadcast's -23/-24 LUFS
# would read as too quiet on a phone speaker in a noisy environment).
LOUDNORM_TARGET_I = -14.0
LOUDNORM_TARGET_TP = -1.5
LOUDNORM_TARGET_LRA = 11.0
# The brick-wall ceiling for the safety limiter chained after loudnorm — deliberately a little
# under loudnorm's own TP target so the limiter is a backstop for measurement error, not doing
# the primary peak control itself.
LIMITER_CEILING_DB = -1.0

_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)


def _db_to_linear(db: float) -> float:
    return 10 ** (db / 20)


def build_loudnorm_measure_filter(
    target_i: float = LOUDNORM_TARGET_I,
    target_tp: float = LOUDNORM_TARGET_TP,
    target_lra: float = LOUDNORM_TARGET_LRA,
) -> str:
    """First pass: measure-only loudnorm, printing EBU R128 stats as JSON to stderr for
    parse_loudnorm_measurement() to consume. Two-pass loudnorm is meaningfully more accurate
    than single-pass — the second pass corrects for the first pass's own measurement instead of
    normalizing blind."""
    return f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:print_format=json"


def parse_loudnorm_measurement(ffmpeg_stderr: str) -> dict[str, Any] | None:
    """Extracts the JSON block ffmpeg's loudnorm measure pass prints to stderr (values are
    JSON strings, e.g. "-21.75", not numbers — ffmpeg's own quirk, harmless since
    build_loudnorm_apply_filter just interpolates them back into another filter string).
    Returns None if the expected block isn't found (e.g. a near-silent or malformed input) —
    the caller falls back to single-pass normalization rather than failing the whole render
    over a mastering step."""
    match = _LOUDNORM_JSON_RE.search(ffmpeg_stderr)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def build_loudnorm_apply_filter(
    measured: dict[str, Any] | None,
    target_i: float = LOUDNORM_TARGET_I,
    target_tp: float = LOUDNORM_TARGET_TP,
    target_lra: float = LOUDNORM_TARGET_LRA,
    limiter_ceiling_db: float = LIMITER_CEILING_DB,
) -> str:
    """Second pass: applies loudnorm using the first pass's measured values when available,
    falling back to single-pass mode otherwise. Always chains a brick-wall alimiter afterwards
    so normalization can never introduce clipping, regardless of measurement accuracy — this is
    the "safety limiter" half of Phase 5, applied unconditionally rather than only when
    ducking/normalization actually pushed something hot.

    print_format=json (not summary): the Render Quality Report (roadmap Phase 10) parses this
    same pass's own stderr via parse_loudnorm_measurement() to read back the achieved output_i —
    the "did mastering actually land near target?" number — for free, no extra measurement pass
    needed."""
    if measured:
        loudnorm = (
            f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:"
            f"measured_I={measured['input_i']}:measured_TP={measured['input_tp']}:"
            f"measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}:"
            f"offset={measured.get('target_offset', 0)}:linear=true:print_format=json"
        )
    else:
        loudnorm = f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:print_format=json"
    limiter = f"alimiter=limit={_db_to_linear(limiter_ceiling_db):.6f}"
    return f"{loudnorm},{limiter}"


def merge_speech_windows(
    windows: Sequence[Tuple[float, float]], min_gap_seconds: float = 0.4
) -> List[Tuple[float, float]]:
    """Merges adjacent/overlapping narration windows (e.g. per-line subtitle cue timings) into
    continuous spans, closing any gap shorter than min_gap_seconds. A word-or-two micro-pause
    between subtitle cues shouldn't cause the background music to visibly swell and duck again
    a fraction of a second later — only a real pause between sentences/paragraphs should."""
    if not windows:
        return []
    sorted_windows = sorted(windows)
    merged = [tuple(sorted_windows[0])]
    for start, end in sorted_windows[1:]:
        last_start, last_end = merged[-1]
        if start - last_end <= min_gap_seconds:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def build_ducking_filter(
    speech_windows: Sequence[Tuple[float, float]], duck_level: float = 0.35
) -> str:
    """Builds a BGM audio-filter string that reduces volume to duck_level during each
    [start, end) window (typically narration spans, pre-merged via merge_speech_windows) and
    leaves it at full volume everywhere else — an editor's ear reads a music bed that swells in
    the gaps between sentences as far more intentional than one at a single flat level under
    the entire narration. Returns "" for no windows (nothing to duck against, e.g. subtitles
    disabled), which the caller treats as "skip ducking, keep the flat bgm_volume behavior."
    """
    if not speech_windows:
        return ""
    clauses = [
        f"volume=volume={duck_level}:enable='between(t,{start:.3f},{end:.3f})'"
        for start, end in speech_windows
    ]
    return ",".join(clauses)


# ---------------------------------------------------------------------------
# Phase 7: pacing variation — randomizes each clip's hold length around a configured average
# instead of every clip landing at exactly the same duration, breaking the metronomic "every cut
# is exactly N seconds" rhythm real edited video doesn't have.
# ---------------------------------------------------------------------------

PACING_VARIATION = 0.3
_MIN_CLIP_HOLD_SECONDS = 0.5


def pick_clip_hold_duration(
    average_duration: float,
    rng: random.Random | None = None,
    variation: float = PACING_VARIATION,
) -> float:
    """Returns one clip's hold length, randomized within +/-variation of average_duration —
    e.g. variation=0.3 (the default) picks uniformly from [0.7, 1.3] * average_duration. Never
    returns less than _MIN_CLIP_HOLD_SECONDS, even at the extreme low end of the random range or
    for a tiny average_duration."""
    rng = rng or random
    factor = rng.uniform(1 - variation, 1 + variation)
    return max(average_duration * factor, _MIN_CLIP_HOLD_SECONDS)
