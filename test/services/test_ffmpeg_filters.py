import random
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.services.utils import ffmpeg_filters as ff


class TestPickBoundaryTransitions(unittest.TestCase):
    def test_returns_one_transition_per_boundary(self):
        transitions = ff.pick_boundary_transitions("Shuffle", 5, rng=random.Random(1))
        self.assertEqual(len(transitions), 5)
        self.assertTrue(all(t in ff.SHUFFLE_XFADE_POOL for t in transitions))

    def test_zero_boundaries_returns_empty(self):
        self.assertEqual(ff.pick_boundary_transitions("Shuffle", 0), [])

    def test_fixed_mode_only_picks_from_its_own_set(self):
        transitions = ff.pick_boundary_transitions("ZoomIn", 4, rng=random.Random(2))
        self.assertTrue(all(t == ff.XFADE_ZOOM_IN for t in transitions))

    def test_slide_mode_varies_direction_but_stays_within_slide_set(self):
        transitions = ff.pick_boundary_transitions("SlideIn", 6, rng=random.Random(3))
        self.assertTrue(all(t in ff._SLIDE_DIRECTIONS for t in transitions))

    def test_never_repeats_the_immediately_preceding_choice(self):
        # A fixed seed that would otherwise re-pick the same value back-to-back for a
        # single-option pool (FadeIn) is not a repetition risk; test the rule against a
        # multi-option pool (Shuffle) across many boundaries and many seeds instead.
        for seed in range(20):
            transitions = ff.pick_boundary_transitions(
                "Shuffle", 10, rng=random.Random(seed)
            )
            for previous, current in zip(transitions, transitions[1:]):
                self.assertNotEqual(
                    previous, current, f"seed={seed}, sequence={transitions}"
                )

    def test_unrecognized_mode_falls_back_to_shuffle_pool(self):
        transitions = ff.pick_boundary_transitions("None", 3, rng=random.Random(4))
        self.assertTrue(all(t in ff.SHUFFLE_XFADE_POOL for t in transitions))


class TestClampTransitionDurations(unittest.TestCase):
    def test_uses_requested_duration_when_clips_are_long_enough(self):
        result = ff.clamp_transition_durations([5.0, 5.0, 5.0], 0.35)
        self.assertEqual(result, [0.35, 0.35])

    def test_clamps_to_40_percent_of_the_shorter_adjacent_clip(self):
        # boundary 0: min(1.0, 5.0) * 0.4 = 0.4 -> below requested 0.5, so clamp to 0.4
        result = ff.clamp_transition_durations([1.0, 5.0], 0.5)
        self.assertAlmostEqual(result[0], 0.4)

    def test_returns_zero_for_a_boundary_too_short_for_the_minimum(self):
        # Both clips tiny: 40% of the shorter one falls under the minimum floor.
        result = ff.clamp_transition_durations([0.15, 0.15], 0.35)
        self.assertEqual(result, [0.0])

    def test_one_entry_per_boundary_not_per_clip(self):
        result = ff.clamp_transition_durations([2.0, 3.0, 4.0, 5.0], 0.3)
        self.assertEqual(len(result), 3)


