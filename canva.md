# How we make Sahel Hospital videos

> **Not the same thing as the app's Canva tab.** Everything below is a manual runbook for
> Claude driving the Canva MCP connector directly in a coding session — no relation to
> MoneyPrinterTurbo's own code. Separately, the WebUI now has a real Canva integration
> (Settings → Canva tab): connect an account via OAuth, pull a brand image in as a logo
> overlay, and push a finished render to Canva as a content-library asset — usable by anyone
> running the app, no Claude session required. See `app/services/canva.py` for that one. The
> two don't share state or credentials.

Two different production paths, for two different jobs. Pick the right one before starting.

| | Quick branded clip | Full narrated cinematic video |
|---|---|---|
| Example | single-clip Story exports (`mpt_arabic_house_style_v2.mp4`) | `sahel_hospital_welcome_video.mp4` |
| Built in | Canva (via the Canva MCP connector) | Locally with ffmpeg |
| Good for | one clip + a headline, fast social-style output | multi-clip tour with voiceover + music, official use |
| Can it add music/narration? | **No** — Canva's connector has no audio-track tool | Yes, that's the whole point of this path |

If the ask is "brand this one clip," use Canva. If the ask involves multiple clips, a script, narration, or a music bed, use the local pipeline below — Canva cannot do it, full stop.

---

## Casting rule for any stock imagery or generated people

