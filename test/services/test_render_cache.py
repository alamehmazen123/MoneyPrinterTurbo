import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services import render_cache


class TestComputeCacheKey(unittest.TestCase):
    """compute_cache_key() — video-quality roadmap Release 4, Phase 17's render cache key."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.source_path = os.path.join(self.temp_dir.name, "source.mp4")
        Path(self.source_path).write_bytes(b"fake source video")
        self.base_kwargs = dict(
            source_file_path=self.source_path,
            start_time=0.0,
            end_time=3.0,
            video_width=1080,
            video_height=1920,
            normalized_clip_speed=1.0,
            max_clip_duration=5.0,
            cartoon_style=None,
            motion_enabled=True,
            color_grade_enabled=True,
            quality_preset="Balanced",
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_same_inputs_produce_the_same_key(self):
        key_a = render_cache.compute_cache_key(**self.base_kwargs)
        key_b = render_cache.compute_cache_key(**self.base_kwargs)
        self.assertEqual(key_a, key_b)

    def test_different_start_time_produces_a_different_key(self):
        key_a = render_cache.compute_cache_key(**self.base_kwargs)
        key_b = render_cache.compute_cache_key(**{**self.base_kwargs, "start_time": 1.0})
        self.assertNotEqual(key_a, key_b)

    def test_different_motion_flag_produces_a_different_key(self):
        key_a = render_cache.compute_cache_key(**self.base_kwargs)
        key_b = render_cache.compute_cache_key(
            **{**self.base_kwargs, "motion_enabled": False}
        )
        self.assertNotEqual(key_a, key_b)

    def test_different_cartoon_style_produces_a_different_key(self):
        key_a = render_cache.compute_cache_key(**self.base_kwargs)
        key_b = render_cache.compute_cache_key(
            **{**self.base_kwargs, "cartoon_style": "classic"}
        )
        self.assertNotEqual(key_a, key_b)

    def test_modified_source_file_produces_a_different_key(self):
        key_a = render_cache.compute_cache_key(**self.base_kwargs)
        # Simulate the source being re-downloaded/replaced at the same path: size+mtime change.
        Path(self.source_path).write_bytes(b"a different, longer fake source video")
        os.utime(self.source_path, (2_000_000_000.0, 2_000_000_000.0))
        key_b = render_cache.compute_cache_key(**self.base_kwargs)
        self.assertNotEqual(key_a, key_b)

    def test_missing_source_file_does_not_raise(self):
        kwargs = {**self.base_kwargs, "source_file_path": "/nonexistent/source.mp4"}
        key = render_cache.compute_cache_key(**kwargs)
        self.assertIsInstance(key, str)
        self.assertEqual(len(key), 32)


class TestRenderCacheStoreAndGet(unittest.TestCase):
    """store_cached_clip() / get_cached_clip() — round-trip and failure-degrades-to-None."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.temp_dir.name) / "cache_render"
        self.storage_patch = patch.object(
            render_cache.utils, "storage_dir", return_value=str(self.cache_dir)
        )
        self.storage_patch.start()

        self.rendered_dir = tempfile.TemporaryDirectory()
        self.rendered_path = os.path.join(self.rendered_dir.name, "rendered-clip.mp4")
        Path(self.rendered_path).write_bytes(b"rendered clip bytes")

    def tearDown(self):
        self.storage_patch.stop()
        self.temp_dir.cleanup()
        self.rendered_dir.cleanup()

    def test_get_returns_none_on_a_miss(self):
        self.assertIsNone(render_cache.get_cached_clip("a" * 32))

    def test_store_then_get_round_trips(self):
        key = "b" * 32
        render_cache.store_cached_clip(
            key, rendered_path=self.rendered_path, duration=4.5, width=1080, height=1920
        )

        cached = render_cache.get_cached_clip(key)

        self.assertIsNotNone(cached)
        self.assertEqual(cached.duration, 4.5)
        self.assertEqual(cached.width, 1080)
        self.assertEqual(cached.height, 1920)
        self.assertEqual(Path(cached.file_path).read_bytes(), b"rendered clip bytes")

    def test_get_returns_none_when_metadata_is_missing(self):
        key = "c" * 32
        os.makedirs(self.cache_dir, exist_ok=True)
        # Clip file exists but its .json sidecar doesn't — an incomplete/corrupted entry.
        Path(self.cache_dir / f"clip-{key}.mp4").write_bytes(b"orphan clip")
        self.assertIsNone(render_cache.get_cached_clip(key))

    def test_get_returns_none_when_metadata_is_corrupt(self):
        key = "d" * 32
        os.makedirs(self.cache_dir, exist_ok=True)
        Path(self.cache_dir / f"clip-{key}.mp4").write_bytes(b"clip bytes")
        Path(self.cache_dir / f"clip-{key}.json").write_text("not valid json", encoding="utf-8")
        self.assertIsNone(render_cache.get_cached_clip(key))

    def test_get_touches_mtime_on_hit(self):
        key = "e" * 32
        render_cache.store_cached_clip(
            key, rendered_path=self.rendered_path, duration=1.0, width=100, height=200
        )
        clip_path = self.cache_dir / f"clip-{key}.mp4"
        os.utime(clip_path, (1_000_000_000.0, 1_000_000_000.0))

        with patch.object(render_cache.time, "time", return_value=2_000_000_000.0):
            render_cache.get_cached_clip(key)

        self.assertGreater(os.stat(clip_path).st_mtime, 1_500_000_000.0)

    def test_store_failure_does_not_raise(self):
        # rendered_path doesn't exist -> shutil.copy2 raises internally; store_cached_clip must
        # swallow it, matching this module's "cache write failure never breaks the render"
        # philosophy.
        render_cache.store_cached_clip(
            "f" * 32,
            rendered_path="/nonexistent/rendered.mp4",
            duration=1.0,
            width=100,
            height=200,
        )
        self.assertIsNone(render_cache.get_cached_clip("f" * 32))


