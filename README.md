# curiousee

`curiousee` is an automated vertical short-form video generation pipeline (`1080x1920`, `30 fps` by default) built around Python, `uv`, Kokoro TTS, Cloudflare Workers AI, and FFmpeg.

## Tech Stack & Architecture

- **Runtime & Dependency Management**: Python (`uv` managed environment via `pyproject.toml`, `uv.lock`, and `.python-version`).
- **Text-to-Speech (TTS)**: Local `kokoro` (`KPipeline`, default model repo `hexgrad/Kokoro-82M`) generating `24000 Hz` `PCM_16` WAV audio per segment and concatenating them into a master narration track.
- **Subtitle Generation & Styling**:
  - Strips inline TTS phoneme annotations so rendered subtitles show clean words.
  - Splits narration into weighted phrase cues and exports `.srt` subtitles (`output/sub/subtitles.srt` + metadata cache).
  - Generates `.ass` subtitle scripts (`output/sub/subtitles.ass`) with `PlayResX` and `PlayResY` matched to target video dimensions and configurable font, color, outline, shadow, alignment, and margins (defaulting to `Roboto`, size `58`, bold).
- **Image Generation**: Cloudflare Workers AI REST API (`@cf/black-forest-labs/flux-1-schnell`) returning base64 JSON or raw image bytes, saved as RGB PNGs (`output/images/<ID>.png`).
- **Segment Animation**: FFmpeg renders per-segment horizontal pan/crop animations (`output/videos/<ID>.mp4`) matching exact segment audio durations, deterministic per-segment start directions (`left_to_right` or `right_to_left`), and selectable motion curves (`linear` or `ease_in_out`).
- **Final Assembly & Delivery**:
  - Uses FFmpeg concat demuxer to join segment videos, muxes narration audio (`aac`, `192k`), and either stream-copies video (`-c:v copy`) or burns `.ass` subtitles (`libx264`, `crf 18`, `yuv420p`).
  - Optionally copies the finished `.mp4` to a secondary destination (`final_video_copy`).
  - Sends a Windows toast notification via PowerShell upon completion.
- **Caching & Logging**:
  - SHA-256 content/parameter fingerprinting caches audio segments, assembled narration, SRT cues, generated images, animated video segments, and final video assembly.
  - Terminal output displays step/segment progress and elapsed timing; file logging (`output/log.txt`) is configured for error-level events.