Whenever a video/design uses stock photos or AI-generated imagery of people (staff, patients, doctors — anyone not from the hospital's own real footage), they should read as **Lebanese** — not Black, East Asian, or Caucasian-typical Western stock-photo faces. This matches the hospital's actual local demographic and avoids the generic international-stock-photo look. Applies to Canva's built-in stock/AI image sourcing (`generate-design`, stock photo search, etc.) and any other image-generation step in this project. Real footage of actual named staff is unaffected by this rule — it only governs stand-in/stock/generated people.

**This rule cannot reach Pexels/Pixabay stock footage, and MoneyPrinterTurbo's `video_source` is configured accordingly.** Confirmed with a real incident (task `40e72e1a-ab27-4d1b-b8b2-ce3acab7ef6d`, 2026-08-26): every clip in that video came from Pexels via plain keyword search (`search_videos_pexels()` in [material.py](app/services/material.py)), and depicted people who didn't match this rule. The distilled casting instruction in `video_script_prompt` (see below) only reaches the **LLM writing the narration** — it has no path to the **separate clip-selection step**, and Pexels'/Pixabay's APIs have no demographic/ethnicity filter to search or filter on at all. This is not fixable by better prompting or search terms; it's a structural limit of generic global stock video. An automated "detect and reject people by perceived ethnicity" filter was considered and deliberately rejected — a different and more fraught thing than prompting a generator toward a regional look, and not reliable anyway.

**Fix in place:** `config.toml`'s `video_source` is `canva_and_local`, not `canva_pexels_and_local` — Pexels and Pixabay are excluded project-wide so every people-shot comes from either real local Sahel footage (correct by construction) or Canva-generated imagery (which *does* follow the prompt-based casting instruction — confirmed working in the cataract-surgery reel). Trade-off, accepted knowingly: less footage variety — local footage is limited in what's available, Canva-sourced shots are static images with Ken Burns motion rather than real video. Don't re-add `pexels`/`pixabay` to this project's `video_source` without the user explicitly deciding to accept that risk again.

## Canva material sourcing: scope and closing shot (2026-08-26)

Canva material sourcing (`video_source` containing `canva`) pulls from **`config.canva.material_folder_id`** — the Hospital folder — and is **not topic-matched** (unlike Pexels search): it just returns whatever images are in that folder, regardless of what the video is actually about. Confirmed by an incident: a generic "preparing your kid for school" video (nothing to do with the hospital) came back showing a real OR surgical team photo and the actual building signage, because Canva sourcing doesn't know or care what the narration is about.

**Rule: only use `canva`/`canva_and_local` for videos whose subject is actually medical/Sahel-Hospital-related.** For any other topic, use a source that doesn't touch the Hospital folder (`local` alone, or reconsider Pexels for that specific non-identifying video — see the casting-rule trade-off above).

**Every medical-subject video must end on the real main entrance clip.** This is automated: `_append_hospital_closing_clip()` in [task.py](app/services/task.py) appends `config.canva.closing_clip_path` (the local copy of `main entrance.MP4` — Canva's folder-listing API can never return video items at all, confirmed multiple times, so this has to come from disk, not literally fetched from Canva) as a silent 5s closing shot, in place, whenever `"canva" in params.video_source`. Best-effort/non-fatal, same as everything else appended after a video already succeeded.

**Gotcha — Canva image exports render letterboxed without a fix**: `create_design_from_asset()` places the source image into the design using Canva's default fit-to-canvas placement, which is "contain," not "cover" — a source image whose native aspect doesn't match the video's 9:16 canvas comes back with blank bars top/bottom instead of filling the frame. Fixed in `preprocess_video()` (video.py): every image material now gets cover-cropped to the project's exact `video_aspect` resolution *before* becoming an ImageClip, so this is handled regardless of source (Canva, local, or anywhere else an oddly-shaped image material could come from).

---

## config.toml defaults for every video (WebUI + API)

`config.toml`'s `[app]`/`[ui]` values are the actual runtime defaults for the app's own generation pipeline (WebUI and direct API calls alike) — not just documentation. Locked in as of 2026-08-26:

- `video_source = "canva_and_local"` (no Pexels/Pixabay — see the casting-rule section above)
- `match_materials_to_script = true`, `video_concat_mode = "sequential"` (script.md's shot-matched approach)
- `voice_name = "ar-LB-LaylaNeural-Female"`, `video_language = "ar-SA"`
- `font_name = "tahoma.ttf"`, `font_size = 64`, `text_fore_color = "#ffdd00"`, `subtitle_position = "bottom"`, `subtitle_background_enabled = true`, `subtitle_enabled = true`
- `[ui].video_script_prompt` carries the distilled casting-rule + correct-hospital-name guidance (see the "Terminology note" above) — this is what actually reaches the LLM at generation time, not just canva.md itself

**Gotcha: the Streamlit WebUI overwrites these on its own save cycle.** Interacting with almost anything in the WebUI (confirmed trigger: reconnecting Canva in Settings) can write the *Streamlit process's own in-memory session state* back over `config.toml`, silently reverting these defaults to generic ones if that process started before the values were last set. If a generation looks like it reverted to English/no-captions/wrong-source, check `config.toml` first before assuming the code regressed — it may just need these values reapplied and the Streamlit process restarted.

## Path A — Quick Canva branded clip

1. Upload the clip: `upload-asset-from-url` (only works with an already-public URL — Pexels links work directly; local/private files need the user to upload manually in the Canva UI first, then give you the asset id or `canva.com/V/<id>` link).
2. `generate-design` with `design_type: your_story` to get a design shell, then `create-design-from-candidate`.
3. **Do not trust the AI generation to use your video or your text correctly.** Across every attempt so far it has: fabricated a static AI background image instead of using the uploaded video, baked garbled fake logo-text into that image, and/or invented extra caption text nobody asked for. Assume it's wrong and rebuild by hand every time:
   - Open an editing transaction (`read-design` with `open_transaction: true`), delete every generated element.
   - `insert_fill` the real video asset at `top:0, left:0, width:1080, height:1920` — full frame, no card, no border.
   - Layer a full-frame color-wash shape (opacity ~15%) and a bottom scrim band (opacity ~45%) for caption legibility.
   - `add_text` the headline, then a **separate** `format_text` call — `add_text` defaults to tiny black left-aligned text, it will not pick up size/color/weight/alignment from the prompt.
   - Read back the thumbnail and actually look at it before committing. Every failure so far was visually obvious.
4. `edit-design` with `finalize: commit`, then `export-design` (`type: mp4`, check `get-export-formats` first).
5. Download the exported URL locally and save it into `storage/generated_videos/` (see house rule below) rather than leaving it in a temp/scratch folder.

## Path B — Full narrated cinematic video (this is how the Sahel welcome video was made)

### 0. Prerequisites (already set up in this project)
- `ffmpeg` build with `--enable-libass --enable-libfribidi --enable-libharfbuzz` (for correctly-shaped Arabic subtitles) and `--enable-whisper` (for transcribing raw footage if needed).
- `edge_tts` Python package, installed in the project's `.venv` (`.venv/Scripts/python.exe -m edge_tts`). Free, no API key. Arabic voices available: `ar-LB-LaylaNeural` / `ar-LB-RamiNeural` (Lebanese), plus `ar-SA`, `ar-EG`, `ar-AE` variants.
- Source footage, either local (fastest) or in the Canva "Hospital" folder (see note below on getting it local).

### 1. Screen the footage first
Before anything else, check every clip you plan to use against the project's identity/content rules (see the project's memory notes) — hospital name in frame, patient-identifiable monitor data, graphic surgical footage, named staff who haven't confirmed they're OK being featured. Sample **multiple frames across the full clip**, not just one — a clip can look safe at 0:00 and reveal a problem at 0:08.

### 2. Write the script against the actual footage you have
Check each clip's real duration first (`ffprobe -show_entries format=duration`). Write Arabic narration lines sized to roughly match — a line that's much longer than its clip means either shortening the line or slowing the clip down later; a line much shorter than its clip means trimming the clip. Don't write the script in a vacuum and hope it fits.

### 3. Generate narration per line, then measure it — don't guess
```bash
"$VENV/Scripts/python.exe" -m edge_tts --voice ar-LB-LaylaNeural --text "..." --write-media "vo/A.mp3"
ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "vo/A.mp3"
```
Do this for every line before touching video. If a line comes out much longer than its clip, shorten the text and regenerate rather than forcing an extreme stretch on the footage.

**Pronunciation gotcha:** Edge TTS can mispronounce a perfectly normal word — it once read plain "بيتكم" (your home) as "بيّتكم" (wrong gemination). Fix by adding diacritics to *just that word in the TTS input text* (e.g. بَيْتِكُم) and regenerating; keep the on-screen caption plain/undiacritized, since the diacritics are only there to steer pronunciation, not to be read. Also double-check any proper noun (hospital name, department names) against the source of truth before generating — it's easy to write a plausible-but-wrong name (e.g. translating "General Hospital" literally into Arabic) and have it baked into nine audio clips before anyone notices; the hospital's actual Arabic name is مستشفى الساحل الطبّي الجامعي, not a literal translation of the English.

### 4. Build each video segment to match its narration's exact duration
For each segment, scale/crop to the target frame (1080x1920 for these), apply a light cinematic grade, and either:
- **trim** if the clip is longer than the narration needs, or
- **retime** (`setpts=FACTOR*PTS`, dropping audio with `-an`) if the clip is shorter. Keep the stretch factor under ~1.8x or it starts looking unnaturally slow; above that, shorten the narration line instead.

```bash
ffmpeg -y -i "clip.mp4" -vf "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30,setpts=1.24*PTS,eq=contrast=1.08:saturation=1.12:brightness=0.01,curves=preset=medium_contrast,fade=t=in:st=0:d=0.3" -an -c:v libx264 -pix_fmt yuv420p "segments/seg.mp4"
```
Still images (building exteriors, etc.) become segments via `-loop 1` + `zoompan` for a slow Ken Burns push.

### 5. Concatenate the silent segments
Same codec/resolution/fps on every segment lets you use the fast concat demuxer (`-c copy`) instead of re-encoding:
```bash
ffmpeg -f concat -safe 0 -i concat_list.txt -c copy silent_concat.mp4
```

### 6. Burn captions with an ASS file, not drawtext
`drawtext` does not shape/reorder Arabic correctly. Use libass via the `subtitles` filter with a `.ass` file — it handles RTL shaping properly given the ffmpeg build above.

**Current house style for these captions** (as of 2026-08-25): Tahoma, **bold**, size **64**, **yellow** (`&H0000DDFF`), dark semi-transparent scrim box (`BorderStyle=3`), bottom-centered, **`MarginV=260`** (raised from an original 170 after user feedback that the first version sat too low on screen). Update the `Style:` line in the `.ass` if this changes again — don't re-derive it from scratch.

**Terminology note — cataract in Arabic:** the user has directed that these videos say **المياه الزرقاء** for cataract. Standard Arabic ophthalmology usage is the reverse — المياه البيضاء ("white water") is cataract, المياه الزرقاء ("blue water") is normally glaucoma. This was flagged to the user directly and they confirmed المياه الزرقاء anyway (2026-08-25) — so it's a deliberate, informed choice for this project, not an error to "fix" back. Keep using المياه الزرقاء for cataract content here unless the user says otherwise.

**Font gotcha:** not every font renders Arabic correctly through this pipeline — an early attempt with "Dubai" (Microsoft's Arabic-optimized font) produced missing-glyph boxes mid-word. Tahoma is confirmed reliable. If you change fonts, render a test frame and actually look at it before committing to the full burn.

```bash
ffmpeg -i silent_concat.mp4 -vf "subtitles=captions.ass:fontsdir=fonts" -c:v libx264 -crf 18 -pix_fmt yuv420p -an captioned.mp4
```
(`fonts/` is a local copy of the needed `.ttf` files — see the path gotcha below for why.)

### 7. Build the audio: narration + ducked music bed
```bash
# concatenate the per-line narration in order
ffmpeg -f concat -safe 0 -i vo_concat_list.txt -c:a pcm_s16le -ar 44100 -ac 1 vo_track.wav

# loop/trim the music to the full runtime, quiet, with fades
ffmpeg -stream_loop 1 -i "music.m4a" -t <total_duration> -af "volume=0.14,afade=t=in:st=0:d=1.5,afade=t=out:st=<total-2>:d=2.0" -ar 44100 -ac 2 music_bed.wav

# mix
ffmpeg -i vo_track.wav -i music_bed.wav -filter_complex "[0:a]volume=1.0[a0];[1:a]volume=1.0[a1];[a0][a1]amix=inputs=2:duration=longest[aout]" -map "[aout]" mixed_audio.wav
```

### 8. Mux and ship
```bash
ffmpeg -i captioned.mp4 -i mixed_audio.wav -map 0:v -map 1:a -c:v copy -c:a aac -b:a 192k -shortest final.mp4
```
Save straight into `storage/generated_videos/` (see house rule below), not a temp/scratch folder — that location doesn't survive between sessions.

---

## Getting footage out of the Canva folder and onto disk

The Canva MCP's `list-folder-items` tool **cannot list video items in a folder** — its type filter only supports `design`/`folder`/`image`, so videos silently don't show up even though they're there. To find a video's asset id: open the real Canva folder in a logged-in browser (the claude-in-chrome connector, not the sandboxed preview browser), click the clip, and read its id out of the resulting `canva.com/V/<id>` URL.

That gets you the asset id inside Canva, but doesn't get the file onto disk for the ffmpeg pipeline above — for that, either work from local copies of the source footage directly (fastest, what we did for the Sahel welcome video, since the same files exist at `C:\Users\DR MAZEN\Desktop\monid_ai\hospital introduction video`), or export/download the specific Canva design if the footage only exists there.

---

## Windows/Git-Bash + ffmpeg path gotchas

These cost real time to debug once — don't re-discover them:

- **Colons in filter-graph option values** (e.g. `model=C:/path/...` inside `-af "whisper=model=..."` or `-vf "subtitles=...:fontsdir=..."`) break ffmpeg's filter parser. Fix: `cd` into the relevant working directory first and use **relative paths** in the filter string — avoids the colon entirely and is far less fragile than trying to escape it.
- **Git Bash silently rewrites path-like arguments** before native `.exe` tools ever see them, which can mangle a Windows path passed as a plain (non-filter) argument. If you need to disable that (`MSYS2_ARG_CONV_EXCL="*"` and `MSYS_NO_PATHCONV=1`), do it for the *whole* command — every path argument then needs to be a real Windows-style path (`C:/Users/...`), including the plain `-i input` argument, or that one will fail to be found instead.
- **Mixed frame rates silently truncate duration on concat.** `ffmpeg -f lavfi -i "color=..."` (used for plain solid-color/stat-card segments) defaults to **25fps**, while the `zoompan` photo segments in this pipeline are built at 30fps. Concatenating a mix of the two — even though each segment reports its own correct duration individually — comes out shorter than the sum of the parts (lost ~5s across 5 stat cards in one build). Fix: force every segment to the same fps at generation time (add `:rate=30` to the lavfi `color` source, matching the `fps=30` already in the photo-segment filter chain) before concatenating. Verify with `ffprobe -show_entries stream=r_frame_rate,nb_frames` on a couple of segments if a concatenated video's duration doesn't match your arithmetic — don't assume the math is wrong before checking this.

---

## House rule: where finished videos go

Every newly generated video — Canva export or local ffmpeg build — goes into `storage/generated_videos/`, not a session-scoped scratch/temp folder. That folder doesn't persist, and "where's the video" becomes unanswerable later.

---

## MoneyPrinterTurbo's own automated pipeline — video-quality roadmap (shipped 2026-08-24 → 2026-08-27)

> **This section is about the app's own code**, not the manual Canva-MCP runbook above — same
> boundary as the note at the very top of this file. It's here because Path B above is a
> by-hand version of exactly what this roadmap automates (crossfades, color grading, audio
> mastering, footage-selection quality): anyone comparing "what would I do manually" against
> "what does the app now do on its own" should read this. The original design discussion lived
> in a Claude Code plan file (`kind-munching-pelican.md`, a local planning artifact, **not
> checked into this git repo**) — this section is the self-contained, complete record for any
> agent that only has this repo checked out. Every phase below is shipped, tested, and
> committed; check `git log --oneline` for the exact commit per phase.

### Why this exists

The ask was for MoneyPrinterTurbo's generated videos (the app's own stock-footage pipeline —
Pexels/Pixabay/Coverr/Canva/local, **not** this file's manual runbook) to look like top-tier
"faceless" YouTube/TikTok/Instagram content: smooth transitions, visual consistency, well-mixed
audio, and — after later review rounds — deliberate footage *selection*, not just rendering
polish. A direct code audit at the start found: hard-cut concat (no real crossfades), letterboxed
"contain" scaling instead of frame-filling "cover" scaling, no color-consistency pass, no audio
mastering, and no clip-selection intelligence beyond a flat keyword search.

### Release 1 — Core rendering quality

- **Phase 1 — Real crossfades.** `app/services/video.py`'s `combine_videos()` used to bake a
  fade/slide/zoom into *each clip independently* against a black background
  (`_prepare_clip_for_slot`), then hard-concat with ffmpeg's `concat` demuxer — no actual pixel
  blending between adjacent clips. Replaced with a single `filter_complex` chain: clips keep
  their final on-screen look with *no* transition baked in, and `xfade_concat_video_clips_with_ffmpeg()`
  chains real `xfade` transitions between each consecutive pair at the concat step instead.
  `ffmpeg_filters.pick_boundary_transitions()` maps `VideoTransitionMode` onto real xfade types
  with an anti-repetition rule (never the same transition as the immediately preceding boundary).
  New `VideoParams.transition_duration` (default ~0.35s).
- **Phase 2 — Fill the frame.** `_prepare_clip_for_slot`'s resize step changed from "contain +
  pad" (black bars) to "cover + center-crop" (`_cover_resize_dimensions`) — the same fix later
  applied to Canva image exports too (see the "Gotcha — Canva image exports render letterboxed"
  note above; both problems were the same root cause, contain-scaling instead of cover-scaling).
- **Phase 5 — Audio mastering.** Two-pass `loudnorm` (EBU R128) targeting ~-14 LUFS, BGM ducking
  under narration via the existing TTS/subtitle timing, and a safety limiter so mastering never
  clips. Lives in `video.generate_video()`.
- **Phase 6/11 — Quality presets.** Rather than exposing transition duration/motion/color-grade
  strength/encode CRF as separate raw toggles, bundled into three named presets — **Fast**
  (shorter/no crossfades, motion off, no color pass, fast encode), **Balanced** (default),
  **Professional** (everything on, slower encode). `VideoQualityPreset` enum; sets individual
  `VideoParams` fields as defaults, power users can still override them.

### Release 2 — Motion, color, per-clip visual polish

- **Phase 3 — Cinematic camera motion.** Applying zoom/pan to *every* clip is itself a giveaway
  "AI video" tell. `video_effects.pick_camera_motion()` picks per-clip from a weighted set
  (~40% static, ~40% slow zoom 2-5%, ~20% slow pan) — extends the existing image-only Ken Burns
  zoom (`preprocess_video`) to real video clips.
- **Phase 4 — Per-clip color normalization + shared grade.** Two-step: (1) per-clip
  `video_effects.sample_mean_color`/`compute_color_normalize_gains`/`apply_color_normalize`
  nudges each clip's own mean RGB toward a common reference (gentle, ±12% max gain, so a clip's
  own character survives) before motion/style are applied; (2) a shared subtle
  contrast/saturation/gamma grade + uniform film-grain layer applied once across the whole
  assembled video at the concat step (`ffmpeg_filters.build_shared_grade_filter`) — the same
  restrained technique this file's own manual Path B pipeline already used by hand (see the
  `eq=contrast=1.08:saturation=1.12` filter in step 4 above), now automatic.

### Release 3 — Selection polish and visibility

- **Phase 7 — Pacing variation.** `ffmpeg_filters.pick_clip_hold_duration()` randomizes each
  clip's hold length within ~±30% of the configured average instead of a metronomic fixed
  duration.
- **Phase 8 — Near-duplicate clip detection.** `app/services/utils/frame_hash.py` implements a
  difference hash (dHash, 8x8, 64-bit) per candidate clip's midpoint frame; a candidate too
  close (Hamming distance ≤8/64) to one already accepted for this video is skipped in
  `material.py`'s default selection loop.
- **Phase 9 — Deliberate opening shot.** `material._reorder_with_deliberate_opening_shot()`
  pins the first candidate matching the first (most salient) search term to slot 0 instead of
  leaving it to the same shuffle as every other slot.
- **Phase 10 — Render Quality Report.** Reuses the existing `task["warnings"]` mechanism.
  Shipped scoped to two signals: `high_duplicate_rate` (≥3 near-duplicates filtered, Phase 8's
  counter) and `loudness_off_target` (>2 LUFS from the Phase 5 target) — both cheap to surface
  from numbers already computed. Shown as WebUI warnings on the results page.
- **Phase 12 — Quick preview render.** `video.generate_preview_video()` trims narration to
  ~10s and runs the first few clips through the *real* full pipeline (crossfade/motion/color/
  audio-mix, all of Release 1-2). Backend + `stop_at="preview"` pipeline stage shipped; not
  wired to a WebUI button (the generation-result display's active-task tracking is built around
  a full render's shape, not a single preview path — reachable today via
  `tm.start(task_id, params, stop_at="preview")` directly).

### Release 4 — Clip intelligence (the deeper quality layer: does the app pick *good* footage?)

A pasted third-party ("DeepSeek-V4-Pro Director") multi-agent proposal was reviewed against this
codebase and largely found to already be scoped or not achievable (e.g. a "CANVA Production
Engine" doing subtitles/transitions/export inside Canva — not realistic, since Canva's Connect
API's design-creation only accepts image assets and folder listing never returns video items,
exactly as documented earlier in this file). The one genuinely new idea (a review/critique pass)
became Phase 16 below. **Every phase in this release has a real WebUI settings control and a
results/Edit-panel display** — nothing here is a backend-only flag.

- **Phase 13 — Project DNA.** `llm.generate_project_dna(video_subject, video_script_prompt,
  language)` — an optional structured creative brief (genre, emotional_tone, target_audience,
  visual_style, narration_direction) that renders into `build_script_prompt()` alongside the
  existing "Additional User Requirements" text. New "Project DNA" expander in the WebUI next to
  Advanced Script Settings, with a "Generate with AI" button. `VideoParams.project_dna: dict`.
- **Phase 14 — Structured shot plan.** `llm.generate_shot_plan(video_subject, video_script,
  project_dna, target_seconds)` replaces the flat `generate_terms()` keyword list, for videos
  that opt in, with one scene-level plan: `[{id, start, end, emotion, visual_description,
  search_terms: [...], transition_hint}]` — **this is the closest thing to script.md's own
  Continuity Bible / shot-by-shot Main Script concept that the app has ever actually
  implemented**, though it's generated automatically (one LLM call) rather than following
  script.md's Clarification-Protocol-driven manual spec, and stays much lighter (no camera
  movement, dialogue, or on-screen-text fields — just enough to drive material search).
  `material._download_videos_by_shot_plan()` searches per-scene instead of per-flat-term. Opt-in,
  off by default (`VideoParams.use_shot_plan`) — WebUI checkbox "Use AI Shot Planning (Beta)"
  next to "Match Materials to Script Order"; when used, the Edit panel's clip picker shows each
  clip's emotion/visual description/transition hint.