class TestAutomaticRenderCacheCleanup(unittest.TestCase):
    """maybe_auto_clean_render_cache() — throttled auto-eviction, mirroring
    cache_manager.maybe_auto_clean_video_cache()'s own throttle pattern."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.temp_dir.name)
        self.storage_patch = patch.object(
            render_cache.utils, "storage_dir", return_value=str(self.cache_dir)
        )
        self.storage_patch.start()
        render_cache._last_auto_cleanup_monotonic = None

    def tearDown(self):
        self.storage_patch.stop()
        self.temp_dir.cleanup()
        render_cache._last_auto_cleanup_monotonic = None

    def _create_pair(self, digest: str, mtime: float) -> tuple[Path, Path]:
        clip_path = self.cache_dir / f"clip-{digest}.mp4"
        meta_path = self.cache_dir / f"clip-{digest}.json"
        clip_path.write_bytes(b"x")
        meta_path.write_text(json.dumps({"duration": 1, "width": 1, "height": 1}))
        os.utime(clip_path, (mtime, mtime))
        os.utime(meta_path, (mtime, mtime))
        return clip_path, meta_path

    def test_first_call_deletes_files_older_than_default_threshold(self):
        now = 2_000_000_000.0
        old_clip, old_meta = self._create_pair("a" * 32, now - 40 * 86400)
        recent_clip, recent_meta = self._create_pair("b" * 32, now - 2 * 86400)

        with patch.object(render_cache.time, "time", return_value=now):
            render_cache.maybe_auto_clean_render_cache()

        self.assertFalse(old_clip.exists())
        self.assertFalse(old_meta.exists())
        self.assertTrue(recent_clip.exists())
        self.assertTrue(recent_meta.exists())

    def test_second_call_within_throttle_window_does_nothing(self):
        now = 2_000_000_000.0
        old_clip, _ = self._create_pair("a" * 32, now - 40 * 86400)

        with patch.object(render_cache.time, "time", return_value=now):
            render_cache.maybe_auto_clean_render_cache()
            # Recreate the file to prove a second call within the window doesn't re-scan.
            old_clip.write_bytes(b"x")
            os.utime(old_clip, (now - 40 * 86400, now - 40 * 86400))
            render_cache.maybe_auto_clean_render_cache()

        self.assertTrue(old_clip.exists())

    def test_unknown_files_are_never_touched(self):
        now = 2_000_000_000.0
        unknown = self.cache_dir / "not-a-cache-file.mp4"
        unknown.write_bytes(b"user file")
        os.utime(unknown, (now - 40 * 86400, now - 40 * 86400))

        with patch.object(render_cache.time, "time", return_value=now):
            render_cache.maybe_auto_clean_render_cache()

        self.assertTrue(unknown.exists())

    def test_missing_cache_directory_does_not_raise(self):
        shutil_missing_dir = self.cache_dir / "does-not-exist-yet"
        with patch.object(
            render_cache.utils, "storage_dir", return_value=str(shutil_missing_dir)
        ):
            render_cache.maybe_auto_clean_render_cache()


if __name__ == "__main__":
    unittest.main()
