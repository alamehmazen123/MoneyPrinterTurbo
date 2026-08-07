"""
Tests for app/services/project_manager.py — ProjectManager is the only code allowed to touch a
task's project.json (see the approved Part-2 plan). Covers: atomic save survives a simulated
crash mid-write, schema_version/project_revision independence, operation-log append/restore,
clip update/reorder, the render-before-commit transactionality contract (commit_export must
never be called before a render succeeds — tested here as "commit_export is what mutates state,
nothing else does"), and the cross-process edit lock.
"""
from __future__ import annotations

import os
import shutil
import time
import unittest
from unittest.mock import patch

from app.services.project_manager import ProjectManager
from app.utils import utils


def _init_project(pm: ProjectManager, clips=None) -> dict:
    return pm.initialize(
        audio_original="audio/original.mp3",
        audio_working="audio/working.mp3",
        audio_duration=15.0,
        subtitle_path="subtitles/subtitle.srt",
        clips=clips
        if clips is not None
        else [
            {
                "id": "clip-a",
                "file": "clips/clip-001.mp4",
                "search_term": "doctor using tablet",
                "provider": "pexels",
                "duration": 3.0,
                "timeline_start": 0.0,
                "timeline_end": 3.0,
            },
            {
                "id": "clip-b",
                "file": "clips/clip-002.mp4",
                "search_term": "hospital hallway",
                "provider": "pexels",
                "duration": 4.0,
                "timeline_start": 3.0,
                "timeline_end": 7.0,
            },
        ],
        export_path="exports/final_v1.mp4",
    )