- **Phase 15 — Continuity & relevance scoring.** A composite `clip_score = semantic_relevance +
  continuity_with_previous_clip + creator_match - duplicate_penalty` reorders candidates *within*
  one search term's/scene's own pool (never changes which pool a candidate belongs to). Uses each
  candidate's small preview thumbnail, not the full video, so scoring costs no extra bandwidth
  over plain search. `semantic_relevance` is paid/opt-in via TwelveLabs Marengo (new
  `twelvelabs.embed_image`/`score_relevance`) — first real WebUI surface for TwelveLabs
  (`twelvelabs_api_keys` was config-file-only before this), a new "TwelveLabs (Optional)" section
  in Settings → Material APIs with both a "Rerank Search Terms" and "Score Candidate Clips"
  toggle. The three free signals (continuity via color-distance, creator match, a soft duplicate
  penalty reusing Phase 8's hash distance) apply unconditionally once inside
  `match_materials_to_script`/`use_shot_plan` mode. Each clip's score shows in the Edit panel.
- **Phase 16 — Guided quality critic.** After a render completes, one more opt-in LLM call
  (`llm.generate_quality_critique`) reviews the shot plan + Phase 10's quality stats + Phase 15's
  clip scores and returns `{"summary", "issues", "suggested_actions"}` — `suggested_actions` use
  the *exact same* action schema `interpret_edit_request()` (the free-text Edit feature) already
  produces, validated through the same `validate_edit_plan()` before ever being shown. No new
  "agent," no autonomous regeneration — human-in-the-loop, same as every other edit. Off by
  default (`VideoParams.enable_quality_critique`); WebUI checkbox "AI Quality Review After
  Generation" + a results-page "AI Quality Review" expander with an "Apply Suggested Fixes"
  button wired to the same `apply_edit_plan` the free-text edit box uses.
- **Phase 17 — Render caching.** New `app/services/render_cache.py`, mirroring
  `cache_manager.py`'s existing throttled auto-cleanup pattern for `storage/cache_videos/`
  (downloads). Caches the *pre-crossfade* per-clip render (`_prepare_clip_for_slot`'s output —
  resize/color/motion/cartoon style; crossfade itself is a whole-sequence, concat-step-only
  operation since Phase 1, never per-clip, so it's correctly excluded from the cache key) in
  `storage/cache_render/`, keyed on source-clip identity (path + size + mtime) plus every
  processing parameter. Re-rendering after only changing the script (same material selection)
  becomes a file copy instead of a full ffmpeg encode. Internal only, no dashboard surface.

### What's still deliberately out of scope (repo-wide, not just this file's manual workflow)

- B-roll/overlay motion graphics (animated maps, icons, text callouts) — a separate,
  previously-deprioritized Motion Canvas integration question, not reopened by this roadmap.
- A formal multi-agent "Scene Planner / Visual Analyzer / Continuity Engine" class architecture —
  proposed and declined three times across review rounds; the phases above already have clear,
  single-responsibility homes in the existing files (`video.py`, `material.py`, `twelvelabs.py`,
  `llm.py`).
- Gaze/eye-line matching, frame-precise match cuts, camera-angle estimation, motion-vector
  tracking — needs real pose/gaze/optical-flow models, a meaningfully bigger lift than Phase 15's
  classical-CV signals.
- Feeding Phase 14's `transition_hint` (or Phase 15's continuity score) back into Phase 1's
  actual xfade type selection — `transition_hint` is Edit-panel display only today, never read
  by `video.py`/`ffmpeg_filters.py`. Needs a clean per-boundary scene/clip attribution that
  doesn't exist yet; flagged as its own follow-up, not silently dropped.
- Fully autonomous regeneration (a critic that re-renders without user review) — Phase 16
  deliberately stays human-in-the-loop.