class TestBuildXfadeFilterComplex(unittest.TestCase):
    def test_single_clip_returns_trivial_passthrough(self):
        graph, label = ff.build_xfade_filter_complex([5.0], [], [])
        self.assertEqual(label, "vout")
        self.assertIn("[0:v]", graph)
        self.assertIn("[vout]", graph)

    def test_two_clips_builds_one_xfade_call(self):
        graph, label = ff.build_xfade_filter_complex([4.0, 6.0], ["fade"], [0.35])
        self.assertEqual(label, "vout")
        self.assertEqual(graph.count("xfade="), 1)
        self.assertIn("[0:v][1:v]xfade=transition=fade:duration=0.350:offset=3.650[vout]", graph)

    def test_three_clips_chains_two_xfades_with_correct_offsets(self):
        # clip durations 4, 6, 5; transition duration 0.35 at every boundary.
        # boundary 1: offset = 4 - 0.35 = 3.65; accumulated after = 4 + 6 - 0.35 = 9.65
        # boundary 2: offset = 9.65 - 0.35 = 9.30
        graph, label = ff.build_xfade_filter_complex(
            [4.0, 6.0, 5.0], ["fade", "slideleft"], [0.35, 0.35]
        )
        self.assertEqual(label, "vout")
        self.assertEqual(graph.count("xfade="), 2)
        self.assertIn("[0:v][1:v]xfade=transition=fade:duration=0.350:offset=3.650[vxf1]", graph)
        self.assertIn(
            "[vxf1][2:v]xfade=transition=slideleft:duration=0.350:offset=9.300[vout]", graph
        )

    def test_zero_duration_boundary_still_produces_a_valid_xfade_call(self):
        # A boundary clamped to 0.0 (clips too short) must still appear as an ordinary xfade
        # with duration=0 — ffmpeg treats that as a hard cut, keeping one uniform filter graph
        # instead of needing a mixed xfade/demuxer-concat code path.
        graph, _ = ff.build_xfade_filter_complex([4.0, 6.0], ["fade"], [0.0])
        self.assertIn("duration=0.000", graph)

    def test_mismatched_transition_list_length_raises(self):
        with self.assertRaises(ValueError):
            ff.build_xfade_filter_complex([4.0, 6.0, 5.0], ["fade"], [0.35, 0.35])

    def test_empty_durations_raises(self):
        with self.assertRaises(ValueError):
            ff.build_xfade_filter_complex([], [], [])

    def test_output_label_never_appears_with_stray_brackets(self):
        graph, label = ff.build_xfade_filter_complex(
            [4.0, 6.0, 5.0], ["fade", "dissolve"], [0.35, 0.35]
        )
        self.assertNotIn("[[", graph)
        self.assertFalse(label.startswith("["))
        self.assertFalse(label.endswith("]"))

    def test_filter_graph_is_valid_ffmpeg_filtergraph_syntax_shape(self):
        # Not a real ffmpeg invocation (no subprocess in a unit test) — just a structural
        # sanity check that every filter clause matches ffmpeg's documented xfade grammar.
        graph, _ = ff.build_xfade_filter_complex(
            [4.0, 6.0, 5.0, 3.0], ["fade", "dissolve", "zoomin"], [0.35, 0.35, 0.3]
        )
        clauses = graph.split(";")
        self.assertEqual(len(clauses), 3)
        pattern = re.compile(
            r"^\[[\w:]+\]\[\w+:v\]xfade=transition=\w+:duration=\d+\.\d{3}:offset=\d+\.\d{3}\[\w+\]$"
        )
        for clause in clauses:
            self.assertRegex(clause, pattern)


class TestAppendOutputFilter(unittest.TestCase):
    def test_falsy_extra_filter_returns_input_unchanged(self):
        graph, label = ff.append_output_filter("[0:v]null[vout]", "vout", "")
        self.assertEqual(graph, "[0:v]null[vout]")
        self.assertEqual(label, "vout")

    def test_chains_extra_filter_onto_final_label(self):
        graph, label = ff.append_output_filter(
            "[0:v][1:v]xfade=transition=fade:duration=0.350:offset=3.650[vout]",
            "vout",
            "eq=contrast=1.08",
        )
        self.assertEqual(label, "vout_graded")
        self.assertIn(";[vout]eq=contrast=1.08[vout_graded]", graph)
        # Original graph content must survive untouched, just extended.
        self.assertTrue(
            graph.startswith(
                "[0:v][1:v]xfade=transition=fade:duration=0.350:offset=3.650[vout]"
            )
        )

    def test_new_label_never_collides_with_the_original(self):
        _graph, label = ff.append_output_filter("[0:v]null[vout]", "vout", "eq=contrast=1.1")
        self.assertNotEqual(label, "vout")


class TestBuildSharedGradeFilter(unittest.TestCase):
    def test_includes_the_canva_md_grade_values(self):
        filter_string = ff.build_shared_grade_filter()
        self.assertIn(f"contrast={ff.SHARED_GRADE_CONTRAST}", filter_string)
        self.assertIn(f"saturation={ff.SHARED_GRADE_SATURATION}", filter_string)
        self.assertIn(f"curves=preset={ff.SHARED_GRADE_CURVES_PRESET}", filter_string)

    def test_grain_included_by_default_and_omittable(self):
        with_grain = ff.build_shared_grade_filter()
        without_grain = ff.build_shared_grade_filter(add_grain=False)
        self.assertIn("noise=alls=", with_grain)
        self.assertNotIn("noise=", without_grain)