class TestProjectManager(unittest.TestCase):
    def setUp(self):
        self.task_id = f"pm-test-{self._testMethodName}"
        self.pm = ProjectManager(self.task_id)

    def tearDown(self):
        shutil.rmtree(self.pm.task_dir, ignore_errors=True)

    def test_initialize_creates_project_at_revision_zero(self):
        project = _init_project(self.pm)

        self.assertEqual(project["schema_version"], 1)
        self.assertEqual(project["project_revision"], 0)
        self.assertEqual(project["exports"], ["exports/final_v1.mp4"])
        self.assertTrue(self.pm.exists())

    def test_load_raises_when_no_project_exists(self):
        with self.assertRaises(FileNotFoundError):
            self.pm.load()

    def test_schema_version_and_project_revision_are_independent(self):
        # This is the whole point of splitting them (design review): schema_version is a JSON
        # *format* concern and must not change just because the user made edits.
        _init_project(self.pm)
        self.pm.commit_export("exports/final_v2.mp4", "edit_subtitle", {"cue_index": 0})

        project = self.pm.load()
        self.assertEqual(project["schema_version"], 1)
        self.assertEqual(project["project_revision"], 1)

    def test_save_is_atomic_and_never_leaves_the_project_corrupt(self):
        """Simulates a crash mid-write: os.replace() is the last step, so if the process dies
        before it, the original project.json (or no file at all) must still be intact/loadable
        — never a truncated .tmp masquerading as the real file."""
        _init_project(self.pm)
        original = self.pm.load()

        with patch("os.replace", side_effect=OSError("simulated crash before replace")):
            with self.assertRaises(OSError):
                self.pm.commit_export("exports/final_v2.mp4", "edit_subtitle", {})

        # project.json must be exactly what it was before the failed write — not corrupted,
        # not partially updated.
        self.assertEqual(self.pm.load(), original)
        # The failed attempt must not have bumped the revision or appended an export.
        self.assertEqual(self.pm.load()["project_revision"], 0)

    def test_commit_export_bumps_revision_and_appends_export(self):
        _init_project(self.pm)

        project = self.pm.commit_export(
            "exports/final_v2.mp4", "replace_clip", {"clip_id": "clip-a"}
        )

        self.assertEqual(project["project_revision"], 1)
        self.assertEqual(
            project["exports"], ["exports/final_v1.mp4", "exports/final_v2.mp4"]
        )
        self.assertEqual(self.pm.get_latest_export(), "exports/final_v2.mp4")

    def test_commit_export_appends_readable_history_entry(self):
        _init_project(self.pm)
        self.pm.commit_export(
            "exports/final_v2.mp4",
            "replace_clip",
            {"clip_id": "clip-a", "from_term": "doctor", "to_term": "nurse"},
        )

        history = self.pm.get_history()
        self.assertEqual(len(history), 2)  # "generated" + "replace_clip"
        self.assertEqual(history[0]["operation"], "generated")
        self.assertEqual(history[1]["operation"], "replace_clip")
        self.assertEqual(history[1]["revision"], 1)
        self.assertEqual(history[1]["detail"]["to_term"], "nurse")

    def test_get_clip_returns_none_for_unknown_id(self):
        _init_project(self.pm)
        self.assertIsNone(self.pm.get_clip("does-not-exist"))

    def test_update_clip_raises_for_unknown_id(self):
        _init_project(self.pm)
        with self.assertRaises(ValueError):
            self.pm.update_clip("does-not-exist", search_term="x")

    def test_update_clip_does_not_bump_revision_by_itself(self):
        # update_clip is an in-memory field update only — the plan's transactionality fix
        # requires commit_export to be the sole revision-bumping step, called only after a
        # render succeeds. If update_clip alone bumped the revision, a failed render after it
        # would leave project.json pointing at a clip file that was never actually written.
        _init_project(self.pm)
        self.pm.update_clip("clip-a", search_term="surgeon")
        self.assertEqual(self.pm.load()["project_revision"], 0)
        self.assertEqual(self.pm.get_clip("clip-a")["search_term"], "surgeon")

    def test_reorder_swaps_clips_and_recomputes_timeline(self):
        _init_project(self.pm)

        project = self.pm.reorder("clip-b", "up")

        order = [c["id"] for c in project["clips"]]
        self.assertEqual(order, ["clip-b", "clip-a"])
        clip_b = next(c for c in project["clips"] if c["id"] == "clip-b")
        clip_a = next(c for c in project["clips"] if c["id"] == "clip-a")
        self.assertEqual((clip_b["timeline_start"], clip_b["timeline_end"]), (0.0, 4.0))
        self.assertEqual((clip_a["timeline_start"], clip_a["timeline_end"]), (4.0, 7.0))
        # Individual clip durations must be unchanged — reordering is duration-preserving.
        self.assertEqual(clip_a["duration"], 3.0)
        self.assertEqual(clip_b["duration"], 4.0)

    def test_reorder_past_the_start_raises(self):
        _init_project(self.pm)
        with self.assertRaises(ValueError):
            self.pm.reorder("clip-a", "up")

    def test_reorder_past_the_end_raises(self):
        _init_project(self.pm)
        with self.assertRaises(ValueError):
            self.pm.reorder("clip-b", "down")

    def test_reorder_unknown_clip_raises(self):
        _init_project(self.pm)
        with self.assertRaises(ValueError):
            self.pm.reorder("does-not-exist", "up")

    def test_undo_last_edit_restores_prior_clip_state_and_export(self):
        _init_project(self.pm)
        self.pm.update_clip("clip-a", search_term="surgeon")
        self.pm.commit_export(
            "exports/final_v2.mp4", "replace_clip", {"clip_id": "clip-a"}
        )

        restored = self.pm.undo_last_edit()

        self.assertEqual(restored["project_revision"], 0)
        self.assertEqual(self.pm.get_clip("clip-a")["search_term"], "doctor using tablet")
        self.assertEqual(self.pm.get_latest_export(), "exports/final_v1.mp4")

    def test_undo_with_nothing_to_undo_raises(self):
        _init_project(self.pm)
        with self.assertRaises(ValueError):
            self.pm.undo_last_edit()

    def test_restore_revision_missing_snapshot_raises(self):
        _init_project(self.pm)
        with self.assertRaises(FileNotFoundError):
            self.pm.restore_revision(99)

    def test_multi_action_batch_undoes_as_a_single_step(self):
        """A batch edit (§E of the plan) snapshots history once per *request*, not once per
        action — so undo after a 3-clip batch must revert all 3 in one step, not one at a time."""
        _init_project(self.pm)
        self.pm.update_clip("clip-a", search_term="surgeon")
        self.pm.update_clip("clip-b", search_term="ambulance")
        self.pm.commit_export(
            "exports/final_v2.mp4",
            "batch_edit",
            {"actions": [{"clip_id": "clip-a"}, {"clip_id": "clip-b"}]},
        )

        self.pm.undo_last_edit()

        self.assertEqual(self.pm.get_clip("clip-a")["search_term"], "doctor using tablet")
        self.assertEqual(self.pm.get_clip("clip-b")["search_term"], "hospital hallway")

    def test_lock_prevents_second_acquire(self):
        self.assertFalse(self.pm.is_locked())
        self.assertTrue(self.pm.acquire_lock())
        self.assertTrue(self.pm.is_locked())
        self.assertFalse(self.pm.acquire_lock())

    def test_release_lock_allows_reacquire(self):
        self.pm.acquire_lock()
        self.pm.release_lock()
        self.assertFalse(self.pm.is_locked())
        self.assertTrue(self.pm.acquire_lock())

    def test_release_lock_when_not_locked_does_not_raise(self):
        self.pm.release_lock()  # no prior acquire_lock() call

    def test_stale_lock_is_treated_as_unlocked_and_can_be_broken(self):
        self.pm.acquire_lock()
        # Simulate a crashed edit: back-date the lock file past the staleness window.
        stale_time = time.time() - 700
        os.utime(self.pm.lock_path, (stale_time, stale_time))

        self.assertFalse(self.pm.is_locked())
        self.assertTrue(self.pm.acquire_lock())

    def test_get_subtitle_path_joins_task_dir(self):
        _init_project(self.pm)
        expected = os.path.join(self.pm.task_dir, "subtitles/subtitle.srt")
        self.assertEqual(self.pm.get_subtitle_path(), expected)

    def test_get_history_returns_empty_list_when_no_project_yet(self):
        self.assertEqual(self.pm.get_history(), [])
