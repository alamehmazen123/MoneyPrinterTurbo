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


if __name__ == "__main__":
    unittest.main()