class TestQualityPresetEncodeSettings(unittest.TestCase):
    def test_fast_is_faster_preset_and_higher_crf_than_balanced(self):
        fast_preset, fast_crf = ff.get_encode_quality_settings(ff.QUALITY_PRESET_FAST)
        balanced_preset, balanced_crf = ff.get_encode_quality_settings(
            ff.QUALITY_PRESET_BALANCED
        )
        self.assertEqual(fast_preset, "veryfast")
        self.assertEqual(balanced_preset, "medium")
        # Higher CRF = lower quality/smaller file = faster encode intent for Fast.
        self.assertGreater(int(fast_crf), int(balanced_crf))

    def test_professional_is_slower_preset_and_lower_crf_than_balanced(self):
        professional_preset, professional_crf = ff.get_encode_quality_settings(
            ff.QUALITY_PRESET_PROFESSIONAL
        )
        _balanced_preset, balanced_crf = ff.get_encode_quality_settings(
            ff.QUALITY_PRESET_BALANCED
        )
        self.assertEqual(professional_preset, "slow")
        self.assertLess(int(professional_crf), int(balanced_crf))

    def test_unrecognized_preset_falls_back_to_balanced(self):
        settings = ff.get_encode_quality_settings("not-a-real-preset")
        self.assertEqual(settings, ff.get_encode_quality_settings(ff.QUALITY_PRESET_BALANCED))

    def test_none_preset_falls_back_to_balanced(self):
        settings = ff.get_encode_quality_settings(None)
        self.assertEqual(settings, ff.get_encode_quality_settings(ff.QUALITY_PRESET_BALANCED))

    def test_build_encode_quality_args_shape(self):
        args = ff.build_encode_quality_args(ff.QUALITY_PRESET_FAST)
        self.assertEqual(args, ["-preset", "veryfast", "-crf", "26"])


class TestLoudnormMeasurement(unittest.TestCase):
    _REAL_FFMPEG_STDERR = """
frame=  132 fps=0.0 q=-0.0 size=N/A time=00:00:03.00 bitrate=N/A speed=43.4x
[Parsed_loudnorm_0 @ 0000022477320940]
{
\t"input_i" : "-21.75",
\t"input_tp" : "-18.06",
\t"input_lra" : "0.00",
\t"input_thresh" : "-31.75",
\t"output_i" : "-13.95",
\t"output_tp" : "-10.27",
\t"output_lra" : "0.00",
\t"output_thresh" : "-23.95",
\t"normalization_type" : "dynamic",
\t"target_offset" : "-0.05"
}
[out#0/null @ 00000224759c34c0] video:0KiB audio:1125KiB
"""

    def test_measure_filter_requests_json_output(self):
        filter_string = ff.build_loudnorm_measure_filter()
        self.assertIn("print_format=json", filter_string)
        self.assertIn(f"I={ff.LOUDNORM_TARGET_I}", filter_string)

    def test_parses_real_ffmpeg_loudnorm_stderr_output(self):
        measured = ff.parse_loudnorm_measurement(self._REAL_FFMPEG_STDERR)
        self.assertIsNotNone(measured)
        self.assertEqual(measured["input_i"], "-21.75")
        self.assertEqual(measured["target_offset"], "-0.05")

    def test_returns_none_when_no_json_block_present(self):
        self.assertIsNone(ff.parse_loudnorm_measurement("some unrelated ffmpeg output"))

    def test_returns_none_on_malformed_json(self):
        self.assertIsNone(
            ff.parse_loudnorm_measurement('{"input_i" : "-21.75", "broken": }')
        )


class TestBuildLoudnormApplyFilter(unittest.TestCase):
    def test_uses_measured_values_when_available(self):
        measured = {
            "input_i": "-21.75",
            "input_tp": "-18.06",
            "input_lra": "0.00",
            "input_thresh": "-31.75",
            "target_offset": "-0.05",
        }
        filter_string = ff.build_loudnorm_apply_filter(measured)
        self.assertIn("measured_I=-21.75", filter_string)
        self.assertIn("measured_TP=-18.06", filter_string)
        self.assertIn("linear=true", filter_string)
        self.assertIn("alimiter=limit=", filter_string)

    def test_falls_back_to_single_pass_when_measurement_missing(self):
        filter_string = ff.build_loudnorm_apply_filter(None)
        self.assertNotIn("measured_I", filter_string)
        self.assertIn(f"I={ff.LOUDNORM_TARGET_I}", filter_string)
        self.assertIn("alimiter=limit=", filter_string)

    def test_limiter_ceiling_is_a_valid_alimiter_linear_range(self):
        # alimiter's `limit` option accepts 0.0625 to 1 (linear amplitude) — a filter string
        # built with a dB ceiling outside that range would silently misbehave in ffmpeg.
        filter_string = ff.build_loudnorm_apply_filter(None, limiter_ceiling_db=-1.0)
        limit_value = float(filter_string.split("alimiter=limit=")[1])
        self.assertGreaterEqual(limit_value, 0.0625)
        self.assertLessEqual(limit_value, 1.0)


