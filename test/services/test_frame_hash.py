import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.services.utils import frame_hash


def _random_frame(seed, width=300, height=200):
    rng = np.random.default_rng(seed)
    return rng.integers(0, 255, (height, width, 3), dtype=np.uint8)


class TestComputeFrameHash(unittest.TestCase):
    def test_identical_frames_hash_identically(self):
        frame = _random_frame(0)
        self.assertEqual(
            frame_hash.compute_frame_hash(frame),
            frame_hash.compute_frame_hash(frame.copy()),
        )

    def test_returns_an_integer_within_the_expected_bit_width(self):
        frame = _random_frame(1)
        result = frame_hash.compute_frame_hash(frame, hash_size=8)
        self.assertIsInstance(result, int)
        self.assertGreaterEqual(result, 0)
        self.assertLess(result, 1 << 64)

    def test_smaller_hash_size_produces_a_narrower_hash(self):
        frame = _random_frame(2)
        result = frame_hash.compute_frame_hash(frame, hash_size=4)
        self.assertLess(result, 1 << 16)


class TestHammingDistance(unittest.TestCase):
    def test_identical_hashes_have_zero_distance(self):
        self.assertEqual(frame_hash.hamming_distance(0b1010, 0b1010), 0)

    def test_counts_differing_bits(self):
        self.assertEqual(frame_hash.hamming_distance(0b0000, 0b1111), 4)
        self.assertEqual(frame_hash.hamming_distance(0b1010, 0b0101), 4)

    def test_is_symmetric(self):
        a, b = 0b110010, 0b011101
        self.assertEqual(
            frame_hash.hamming_distance(a, b), frame_hash.hamming_distance(b, a)
        )


class TestNearDuplicateDetection(unittest.TestCase):
    def test_identical_frames_are_near_duplicates(self):
        frame = _random_frame(3)
        hash_a = frame_hash.compute_frame_hash(frame)
        hash_b = frame_hash.compute_frame_hash(frame.copy())
        self.assertTrue(frame_hash.is_near_duplicate(hash_a, hash_b))

    def test_slightly_noisy_frame_is_still_a_near_duplicate(self):
        rng = np.random.default_rng(4)
        frame = _random_frame(4)
        noisy = np.clip(
            frame.astype(int) + rng.integers(-5, 5, frame.shape), 0, 255
        ).astype(np.uint8)
        hash_a = frame_hash.compute_frame_hash(frame)
        hash_b = frame_hash.compute_frame_hash(noisy)
        self.assertTrue(frame_hash.is_near_duplicate(hash_a, hash_b))

    def test_distinct_random_frames_are_not_near_duplicates(self):
        hash_a = frame_hash.compute_frame_hash(_random_frame(10))
        hash_b = frame_hash.compute_frame_hash(_random_frame(20))
        self.assertFalse(frame_hash.is_near_duplicate(hash_a, hash_b))

    def test_respects_a_custom_threshold(self):
        rng = np.random.default_rng(5)
        frame = _random_frame(5)
        noisy = np.clip(
            frame.astype(int) + rng.integers(-5, 5, frame.shape), 0, 255
        ).astype(np.uint8)
        hash_a = frame_hash.compute_frame_hash(frame)
        hash_b = frame_hash.compute_frame_hash(noisy)
        distance = frame_hash.hamming_distance(hash_a, hash_b)
        self.assertTrue(frame_hash.is_near_duplicate(hash_a, hash_b, threshold=distance))
        if distance > 0:
            self.assertFalse(
                frame_hash.is_near_duplicate(hash_a, hash_b, threshold=distance - 1)
            )


if __name__ == "__main__":
    unittest.main()
