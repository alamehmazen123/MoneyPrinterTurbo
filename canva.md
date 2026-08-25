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

---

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
