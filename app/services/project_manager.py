"""
ProjectManager — the only code allowed to read/write a task's project.json (see the approved
plan, Part 2). Centralizes the post-generation Edit feature's per-task state: clips, subtitle
path, audio paths, exports, and history — so the on-disk format is one class's responsibility,
not something every caller (task.py, video.py, llm.py, webui/Main.py) reimplements separately.

Layout under storage/tasks/<task_id>/ (see video.py's combine_videos and task.py's
generate_final_videos for how clips/audio/subtitle get populated):
  project.json              current state — see PROJECT_SCHEMA_VERSION below for the shape
  project.lock               present while an edit is running (see acquire_lock/release_lock)
  history/log.json           append-only operation log — human-readable changelog + undo index
  history/revisions/vN.json  full project.json snapshot as of revision N — restore_revision's
                              source. Cheap: this is small clip *metadata*, never video files.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Optional

from loguru import logger

from app.utils import utils

PROJECT_SCHEMA_VERSION = 1
# Generous on purpose — a batch edit across many clips can itself take minutes (see
# regenerate_clip's background-queue rationale), so a lock shouldn't look "stale" mid-batch.
_STALE_LOCK_SECONDS = 600


class ProjectManager:
    def __init__(self, task_id: str):
        self.task_id = task_id
        self.task_dir = utils.task_dir(task_id)
        self.project_path = os.path.join(self.task_dir, "project.json")
        self.history_dir = os.path.join(self.task_dir, "history")
        self.history_log_path = os.path.join(self.history_dir, "log.json")
        self.revisions_dir = os.path.join(self.history_dir, "revisions")
        self.lock_path = os.path.join(self.task_dir, "project.lock")

    # ------------------------------------------------------------------ load / save

    def exists(self) -> bool:
        return os.path.exists(self.project_path)

    def load(self) -> dict:
        if not self.exists():
            raise FileNotFoundError(f"no project.json for task {self.task_id}")
        with open(self.project_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _save(self, project: dict) -> None:
        """Atomic write: temp file + os.replace(). A crash mid-write can never leave a
        truncated/corrupt project.json — the old file stays valid until the new one is
        completely flushed, matching every other file this fork writes atomically."""
        os.makedirs(self.task_dir, exist_ok=True)
        tmp_path = self.project_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(project, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.project_path)

    def initialize(
        self,
        audio_original: str,
        audio_working: str,
        audio_duration: float,
        subtitle_path: str,
        clips: list[dict],
        export_path: str,
        combined_video: str = "",
    ) -> dict:
        """Creates project.json right after a video finishes generating (task.py's
        generate_final_videos). The only call site that legitimately starts a project at
        revision 0 with no prior history — every other write goes through commit_export.

        `combined_video` is the pre-subtitle, post-concat video (combine_videos()'s own
        combined-1.mp4) — tracked so a later subtitle-only fix (regenerate_subtitle_line) always
        has *some* video reflecting the *current* clip arrangement to re-burn subtitles onto,
        without re-running concat. A clip-changing edit (regenerate_clip, reorder_clip) updates
        this via commit_export; a subtitle-only edit leaves it as-is."""
        project = {
            "schema_version": PROJECT_SCHEMA_VERSION,
            "project_revision": 0,
            "audio": {
                "original": audio_original,
                "working": audio_working,
                "duration": audio_duration,
            },
            "subtitle": subtitle_path,
            "combined_video": combined_video,
            "clips": clips,
            "exports": [export_path],
        }
        self._save(project)
        self._write_revision_snapshot(project)
        self._append_history_entry(0, "generated", {"export": export_path})
        return project

    # ------------------------------------------------------------------ history / changelog

    def _append_history_entry(self, revision: int, operation: str, detail: dict) -> None:
        os.makedirs(self.history_dir, exist_ok=True)
        entries = self.get_history()
        entries.append(
            {"revision": revision, "time": time.time(), "operation": operation, "detail": detail}
        )
        tmp_path = self.history_log_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.history_log_path)

    def get_history(self) -> list[dict]:
        """The operation log — what the WebUI's history panel and auto-changelog both read
        directly (see design review: "Replaced clip 4: doctor -> nurse" beats "Revision 7").
        Returns [] rather than raising if the log doesn't exist yet or is unreadable."""
        if not os.path.exists(self.history_log_path):
            return []
        try:
            with open(self.history_log_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.warning(f"failed to read history log for task {self.task_id}")
            return []

    def _write_revision_snapshot(self, project: dict) -> None:
        """Full project.json snapshot at this exact revision — restore_revision's source. This
        is NOT the "bare snapshot history" the design review moved away from in favor of the
        operation log above; that decision was about what the *user* sees (a log entry beats a
        cryptic revision number). This snapshot is invisible plumbing purely so undo can restore
        clip/subtitle/export *state*, which an operation log alone can't reconstruct. Cheap: a
        few KB of clip metadata, never video files."""
        os.makedirs(self.revisions_dir, exist_ok=True)
        revision = project.get("project_revision", 0)
        snapshot_path = os.path.join(self.revisions_dir, f"v{revision}.json")
        tmp_path = snapshot_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(project, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, snapshot_path)

    # ------------------------------------------------------------------ clips / subtitle

    def get_clip(self, clip_id: str) -> Optional[dict]:
        for clip in self.load().get("clips", []):
            if clip.get("id") == clip_id:
                return clip
        return None

    def update_clip(self, clip_id: str, **fields: Any) -> dict:
        """Updates one clip's fields and saves immediately — does NOT bump project_revision (only
        commit_export() does that). Callers must only invoke this once the corresponding render
        has already succeeded on disk (see task.py's regenerate_clip: render first, mutate
        project.json second, so a render failure never touches this file)."""
        project = self.load()
        for clip in project.get("clips", []):
            if clip.get("id") == clip_id:
                clip.update(fields)
                self._save(project)
                return project
        raise ValueError(f"clip not found: {clip_id}")

    def reorder(self, clip_id: str, direction: str) -> dict:
        """direction: 'up' or 'down'. Swaps the target clip with its immediate neighbor and
        recomputes timeline_start/timeline_end for every clip from the swap point on —
        duration-preserving, no clip's own length changes. Saves immediately and does NOT bump
        project_revision (only commit_export() does that) — same contract as update_clip().
        Callers must only invoke this once a render reflecting the new order has already
        succeeded on disk (see task.py's reorder_clip, which computes the proposed swap itself to
        build the render's clip list, renders first, and only calls this method — followed by
        commit_export() — after that render succeeds)."""
        if direction not in ("up", "down"):
            raise ValueError(f"invalid reorder direction: {direction}")
        project = self.load()
        clips = project.get("clips", [])
        index = next((i for i, c in enumerate(clips) if c.get("id") == clip_id), None)
        if index is None:
            raise ValueError(f"clip not found: {clip_id}")
        swap_with = index - 1 if direction == "up" else index + 1
        if swap_with < 0 or swap_with >= len(clips):
            raise ValueError("cannot move clip past the start/end of the timeline")

        clips[index], clips[swap_with] = clips[swap_with], clips[index]
        running = 0.0
        for clip in clips:
            duration = clip.get("duration", 0.0)
            clip["timeline_start"] = running
            clip["timeline_end"] = running + duration
            running += duration

        self._save(project)
        return project

    def get_subtitle_path(self) -> str:
        project = self.load()
        subtitle_rel = project.get("subtitle", "")
        return os.path.join(self.task_dir, subtitle_rel) if subtitle_rel else ""

    # ------------------------------------------------------------------ exports / revisions

    def commit_export(
        self,
        export_path: str,
        operation: str,
        detail: dict,
        combined_video: Optional[str] = None,
        subtitle: Optional[str] = None,
    ) -> dict:
        """Call ONLY after a render has already succeeded on disk (see task.py's regenerate_clip
        / regenerate_subtitle_line / reorder_clip for the render-before-commit ordering this
        protects). Appends to exports, bumps project_revision, saves atomically, snapshots the
        new state for restore_revision, then logs the operation. If the render itself failed
        before this was called, project.json is untouched — no dangling reference to a file that
        was never written.

        Pass `combined_video` only when the edit produced a new pre-subtitle video (clip
        replacement, reorder) — a subtitle-only edit doesn't change it and should leave the
        existing value alone. Pass `subtitle` only when the edit produced a new subtitle file
        (regenerate_subtitle_line writes a fresh versioned copy rather than mutating the shared
        subtitle.srt in place — otherwise a failed render could leave subtitle.srt out of sync
        with project.json, and restore_revision couldn't actually restore old subtitle text
        since there'd be only one shared file, not one per revision)."""
        project = self.load()
        project.setdefault("exports", []).append(export_path)
        if combined_video is not None:
            project["combined_video"] = combined_video
        if subtitle is not None:
            project["subtitle"] = subtitle
        project["project_revision"] = project.get("project_revision", 0) + 1
        self._save(project)
        self._write_revision_snapshot(project)
        self._append_history_entry(project["project_revision"], operation, detail)
        return project

    def get_latest_export(self) -> Optional[str]:
        exports = self.load().get("exports", [])
        return exports[-1] if exports else None

    def get_combined_video_path(self) -> str:
        combined_rel = self.load().get("combined_video", "")
        return os.path.join(self.task_dir, combined_rel) if combined_rel else ""

    def restore_revision(self, revision: int) -> dict:
        """Undo/jump-to-revision: no re-render needed. Every past revision's full state was
        already captured by commit_export's snapshot, so this just replaces the current
        project.json with that snapshot — instant. Note this is a simple linear undo, not a
        branching history: making a new edit after restoring will overwrite whatever snapshot
        previously existed at revision+1 (same "no redo after a new edit" tradeoff most editors
        make for a first cut)."""
        snapshot_path = os.path.join(self.revisions_dir, f"v{revision}.json")
        if not os.path.exists(snapshot_path):
            raise FileNotFoundError(f"no snapshot for revision {revision}, task {self.task_id}")
        with open(snapshot_path, "r", encoding="utf-8") as f:
            project = json.load(f)
        self._save(project)
        return project

    def undo_last_edit(self) -> dict:
        project = self.load()
        current_revision = project.get("project_revision", 0)
        if current_revision <= 0:
            raise ValueError("nothing to undo")
        return self.restore_revision(current_revision - 1)

    # ------------------------------------------------------------------ cross-process edit lock

    def is_locked(self) -> bool:
        """False for a stale lock (see _STALE_LOCK_SECONDS) — a crashed edit must not
        permanently block every future edit on this task."""
        if not os.path.exists(self.lock_path):
            return False
        try:
            age = time.time() - os.path.getmtime(self.lock_path)
        except OSError:
            return False
        return age < _STALE_LOCK_SECONDS

    def acquire_lock(self, timeout_seconds: float = 0) -> bool:
        """Cross-process edit lock via exclusive file creation (O_EXCL) — the atomicity
        primitive, not a JSON field. Needed because routing edits through the WebUI's
        single-worker background queue only serializes edits *within one running process*; this
        session already hit the case of two independent WebUI instances running side by side
        (the duplicate-instance mixup diagnosed and fixed earlier), and each has its own queue.
        Returns False immediately if already locked (default timeout_seconds=0) rather than
        blocking — callers should surface that as "another edit is currently running," not
        retry silently."""
        os.makedirs(self.task_dir, exist_ok=True)
        deadline = time.time() + timeout_seconds
        while True:
            self._clear_stale_lock()
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w") as f:
                    f.write(f"pid={os.getpid()} time={time.time()}")
                return True
            except FileExistsError:
                if time.time() >= deadline:
                    return False
                time.sleep(0.2)

    def release_lock(self) -> None:
        try:
            os.remove(self.lock_path)
        except FileNotFoundError:
            pass

    def _clear_stale_lock(self) -> None:
        if os.path.exists(self.lock_path) and not self.is_locked():
            try:
                os.remove(self.lock_path)
            except OSError:
                pass
