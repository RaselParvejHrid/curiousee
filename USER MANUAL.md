# User Manual — Creating Videos with `curiousee`

Once setup is complete, use this workflow to create and manage videos.

## Daily Workflow per Video

1. **Edit `script.txt`**: Set the video `TITLE:` and write each segment (`ID`, `NARRATION`, `IMAGE_PROMPT`, and optional `ANIMATION_PROMPT`).
2. **Adjust `config.json` (if needed)**: Tune voice, speed, video resolution/FPS, animation duration/curve, subtitle styling/burn-in, or optional copy path.
3. **Generate the video**:
   ```bash
   uv run genvid
   ```
4. **Collect your output**:
   - Final video: `output/<Sanitized Title>.mp4`
   - Optional extra copy: wherever `final_video_copy` points
   - Subtitles & audio artifacts: `output/sub/subtitles.srt`, `output/sub/subtitles.ass`, `output/narration.wav`
   - Errors (if any): `output/log.txt`
5. **Reset generated artifacts between completely different projects (when desired)**:
   ```bash
   uv run clean
   ```

> **Caching behavior**: `curiousee` fingerprints inputs per stage. If you only fix segment `02`'s `IMAGE_PROMPT`, segment `01`'s cached image/audio/video are reused and only affected stages/segments re-run.

---

## `script.txt` Format

`script.txt` starts with a `TITLE:` line followed by one or more segment blocks starting with `ID:`.

### Supported Fields per Segment

- `ID:` (required): Unique identifier using letters, numbers, `_`, or `-` (for example `01`, `02`, `intro_1`). Used to name cached files (`<ID>.wav`, `<ID>.png`, `<ID>.mp4`) and deterministically pick pan direction.
- `NARRATION:` (required): Spoken script sent to Kokoro TTS. Supports multiline text.
- `IMAGE_PROMPT:` (required): Prompt sent to Cloudflare Flux (`@cf/black-forest-labs/flux-1-schnell`). Supports multiline text.
- `ANIMATION_PROMPT:` (optional): Accepted by the script parser for notes/future use.

### Phoneme Syntax in `NARRATION:`

You can include inline phoneme annotations in `NARRATION:` so Kokoro TTS pronounces specialized or tricky words accurately while subtitles display only the clean word:

- Bracketed override: `[word](/phonemes/)` or `[word](phonemes)` -> TTS reads with the annotation; subtitles strip the parenthetical/phoneme part and keep `word`.
- Standalone slash phoneme blocks: `/phonemes/` -> stripped from subtitle text.

### Example `script.txt`

```text
TITLE: Why Deep Ocean Vents Matter

ID: 01
NARRATION: Deep beneath the ocean surface, [hydrothermal](/ˌhaɪdrəʊˈθɜːməl/) vents pump mineral-rich water into freezing darkness.
IMAGE_PROMPT: Cinematic vertical wide shot of glowing underwater hydrothermal vents on a dark volcanic sea floor, rising mineral plumes, moody deep blue lighting, ultra detailed.

ID: 02
NARRATION: Tiny [chemosynthetic](/ˌkɛməʊsɪnˈθɛtɪk/) microbes turn chemical energy into life without sunlight.
IMAGE_PROMPT: Macro underwater photography of vibrant tube worms and glowing microbial mats around a black smoker vent, dramatic rim light, high contrast.
```

---

## `config.json` Reference

Key sections and fields in `config.json`:

- **`tts`**:
  - `voice` (string, required): Kokoro voice name.
  - `speed` (number, default `1.0`): Speech rate (`> 0`).
  - `sample_rate` (integer, default `24000`): Output WAV sample rate.
  - `lang_code` (string, default `"a"`): Kokoro language code.
  - `repo_id` (string, default `"hexgrad/Kokoro-82M"`): Hugging Face repository ID for Kokoro.
- **`video`**:
  - `width` (integer, default `1080`), `height` (integer, default `1920`), `fps` (integer, default `30`).
- **`animation`**:
  - `anim_duration` (number, default `3`): Duration of each horizontal pan cycle in seconds (`> 0`).
  - `curve` (string, default `"linear"`): `"linear"` or `"ease_in_out"`.
- **`subtitles`**:
  - `burn_subtitles` (boolean, default `false`): `true` to burn ASS subtitles into the final MP4; `false` to mux audio with video stream copy.
  - `subtitle_font` (string, default `"Roboto"`), `subtitle_font_size` (integer, default `58`).
  - `subtitle_primary_color`, `subtitle_outline_color`, `subtitle_back_color`: ASS `&HAABBGGRR`, `#RRGGBB` hex, or named colors.
  - `subtitle_outline_width` (number, default `2`), `subtitle_shadow_depth` (number, default `2`).
  - `subtitle_margin_v` (integer, default `0`), `subtitle_margin_h` (integer, default `50`).
  - `subtitle_max_chars_per_line` (integer, default `26`), `subtitle_max_lines` (integer `1` or `2`, default `2`).
  - `horizontal_position` (`"left" | "center" | "right"`, default `"center"`), `vertical_position` (`"top" | "center" | "bottom"`, default `"center"`).
- **`ffmpeg`**:
  - `executable` (string, default `"ffmpeg"`): Command name or full path to `ffmpeg.exe`.
- **`output`**:
  - `directory` (string, default `"output"`): Base folder for generated files.
- **`final_video_copy`** (string, optional): Relative or absolute path (a target directory or `.mp4` file path) where the finished video is also copied.