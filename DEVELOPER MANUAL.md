# Developer Manual — `curiousee` Codebase Guide

This manual explains how `main.py` is structured, how data flows through the pipeline, and where to extend or debug behavior.

## Entry Points & CLI Commands

Defined in `pyproject.toml` (invoked via `uv run ...`):

- `genvid` -> `main:main` -> runs `run_phase7_pipeline(Path.cwd())`.
- `clean` -> `main:clean_output` -> resets `<output_dir>` and recreates subfolders (`audio`, `images`, `videos`, `sub`).

## High-Level Execution Flow (`run_phase7_pipeline`)

1. **Config, Secrets, Script & Subfolders**:
   - `load_config` and `load_secrets` validate `config.json` and `secrets.json` (rejecting placeholder values).
   - `ensure_output_directories` creates `root`, `audio`, `images`, `videos`, and `sub`.
   - `setup_logger` configures console output at `INFO` and file output at `ERROR` (`delay=True` on `<output_dir>/log.txt`).
   - `parse_script_file` and `validate_segments` extract `TITLE:` (producing both `title` and filesystem-safe `safe_title`) and enforce unique valid segment `ID`s plus non-empty `NARRATION` and `IMAGE_PROMPT`.
2. **Narration & Subtitles (`[2/5]`)**:
   - `generate_all_audio` checks per-segment cache (`<ID>.wav` + `<ID>.json` via `get_audio_segment_fingerprint` and `try_reuse_cached_audio`). On cache miss, lazily initializes `KPipeline`, generates PCM 16-bit WAV via `generate_audio_segment`, and cleans up tensor/array memory with `gc.collect()`.
   - `assemble_narration` concatenates segment WAVs into `narration.wav` and builds a `timeline` (`start_seconds`, `end_seconds`, `duration`) used by downstream stages.
   - `generate_srt` runs `clean_narration_for_subtitles` (`_PHONEME_BRACKET_RE` and `_PHONEME_SLASH_RE`), splits narration into phrases (`split_text_into_phrases`), computes timing weights (`compute_phrase_weight`), wraps lines (`wrap_subtitle_cue`), and caches `sub/subtitles.srt` + `sub/subtitles_meta.json`.
3. **Image Generation (`[3/5]`)**:
   - `generate_all_images` checks `<ID>.png` + `<ID>.json` cache (`get_image_fingerprint`, `try_reuse_cached_image`).
   - `generate_one_image` posts `{"prompt": prompt}` to Cloudflare Workers AI (`CLOUDFLARE_FLUX_MODEL`), decodes base64 JSON or binary responses via `_decode_cloudflare_image_response`, converts to RGB, saves PNG, and sanitizes credentials in error strings via `_sanitize_error_message`.
4. **Segment Animation (`[4/5]`)**:
   - `choose_start_direction` deterministically picks `"left_to_right"` or `"right_to_left"` from a SHA-256 hash of `segment_id`.
   - `build_horizontal_pan_expression` constructs an oscillating FFmpeg `crop` `x` expression over `anim_duration` with optional `ease_in_out` cosine easing across `travel_px = max(width, height) - width`.
   - `generate_one_video_segment` scales/pads to a square canvas (`max(width, height)`), crops `width x height` with dynamic `x`, and encodes silent MP4s (`libx264`, `crf 18`, `yuv420p`) for each segment's audio duration.
5. **Final Assembly, Copy & Notification (`[5/5]`)**:
   - `assemble_final_video` checks `get_final_video_fingerprint`, writes `videos/concat_list.txt` via `write_concat_list`, and runs FFmpeg concat + audio muxing (`aac`, `192k`, `-shortest`). When `burn_subtitles` is enabled, `write_ass_file` writes `sub/subtitles.ass` (`PlayResX`/`PlayResY` matching video size, `Bold=-1`) and re-encodes with the `ass` filter; otherwise it uses `-c:v copy`.
   - `copy_final_video` copies the output MP4 if `final_video_copy` is configured.
   - `send_windows_notification` triggers a non-blocking Windows toast notification via PowerShell on `nt` platforms.

## Caching & Extension Points

- **Cache invalidation**: Almost every stage computes a SHA-256 fingerprint (`compute_fingerprint`) over relevant inputs, parameters, and file metadata (`size` / `mtime_ns`). Bump the `"stage"` version string inside a fingerprint helper whenever changing output semantics so stale caches are not reused.
- **Adding new script fields or animation modes**: Update `parse_script_file` / `validate_segments` for script syntax, and extend `load_config` + `generate_one_video_segment` / `get_video_segment_fingerprint` so new animation parameters invalidate cached `.mp4` segments.