class TestMergeSpeechWindows(unittest.TestCase):
    def test_empty_input_returns_empty(self):
        self.assertEqual(ff.merge_speech_windows([]), [])

    def test_single_window_unchanged(self):
        self.assertEqual(ff.merge_speech_windows([(1.0, 2.0)]), [(1.0, 2.0)])

    def test_merges_windows_with_small_gap(self):
        # gap of 0.2s < default 0.4s threshold -> merged into one span
        result = ff.merge_speech_windows([(1.0, 2.0), (2.2, 3.0)])
        self.assertEqual(result, [(1.0, 3.0)])

    def test_keeps_windows_separate_when_gap_is_large(self):
        result = ff.merge_speech_windows([(1.0, 2.0), (5.0, 6.0)])
        self.assertEqual(result, [(1.0, 2.0), (5.0, 6.0)])

    def test_sorts_out_of_order_input(self):
        result = ff.merge_speech_windows([(5.0, 6.0), (1.0, 2.0)])
        self.assertEqual(result, [(1.0, 2.0), (5.0, 6.0)])

    def test_merges_overlapping_windows(self):
        result = ff.merge_speech_windows([(1.0, 3.0), (2.0, 4.0)])
        self.assertEqual(result, [(1.0, 4.0)])

    def test_respects_custom_gap_threshold(self):
        result = ff.merge_speech_windows([(1.0, 2.0), (2.5, 3.0)], min_gap_seconds=0.1)
        self.assertEqual(result, [(1.0, 2.0), (2.5, 3.0)])


class TestPickClipHoldDuration(unittest.TestCase):
    def test_stays_within_the_requested_variation_band(self):
        for seed in range(50):
            duration = ff.pick_clip_hold_duration(5.0, rng=random.Random(seed))
            self.assertGreaterEqual(duration, 5.0 * 0.7 - 1e-9)
            self.assertLessEqual(duration, 5.0 * 1.3 + 1e-9)

    def test_varies_across_calls_rather_than_returning_a_constant(self):
        rng = random.Random(1)
        durations = {ff.pick_clip_hold_duration(5.0, rng=rng) for _ in range(20)}
        self.assertGreater(len(durations), 1)

    def test_never_returns_less_than_the_minimum_floor(self):
        # A tiny average (e.g. a near-exhausted source clip) combined with the low end of the
        # random range must not collapse to a near-zero or negative hold duration.
        duration = ff.pick_clip_hold_duration(0.1, rng=random.Random(2))
        self.assertGreaterEqual(duration, ff._MIN_CLIP_HOLD_SECONDS)

    def test_respects_a_custom_variation_band(self):
        for seed in range(20):
            duration = ff.pick_clip_hold_duration(10.0, rng=random.Random(seed), variation=0.1)
            self.assertGreaterEqual(duration, 10.0 * 0.9 - 1e-9)
            self.assertLessEqual(duration, 10.0 * 1.1 + 1e-9)


class TestBuildDuckingFilter(unittest.TestCase):
    def test_empty_windows_returns_empty_string(self):
        self.assertEqual(ff.build_ducking_filter([]), "")

    def test_one_clause_per_window(self):
        # Naively splitting on "," would wrongly cut inside between(t,a,b)'s own argument
        # list — count filter instances by their shared prefix instead.
        filter_string = ff.build_ducking_filter([(1.0, 2.0), (4.0, 5.5)], duck_level=0.3)
        self.assertEqual(filter_string.count("volume=volume=0.3"), 2)
        self.assertIn("between(t,1.000,2.000)", filter_string)
        self.assertIn("between(t,4.000,5.500)", filter_string)


if __name__ == "__main__":
    unittest.main()
