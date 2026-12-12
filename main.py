import base64
import gc
import hashlib
import io
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import numpy as np
import requests
import soundfile as sf
from PIL import Image

CLOUDFLARE_FLUX_MODEL = "@cf/black-forest-labs/flux-1-schnell"
PAN_TRAVEL_PX = 840

COLOR_TO_ASS_BGR: dict[str, str] = {
    "white": "&H00FFFFFF",
    "black": "&H00000000",
    "yellow": "&H0000FFFF",
    "red": "&H000000FF",
    "green": "&H0000FF00",
    "blue": "&H00FF0000",
    "cyan": "&H00FFFF00",
    "magenta": "&H00FF00FF",
    "gray": "&H00808080",
    "grey": "&H00808080",
}

_PHONEME_BRACKET_RE = re.compile(r"\[([^\[\]]+)\]\s*\([^()]*\)")
_PHONEME_SLASH_RE = re.compile(r"(?<!\w)/[^/\s]+(?:\s+[^/\s]+)*/(?!\w)")


def format_elapsed(seconds: float) -> str:
    """Format elapsed seconds cleanly for terminal timing summaries."""
    if seconds < 60:
        return f"{seconds:.2f}s"
    minutes, rem = divmod(seconds, 60)
    if minutes < 60:
        return f"{int(minutes)}m {rem:.1f}s"
    hours, rem_mins = divmod(int(minutes), 60)
    return f"{hours}h {rem_mins}m {rem:.0f}s"


class _ConsoleFormatter(logging.Formatter):
    """Clean console formatter that shows only the message without timestamps or level tags."""

    def format(self, record: logging.LogRecord) -> str:
        return record.getMessage()


def setup_logger(log_path: Path) -> logging.Logger:
    """Configure logger with terminal INFO output and ERROR-only file logging at log_path."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("curiousee")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(_ConsoleFormatter())

    file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8", delay=True)
    file_handler.setLevel(logging.ERROR)
    file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    return logger


def get_logger() -> logging.Logger:
    """Return the pipeline logger, initializing a fallback if called outside run_phase7_pipeline."""
    logger = logging.getLogger("curiousee")
    if not logger.handlers:
        return setup_logger(Path.cwd() / "output" / "log.txt")
    return logger


def compute_fingerprint(payload: dict[str, Any]) -> str:
    """Return a deterministic SHA-256 hash for a JSON-serializable payload."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON metadata to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp")
    tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, path)


def read_json_safe(path: Path) -> dict[str, Any] | None:
    """Safely read a JSON file, returning None if missing or invalid."""
    if not path.exists() or not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def resolve_ffmpeg_executable(configured_exe: str) -> str:
    """Resolve FFmpeg executable path from explicit path or system PATH."""
    candidate = configured_exe.strip()
    if not candidate:
        raise FileNotFoundError("FFmpeg executable is empty in config.json.")

    candidate_path = Path(candidate)
    if candidate_path.is_file():
        return str(candidate_path.resolve())

    located = shutil.which(candidate)
    if located:
        return located

    raise FileNotFoundError(
        f"FFmpeg executable '{configured_exe}' was not found. "
        "Install FFmpeg and add it to Windows PATH, or set 'ffmpeg.executable' in config.json "
        "to the full path of ffmpeg.exe."
    )


def _color_to_ass_bgr(color_name: str, alpha_hex: str = "00") -> str:
    """Convert a named color or #RRGGBB hex string to ASS &HAA BB GG RR format."""
    cleaned = color_name.strip().lower()
    if cleaned in COLOR_TO_ASS_BGR:
        bgr_body = COLOR_TO_ASS_BGR[cleaned][4:]
        return f"&H{alpha_hex}{bgr_body}"
    hex_match = re.fullmatch(r"#?([0-9a-f]{6})", cleaned)
    if hex_match:
        rr = hex_match.group(1)[0:2].upper()
        gg = hex_match.group(1)[2:4].upper()
        bb = hex_match.group(1)[4:6].upper()
        return f"&H{alpha_hex}{bb}{gg}{rr}"
    return f"&H{alpha_hex}FFFFFF"


def _normalize_ass_color(value: Any, fallback: str) -> str:
    """Normalize an ASS color (&HAABBGGRR) or hex/named color into &HAABBGGRR."""
    if not isinstance(value, str):
        return fallback
    cleaned = value.strip()
    if not cleaned:
        return fallback
    if re.fullmatch(r"&H[0-9A-Fa-f]{8}", cleaned):
        return "&H" + cleaned[2:].upper()
    if re.fullmatch(r"&H[0-9A-Fa-f]{6}", cleaned):
        return "&H00" + cleaned[2:].upper()
    return _color_to_ass_bgr(cleaned, alpha_hex="00")


def _compute_ass_alignment(horizontal_pos: str, vertical_pos: str) -> int:
    """Map horizontal/vertical position settings to ASS numpad alignment (1..9)."""
    col_map = {"left": 1, "center": 2, "right": 3}
    col = col_map.get(horizontal_pos, 2)
    if vertical_pos == "top":
        return col + 6
    if vertical_pos == "center":
        return col + 3
    return col


def _escape_ffmpeg_filter_path(path: Path) -> str:
    """Escape a Windows path so FFmpeg subtitle filters parse it reliably."""
    resolved = path.resolve().as_posix()
    escaped = resolved.replace(":", r"\:").replace("'", r"\'")
    return escaped


def clean_narration_for_subtitles(text: str) -> str:
    """Strip TTS phoneme annotations so subtitles display only clean words."""
    cleaned = _PHONEME_BRACKET_RE.sub(r"\1", text)
    cleaned = _PHONEME_SLASH_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def load_config(config_path: Path) -> dict[str, Any]:
    """Load and validate application configuration from config.json."""
    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config.json must contain a JSON object.")

    tts = raw.get("tts")
    if not isinstance(tts, dict):
        raise ValueError("Missing or invalid 'tts' section in config.json.")

    voice = str(tts.get("voice", "")).strip()
    if not voice or voice == "CONFIGURE_FROM_KOKORO_IMPLEMENTATION":
        raise ValueError("config.json 'tts.voice' must be set to a valid Kokoro voice.")

    speed = float(tts.get("speed", 1.0))
    if speed <= 0:
        raise ValueError("config.json 'tts.speed' must be greater than 0.")

    sample_rate = int(tts.get("sample_rate", 24000))
    if sample_rate <= 0:
        raise ValueError("config.json 'tts.sample_rate' must be greater than 0.")

    lang_code = str(tts.get("lang_code", "a")).strip() or "a"
    repo_id = str(tts.get("repo_id", "hexgrad/Kokoro-82M")).strip() or "hexgrad/Kokoro-82M"

    video_raw = raw.get("video", {})
    if not isinstance(video_raw, dict):
        raise ValueError("Invalid 'video' section in config.json.")
    width = int(video_raw.get("width", 1080))
    height = int(video_raw.get("height", 1920))
    fps = int(video_raw.get("fps", 30))
    if width <= 0 or height <= 0 or fps <= 0:
        raise ValueError("config.json 'video' width, height, and fps must be positive.")

    anim_raw = raw.get("animation", {})
    if not isinstance(anim_raw, dict):
        raise ValueError("Invalid 'animation' section in config.json.")
    anim_duration = float(anim_raw.get("anim_duration", 3))
    if anim_duration <= 0:
        raise ValueError("config.json 'animation.anim_duration' must be greater than 0.")
    curve = str(anim_raw.get("curve", "linear")).strip().lower()
    if curve not in ("linear", "ease_in_out"):
        raise ValueError("config.json 'animation.curve' must be 'linear' or 'ease_in_out'.")

    sub_raw = raw.get("subtitles", {})
    if not isinstance(sub_raw, dict):
        raise ValueError("Invalid 'subtitles' section in config.json.")

    max_lines = int(sub_raw.get("subtitle_max_lines", sub_raw.get("max_lines", 2)))
    if max_lines < 1 or max_lines > 2:
        raise ValueError("config.json 'subtitle_max_lines' must be 1 or 2.")

    max_chars_per_line = int(
        sub_raw.get("subtitle_max_chars_per_line", sub_raw.get("max_chars_per_line", 26))
    )
    if max_chars_per_line < 10:
        raise ValueError("config.json 'subtitle_max_chars_per_line' must be at least 10.")

    font_name = str(sub_raw.get("subtitle_font", sub_raw.get("font", "Roboto"))).strip() or "Roboto"
    font_size = int(sub_raw.get("subtitle_font_size", sub_raw.get("font_size", 58)))
    if font_size <= 0:
        raise ValueError("config.json 'subtitle_font_size' must be greater than 0.")

    primary_color = _normalize_ass_color(
        sub_raw.get("subtitle_primary_color", sub_raw.get("font_color", "&H0033EBFF")),
        "&H0033EBFF",
    )
    outline_color = _normalize_ass_color(
        sub_raw.get("subtitle_outline_color", "&H00000000"),
        "&H00000000",
    )
    back_color = _normalize_ass_color(
        sub_raw.get("subtitle_back_color", "&H80000000"),
        "&H80000000",
    )

    outline_width = float(sub_raw.get("subtitle_outline_width", 2))
    if outline_width < 0:
        raise ValueError("config.json 'subtitle_outline_width' must be non-negative.")

    shadow_depth = float(sub_raw.get("subtitle_shadow_depth", 2))
    if shadow_depth < 0:
        raise ValueError("config.json 'subtitle_shadow_depth' must be non-negative.")

    margin_v = int(sub_raw.get("subtitle_margin_v", 0))
    margin_h = int(sub_raw.get("subtitle_margin_h", 50))
    if margin_h < 0:
        raise ValueError("config.json 'subtitle_margin_h' must be non-negative.")

    h_pos = str(sub_raw.get("horizontal_position", "center")).strip().lower() or "center"
    if h_pos not in ("left", "center", "right"):
        raise ValueError("config.json 'subtitles.horizontal_position' must be left, center, or right.")

    v_pos = str(sub_raw.get("vertical_position", "center")).strip().lower() or "center"
    if v_pos not in ("top", "center", "bottom"):
        raise ValueError("config.json 'subtitles.vertical_position' must be top, center, or bottom.")

    ffmpeg_raw = raw.get("ffmpeg", {})
    if not isinstance(ffmpeg_raw, dict):
        raise ValueError("Invalid 'ffmpeg' section in config.json.")
    ffmpeg_exe = str(ffmpeg_raw.get("executable", "ffmpeg")).strip() or "ffmpeg"

    output_cfg = raw.get("output", {})
    if not isinstance(output_cfg, dict):
        raise ValueError("Invalid 'output' section in config.json.")
    output_dir = str(output_cfg.get("directory", "output")).strip() or "output"

    raw_copy_dest = raw.get("final_video_copy", output_cfg.get("final_video_copy", ""))
    final_video_copy = str(raw_copy_dest).strip() if raw_copy_dest is not None else ""

    return {
        "tts": {
            "voice": voice,
            "speed": speed,
            "sample_rate": sample_rate,
            "lang_code": lang_code,
            "repo_id": repo_id,
        },
        "video": {
            "width": width,
            "height": height,
            "fps": fps,
        },
        "animation": {
            "anim_duration": anim_duration,
            "curve": curve,
        },
        "subtitles": {
            "burn_subtitles": bool(sub_raw.get("burn_subtitles", False)),
            "subtitle_font": font_name,
            "subtitle_font_size": font_size,
            "subtitle_primary_color": primary_color,
            "subtitle_outline_color": outline_color,
            "subtitle_back_color": back_color,
            "subtitle_outline_width": outline_width,
            "subtitle_shadow_depth": shadow_depth,
            "subtitle_margin_v": margin_v,
            "subtitle_margin_h": margin_h,
            "subtitle_max_chars_per_line": max_chars_per_line,
            "subtitle_max_lines": max_lines,
            "horizontal_position": h_pos,
            "vertical_position": v_pos,
        },
        "ffmpeg": {
            "executable": ffmpeg_exe,
        },
        "output": {
            "directory": output_dir,
        },
        "final_video_copy": final_video_copy,
    }


def load_secrets(secrets_path: Path) -> dict[str, str]:
    """Load and validate Cloudflare credentials from secrets.json."""
    if not secrets_path.exists():
        raise FileNotFoundError(f"Secrets file not found: {secrets_path}")

    raw = json.loads(secrets_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("secrets.json must contain a JSON object.")

    account_id = str(raw.get("cloudflare_account_id", "")).strip()
    api_token = str(raw.get("cloudflare_api_token", "")).strip()

    if not account_id or account_id == "YOUR_ACCOUNT_ID":
        raise ValueError("secrets.json 'cloudflare_account_id' must be configured.")
    if not api_token or api_token == "YOUR_API_TOKEN":
        raise ValueError("secrets.json 'cloudflare_api_token' must be configured.")

    return {
        "cloudflare_account_id": account_id,
        "cloudflare_api_token": api_token,
    }


def sanitize_filename(title: str) -> str:
    """Sanitize a title for safe use as a Windows filename while keeping original title separate."""
    cleaned = re.sub(r'[<>:"/\\|?*]+', "", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(".")
    return cleaned or "untitled_video"


def ensure_output_directories(base_output_dir: Path) -> dict[str, Path]:
    """Create required output directories if they do not already exist."""
    dirs = {
        "root": base_output_dir,
        "audio": base_output_dir / "audio",
        "images": base_output_dir / "images",
        "videos": base_output_dir / "videos",
        "sub": base_output_dir / "sub",
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    return dirs


def parse_script_file(script_path: Path) -> dict[str, Any]:
    """Read script.txt, extract TITLE, and parse raw segments."""
    if not script_path.exists():
        raise FileNotFoundError(f"Script file not found: {script_path}")

    content = script_path.read_text(encoding="utf-8")
    lines = content.splitlines()

    title: str | None = None
    body_start_idx = 0

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        title_match = re.match(r"^TITLE\s*:\s*(.*)$", stripped, re.IGNORECASE)
        if title_match:
            title = title_match.group(1).strip()
            body_start_idx = idx + 1
        break

    if not title:
        raise ValueError("Missing or empty TITLE: header at the top of script.txt.")

    field_header_re = re.compile(
        r"^(ID|NARRATION|IMAGE_PROMPT|ANIMATION_PROMPT)\s*:\s*(.*)$",
        re.IGNORECASE,
    )

    segments: list[dict[str, str]] = []
    current_seg: dict[str, str] | None = None
    current_field: str | None = None

    for line_no, raw_line in enumerate(lines[body_start_idx:], start=body_start_idx + 1):
        match = field_header_re.match(raw_line.strip())
        if match:
            header = match.group(1).upper()
            initial_val = match.group(2).strip()

            if header == "ID":
                if current_seg is not None:
                    segments.append(current_seg)
                current_seg = {
                    "id": initial_val,
                    "narration": "",
                    "image_prompt": "",
                    "animation_prompt": "",
                }
                current_field = "id"
            else:
                if current_seg is None:
                    raise ValueError(
                        f"Line {line_no}: Found '{header}:' before any 'ID:' segment header."
                    )
                field_key = header.lower()
                if current_seg[field_key]:
                    raise ValueError(
                        f"Line {line_no}: Duplicate '{header}:' in segment '{current_seg.get('id') or 'unknown'}'."
                    )
                current_seg[field_key] = initial_val
                current_field = field_key
        else:
            if current_seg is None:
                if raw_line.strip():
                    raise ValueError(f"Line {line_no}: Unexpected text before first ID: {raw_line!r}")
                continue

            if current_field == "id":
                if raw_line.strip():
                    raise ValueError(
                        f"Line {line_no}: Unexpected multiline content under ID in segment '{current_seg['id']}'."
                    )
                current_field = None
                continue

            if current_field in ("narration", "image_prompt", "animation_prompt"):
                if current_seg[current_field]:
                    current_seg[current_field] += "\n" + raw_line.rstrip()
                else:
                    current_seg[current_field] = raw_line.strip()

    if current_seg is not None:
        segments.append(current_seg)

    if not segments:
        raise ValueError("No segments found in script.txt.")

    return {
        "title": title,
        "safe_title": sanitize_filename(title),
        "segments": segments,
    }


def validate_segments(segments: list[dict[str, str]]) -> list[dict[str, str]]:
    """Validate segment IDs, uniqueness, and required fields."""
    seen_ids: set[str] = set()
    validated: list[dict[str, str]] = []

    for idx, seg in enumerate(segments, start=1):
        seg_id = seg.get("id", "").strip()
        if not seg_id:
            raise ValueError(f"Segment #{idx} is missing a valid ID.")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", seg_id):
            raise ValueError(
                f"Segment #{idx} has invalid ID '{seg_id}'. Use letters, numbers, '_' or '-'."
            )
        if seg_id in seen_ids:
            raise ValueError(f"Duplicate segment ID '{seg_id}' found in script.txt.")
        seen_ids.add(seg_id)

        narration = seg.get("narration", "").strip()
        if not narration:
            raise ValueError(f"Segment '{seg_id}' is missing NARRATION text.")

        image_prompt = seg.get("image_prompt", "").strip()
        if not image_prompt:
            raise ValueError(f"Segment '{seg_id}' is missing IMAGE_PROMPT text.")

        animation_prompt = seg.get("animation_prompt", "").strip()

        validated.append(
            {
                "id": seg_id,
                "narration": narration,
                "image_prompt": image_prompt,
                "animation_prompt": animation_prompt,
            }
        )

    return validated


def get_audio_segment_fingerprint(
    segment: dict[str, str],
    voice: str,
    speed: float,
    sample_rate: int,
    lang_code: str,
    repo_id: str,
) -> str:
    """Compute fingerprint for a single segment's audio output."""
    return compute_fingerprint(
        {
            "stage": "audio_segment_v1",
            "id": segment["id"],
            "narration": segment["narration"],
            "voice": voice,
            "speed": speed,
            "sample_rate": sample_rate,
            "lang_code": lang_code,
            "repo_id": repo_id,
        }
    )


def try_reuse_cached_audio(
    wav_path: Path,
    meta_path: Path,
    expected_fingerprint: str,
    expected_sample_rate: int,
) -> float | None:
    """Return cached audio duration in seconds if WAV and metadata are valid, else None."""
    if not wav_path.exists() or not wav_path.is_file() or wav_path.stat().st_size == 0:
        return None
    meta = read_json_safe(meta_path)
    if not meta or meta.get("fingerprint") != expected_fingerprint:
        return None
    try:
        info = sf.info(str(wav_path))
        if info.samplerate != expected_sample_rate or info.duration <= 0:
            return None
        return float(info.frames / info.samplerate)
    except Exception:
        return None


def initialize_kokoro(lang_code: str, repo_id: str) -> Any:
    """Initialize Kokoro KPipeline locally."""
    from kokoro import KPipeline

    return KPipeline(lang_code=lang_code, repo_id=repo_id)


def generate_audio_segment(
    pipeline: Any,
    text: str,
    voice: str,
    speed: float,
    sample_rate: int,
    output_wav_path: Path,
) -> float:
    """Generate speech for a single segment, save WAV, and return duration in seconds."""
    chunks: list[np.ndarray] = []
    for _, _, audio in pipeline(text, voice=voice, speed=speed):
        if hasattr(audio, "detach"):
            arr = audio.detach().cpu().numpy()
        else:
            arr = np.asarray(audio)
        chunks.append(np.asarray(arr, dtype=np.float32).reshape(-1))

    if not chunks:
        raise RuntimeError("Kokoro returned no audio chunks.")

    waveform = np.concatenate(chunks)
    if not np.isfinite(waveform).all() or waveform.size == 0:
        raise ValueError("Generated waveform is empty or contains non-finite values.")

    sf.write(str(output_wav_path), waveform, sample_rate, subtype="PCM_16")
    duration = float(len(waveform) / sample_rate)

    del chunks, waveform
    gc.collect()
    return duration


def generate_all_audio(
    segments: list[dict[str, str]],
    audio_dir: Path,
    voice: str,
    speed: float,
    sample_rate: int,
    lang_code: str,
    repo_id: str,
) -> list[dict[str, Any]]:
    """Generate or reuse cached audio for all segments in order."""
    log = get_logger()
    pipeline: Any = None
    results: list[dict[str, Any]] = []

    try:
        for seg in segments:
            seg_t0 = time.perf_counter()
            seg_id = seg["id"]
            wav_path = audio_dir / f"{seg_id}.wav"
            meta_path = audio_dir / f"{seg_id}.json"
            fingerprint = get_audio_segment_fingerprint(
                segment=seg,
                voice=voice,
                speed=speed,
                sample_rate=sample_rate,
                lang_code=lang_code,
                repo_id=repo_id,
            )

            cached_duration = try_reuse_cached_audio(
                wav_path=wav_path,
                meta_path=meta_path,
                expected_fingerprint=fingerprint,
                expected_sample_rate=sample_rate,
            )
            if cached_duration is not None:
                elapsed = format_elapsed(time.perf_counter() - seg_t0)
                log.info(f"      Segment {seg_id}: cached ({cached_duration:.2f}s audio) [{elapsed}]")
                results.append(
                    {
                        "id": seg_id,
                        "audio_path": wav_path,
                        "duration": cached_duration,
                        "fingerprint": fingerprint,
                    }
                )
                continue

            if pipeline is None:
                init_t0 = time.perf_counter()
                log.info("      Initializing Kokoro TTS model...")
                pipeline = initialize_kokoro(lang_code=lang_code, repo_id=repo_id)
                log.info(f"      Kokoro TTS ready [{format_elapsed(time.perf_counter() - init_t0)}]")

            gen_t0 = time.perf_counter()
            log.info(f"      Segment {seg_id}: generating audio...")
            duration = generate_audio_segment(
                pipeline=pipeline,
                text=seg["narration"],
                voice=voice,
                speed=speed,
                sample_rate=sample_rate,
                output_wav_path=wav_path,
            )
            write_json_atomic(
                meta_path,
                {
                    "id": seg_id,
                    "voice": voice,
                    "speed": speed,
                    "sample_rate": sample_rate,
                    "duration": duration,
                    "fingerprint": fingerprint,
                },
            )
            elapsed = format_elapsed(time.perf_counter() - gen_t0)
            log.info(f"      Segment {seg_id}: completed ({duration:.2f}s audio) [took {elapsed}]")
            results.append(
                {
                    "id": seg_id,
                    "audio_path": wav_path,
                    "duration": duration,
                    "fingerprint": fingerprint,
                }
            )
    finally:
        if pipeline is not None:
            del pipeline
            gc.collect()

    return results


def assemble_narration(
    audio_items: list[dict[str, Any]],
    sample_rate: int,
    output_narration_path: Path,
    meta_path: Path,
) -> tuple[float, list[dict[str, Any]], bool]:
    """Concatenate segment WAV files into output/narration.wav with caching."""
    timeline: list[dict[str, Any]] = []
    cursor_seconds = 0.0
    for item in audio_items:
        actual_duration = float(item["duration"])
        start_seconds = cursor_seconds
        end_seconds = start_seconds + actual_duration
        timeline.append(
            {
                "id": item["id"],
                "audio_path": Path(item["audio_path"]),
                "start_seconds": start_seconds,
                "end_seconds": end_seconds,
                "duration": actual_duration,
            }
        )
        cursor_seconds = end_seconds

    narration_fp = compute_fingerprint(
        {
            "stage": "assembled_narration_v1",
            "sample_rate": sample_rate,
            "segments": [
                {
                    "id": item["id"],
                    "duration": round(float(item["duration"]), 6),
                    "fingerprint": item.get("fingerprint", ""),
                }
                for item in audio_items
            ],
        }
    )

    cached_meta = read_json_safe(meta_path)
    if (
        output_narration_path.exists()
        and output_narration_path.stat().st_size > 0
        and cached_meta
        and cached_meta.get("fingerprint") == narration_fp
    ):
        try:
            info = sf.info(str(output_narration_path))
            if info.samplerate == sample_rate and info.duration > 0:
                return float(info.frames / info.samplerate), timeline, True
        except Exception:
            pass

    total_samples = 0
    with sf.SoundFile(
        str(output_narration_path),
        mode="w",
        samplerate=sample_rate,
        channels=1,
        subtype="PCM_16",
    ) as out_wav:
        for item in audio_items:
            seg_id = item["id"]
            wav_path = Path(item["audio_path"])
            data, sr = sf.read(str(wav_path), dtype="float32")
            if sr != sample_rate:
                raise ValueError(
                    f"Sample rate mismatch for segment '{seg_id}': expected {sample_rate}, got {sr}."
                )
            mono = data if data.ndim == 1 else np.mean(data, axis=1).astype(np.float32)
            out_wav.write(mono)
            total_samples += len(mono)
            del data, mono

    gc.collect()
    actual_total_duration = float(total_samples / sample_rate)
    write_json_atomic(
        meta_path,
        {
            "fingerprint": narration_fp,
            "sample_rate": sample_rate,
            "total_duration": actual_total_duration,
        },
    )
    return actual_total_duration, timeline, False


def format_srt_timestamp(seconds: float) -> str:
    """Format seconds as SRT timestamp HH:MM:SS,mmm."""
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def format_ass_timestamp(seconds: float) -> str:
    """Format seconds as ASS timestamp H:MM:SS.cc (centiseconds)."""
    total_cs = max(0, int(round(seconds * 100)))
    hours, rem = divmod(total_cs, 360_000)
    minutes, rem = divmod(rem, 6_000)
    secs, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    """Escape ASS control characters and convert line breaks to \\N."""
    escaped = text.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}")
    return escaped.replace("\r\n", "\n").replace("\n", r"\N")


def split_text_into_phrases(text: str, max_chars_per_cue: int) -> list[str]:
    """Split segment narration into readable sentences and phrases."""
    normalized = re.sub(r"\s+", " ", text.strip())
    if not normalized:
        return []

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", normalized) if s.strip()]
    phrases: list[str] = []

    for sentence in sentences:
        if len(sentence) <= max_chars_per_cue:
            phrases.append(sentence)
            continue

        clauses = [c.strip() for c in re.split(r"(?<=[,;:])\s+", sentence) if c.strip()]
        current_clause = ""
        for clause in clauses:
            candidate = f"{current_clause} {clause}".strip() if current_clause else clause
            if len(candidate) <= max_chars_per_cue:
                current_clause = candidate
            else:
                if current_clause:
                    phrases.append(current_clause)
                if len(clause) <= max_chars_per_cue:
                    current_clause = clause
                else:
                    words = clause.split(" ")
                    chunk = ""
                    for word in words:
                        test = f"{chunk} {word}".strip() if chunk else word
                        if len(test) <= max_chars_per_cue:
                            chunk = test
                        else:
                            if chunk:
                                phrases.append(chunk)
                            chunk = word
                    current_clause = chunk

        if current_clause:
            phrases.append(current_clause)

    return phrases


def wrap_subtitle_cue(phrase: str, max_chars_per_line: int, max_lines: int) -> list[str]:
    """Wrap a phrase into at most max_lines readable lines."""
    effective_max_lines = min(max(1, max_lines), 2)
    lines = textwrap.wrap(
        phrase,
        width=max_chars_per_line,
        break_long_words=False,
        break_on_hyphens=False,
    )
    if not lines:
        return [phrase]
    if len(lines) <= effective_max_lines:
        return lines

    kept = lines[: effective_max_lines - 1]
    overflow = " ".join(lines[effective_max_lines - 1 :])
    kept.append(overflow)
    return kept


def compute_phrase_weight(phrase: str) -> float:
    """Compute relative timing weight accounting for character count and punctuation pauses."""
    char_weight = max(float(len(re.sub(r"\s+", "", phrase))), 1.0)
    punctuation_bonus = 0.0
    if phrase.endswith((".", "!", "?")):
        punctuation_bonus = 4.0
    elif phrase.endswith((",", ";", ":")):
        punctuation_bonus = 2.0
    return char_weight + punctuation_bonus


def generate_srt(
    segments: list[dict[str, str]],
    timeline: list[dict[str, Any]],
    output_srt_path: Path,
    meta_path: Path,
    max_lines: int = 2,
    max_chars_per_line: int = 26,
) -> tuple[list[dict[str, Any]], bool]:
    """Generate or reuse cached output/sub/subtitles.srt synchronized with audio."""
    cleaned_narrations = [clean_narration_for_subtitles(seg["narration"]) for seg in segments]

    srt_fp = compute_fingerprint(
        {
            "stage": "subtitles_srt_v2",
            "max_lines": max_lines,
            "max_chars_per_line": max_chars_per_line,
            "items": [
                {
                    "id": seg["id"],
                    "narration": clean_text,
                    "start": round(float(entry["start_seconds"]), 6),
                    "end": round(float(entry["end_seconds"]), 6),
                }
                for seg, clean_text, entry in zip(segments, cleaned_narrations, timeline)
            ],
        }
    )

    cached_meta = read_json_safe(meta_path)
    if (
        output_srt_path.exists()
        and output_srt_path.stat().st_size > 0
        and cached_meta
        and cached_meta.get("fingerprint") == srt_fp
    ):
        return cached_meta.get("cues", []), True

    timeline_by_id = {entry["id"]: entry for entry in timeline}
    max_chars_per_cue = max_chars_per_line * min(max(1, max_lines), 2)

    cues: list[dict[str, Any]] = []
    cue_index = 1

    for seg, clean_text in zip(segments, cleaned_narrations):
        seg_id = seg["id"]
        if seg_id not in timeline_by_id:
            raise ValueError(f"Missing timeline entry for segment '{seg_id}'.")

        entry = timeline_by_id[seg_id]
        seg_start = float(entry["start_seconds"])
        seg_end = float(entry["end_seconds"])
        seg_duration = max(seg_end - seg_start, 0.001)

        phrases = split_text_into_phrases(clean_text, max_chars_per_cue=max_chars_per_cue)
        if not phrases:
            continue

        weights = [compute_phrase_weight(p) for p in phrases]
        total_weight = sum(weights)

        cursor = seg_start
        for idx, (phrase, weight) in enumerate(zip(phrases, weights)):
            if idx == len(phrases) - 1:
                cue_end = seg_end
            else:
                cue_end = cursor + seg_duration * (weight / total_weight)

            wrapped_lines = wrap_subtitle_cue(
                phrase=phrase,
                max_chars_per_line=max_chars_per_line,
                max_lines=max_lines,
            )
            cues.append(
                {
                    "index": cue_index,
                    "segment_id": seg_id,
                    "start_seconds": cursor,
                    "end_seconds": cue_end,
                    "lines": wrapped_lines,
                    "text": "\n".join(wrapped_lines),
                }
            )
            cue_index += 1
            cursor = cue_end

    srt_blocks: list[str] = []
    for cue in cues:
        start_ts = format_srt_timestamp(cue["start_seconds"])
        end_ts = format_srt_timestamp(cue["end_seconds"])
        srt_blocks.append(f"{cue['index']}\n{start_ts} --> {end_ts}\n{cue['text']}\n")

    output_srt_path.write_text("\n".join(srt_blocks), encoding="utf-8")
    write_json_atomic(
        meta_path,
        {
            "fingerprint": srt_fp,
            "cue_count": len(cues),
            "cues": cues,
        },
    )
    return cues, False


def write_ass_file(
    cues: list[dict[str, Any]],
    output_ass_path: Path,
    sub_cfg: dict[str, Any],
    play_res_x: int,
    play_res_y: int,
) -> Path:
    """Write an ASS file with PlayRes matching video pixel dimensions."""
    font_name = str(sub_cfg.get("subtitle_font", "Roboto")).replace(",", " ").replace(":", " ")
    font_size = int(sub_cfg.get("subtitle_font_size", 58))
    primary_color = str(sub_cfg.get("subtitle_primary_color", "&H0033EBFF"))
    outline_color = str(sub_cfg.get("subtitle_outline_color", "&H00000000"))
    back_color = str(sub_cfg.get("subtitle_back_color", "&H80000000"))
    outline_width = sub_cfg.get("subtitle_outline_width", 2)
    shadow_depth = sub_cfg.get("subtitle_shadow_depth", 2)
    margin_v = int(sub_cfg.get("subtitle_margin_v", 0))
    margin_h = int(sub_cfg.get("subtitle_margin_h", 50))
    alignment = _compute_ass_alignment(
        str(sub_cfg.get("horizontal_position", "center")),
        str(sub_cfg.get("vertical_position", "center")),
    )

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {play_res_x}",
        f"PlayResY: {play_res_y}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding"
        ),
        (
            f"Style: Default,{font_name},{font_size},{primary_color},&H000000FF,"
            f"{outline_color},{back_color},-1,0,0,0,100,100,0,0,1,"
            f"{outline_width},{shadow_depth},{alignment},{margin_h},{margin_h},{margin_v},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for cue in cues:
        start_ts = format_ass_timestamp(float(cue["start_seconds"]))
        end_ts = format_ass_timestamp(float(cue["end_seconds"]))
        text = _escape_ass_text(str(cue["text"]))
        lines.append(f"Dialogue: 0,{start_ts},{end_ts},Default,,0,0,0,,{text}")

    output_ass_path.parent.mkdir(parents=True, exist_ok=True)
    output_ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_ass_path


def _sanitize_error_message(message: str, account_id: str, api_token: str) -> str:
    """Redact credentials if they ever appear in error messages."""
    redacted = message
    if account_id:
        redacted = redacted.replace(account_id, "<REDACTED_ACCOUNT_ID>")
    if api_token:
        redacted = redacted.replace(api_token, "<REDACTED_API_TOKEN>")
    return redacted


def _log_http_error_to_file(
    response: requests.Response,
    account_id: str,
    api_token: str,
) -> None:
    """Write the complete HTTP error response to the configured error log only."""
    logger = get_logger()
    raw_headers = "\\n".join(
        f"{key}: {value}" for key, value in response.headers.items()
    )
    raw_body = response.text or "<empty response body>"
    details = (
        "Cloudflare Workers AI HTTP error response\\n"
        f"Status: HTTP {response.status_code} {response.reason or ''}\\n"
        "Response headers:\\n"
        f"{raw_headers or '<no response headers>'}\\n"
        "Raw response body:\\n"
        f"{raw_body}\\n"
    )
    details = _sanitize_error_message(details, account_id, api_token)

    # Send this detailed record to FileHandler(s) only, keeping the terminal concise.
    record = logger.makeRecord(
        logger.name,
        logging.ERROR,
        __file__,
        0,
        details,
        (),
        None,
    )
    for handler in logger.handlers:
        if isinstance(handler, logging.FileHandler) and record.levelno >= handler.level:
            handler.handle(record)


def get_image_fingerprint(segment: dict[str, str]) -> str:
    """Compute fingerprint for a segment's generated image."""
    return compute_fingerprint(
        {
            "stage": "cloudflare_image_v1",
            "id": segment["id"],
            "image_prompt": segment["image_prompt"],
            "model": CLOUDFLARE_FLUX_MODEL,
        }
    )


def try_reuse_cached_image(image_path: Path, meta_path: Path, expected_fingerprint: str) -> bool:
    """Return True if output/images/<ID>.png exists, is valid, and matches fingerprint."""
    if not image_path.exists() or not image_path.is_file() or image_path.stat().st_size == 0:
        return False
    meta = read_json_safe(meta_path)
    if not meta or meta.get("fingerprint") != expected_fingerprint:
        return False
    try:
        with Image.open(image_path) as img:
            img.verify()
        with Image.open(image_path) as img:
            w, h = img.size
            return w > 0 and h > 0
    except Exception:
        return False


def _decode_cloudflare_image_response(response: requests.Response) -> bytes:
    """Extract raw image bytes from Cloudflare Workers AI response (JSON base64 or binary)."""
    content_type = (response.headers.get("Content-Type") or "").lower()
    raw_bytes = response.content
    if not raw_bytes:
        raise RuntimeError("Cloudflare Workers AI returned an empty response body.")

    if "application/json" in content_type or raw_bytes.lstrip().startswith(b"{"):
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError("Invalid JSON response from Cloudflare Workers AI.") from exc

        if not payload.get("success", True):
            errors = payload.get("errors") or []
            err_msg = "; ".join(
                str(item.get("message", item)) if isinstance(item, dict) else str(item)
                for item in errors
            )
            raise RuntimeError(f"Cloudflare Workers AI API error: {err_msg or 'request failed'}")

        result = payload.get("result")
        b64_data: str | None = None
        if isinstance(result, dict):
            for key in ("image", "b64_json", "result"):
                val = result.get(key)
                if isinstance(val, str) and val.strip():
                    b64_data = val.strip()
                    break
        elif isinstance(result, str) and result.strip():
            b64_data = result.strip()

        if not b64_data:
            raise RuntimeError("Cloudflare Workers AI JSON response did not contain image data.")

        try:
            return base64.b64decode(b64_data)
        except Exception as exc:
            raise RuntimeError("Failed to decode base64 image from Cloudflare response.") from exc

    return raw_bytes


def generate_one_image(
    prompt: str,
    account_id: str,
    api_token: str,
    output_image_path: Path,
    timeout_seconds: int = 120,
) -> tuple[int, int]:
    """Generate a single image via Cloudflare Workers AI and save as PNG without scaling."""
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/{account_id}"
        f"/ai/run/{CLOUDFLARE_FLUX_MODEL}"
    )
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    payload = {"prompt": prompt}

    try:
        response = requests.post(url, headers=headers, json=payload, timeout=timeout_seconds)

        if response.status_code >= 400:
            _log_http_error_to_file(response, account_id, api_token)

        if response.status_code == 429:
            raise RuntimeError("Cloudflare Workers AI rate limit exceeded (HTTP 429).")
        if response.status_code >= 400:
            raw_err = _sanitize_error_message(response.text or "", account_id, api_token)
            detail = f" — {raw_err.strip()[:400]}" if raw_err.strip() else ""
            raise RuntimeError(
                f"Cloudflare Workers AI request failed with HTTP {response.status_code}{detail}."
            )

        image_bytes = _decode_cloudflare_image_response(response)
        with Image.open(io.BytesIO(image_bytes)) as img:
            rgb_img = img.convert("RGB")
            width, height = rgb_img.size
            if width <= 0 or height <= 0:
                raise RuntimeError("Decoded image has invalid dimensions.")
            output_image_path.parent.mkdir(parents=True, exist_ok=True)
            rgb_img.save(output_image_path, format="PNG")
            return width, height
    except Exception as exc:
        safe_msg = _sanitize_error_message(str(exc), account_id, api_token)
        raise RuntimeError(safe_msg) from None


def generate_all_images(
    segments: list[dict[str, str]],
    images_dir: Path,
    account_id: str,
    api_token: str,
) -> list[dict[str, Any]]:
    """Generate or reuse cached images for all segments in script order."""
    log = get_logger()
    results: list[dict[str, Any]] = []

    for seg in segments:
        seg_t0 = time.perf_counter()
        seg_id = seg["id"]
        img_path = images_dir / f"{seg_id}.png"
        meta_path = images_dir / f"{seg_id}.json"
        fingerprint = get_image_fingerprint(seg)

        if try_reuse_cached_image(img_path, meta_path, fingerprint):
            with Image.open(img_path) as existing:
                w, h = existing.size
            elapsed = format_elapsed(time.perf_counter() - seg_t0)
            log.info(f"      Segment {seg_id}: cached ({w}x{h}) [{elapsed}]")
            results.append({"id": seg_id, "image_path": img_path, "width": w, "height": h})
            continue

        gen_t0 = time.perf_counter()
        log.info(f"      Segment {seg_id}: generating image...")
        try:
            w, h = generate_one_image(
                prompt=seg["image_prompt"],
                account_id=account_id,
                api_token=api_token,
                output_image_path=img_path,
            )
        except Exception as exc:
            safe_exc = _sanitize_error_message(str(exc), account_id, api_token)
            raise RuntimeError(f"Segment {seg_id} image generation failed: {safe_exc}") from None

        write_json_atomic(
            meta_path,
            {
                "id": seg_id,
                "model": CLOUDFLARE_FLUX_MODEL,
                "width": w,
                "height": h,
                "fingerprint": fingerprint,
            },
        )
        elapsed = format_elapsed(time.perf_counter() - gen_t0)
        log.info(f"      Segment {seg_id}: completed ({w}x{h}) [took {elapsed}]")
        results.append({"id": seg_id, "image_path": img_path, "width": w, "height": h})

    return results


def choose_start_direction(segment_id: str) -> str:
    """Deterministically pick 'left_to_right' or 'right_to_left' per segment ID."""
    digest = hashlib.sha256(segment_id.encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    return rng.choice(["left_to_right", "right_to_left"])


def build_horizontal_pan_expression(
    start_direction: str,
    anim_duration: float,
    curve: str,
    travel_px: int = PAN_TRAVEL_PX,
) -> str:
    """Build FFmpeg crop x-expression in [0, travel_px] for alternating left/right pan."""
    dur_str = f"{anim_duration:.6f}"
    k_expr = f"floor(t/{dur_str})"
    u_expr = f"((t-{k_expr}*{dur_str})/{dur_str})"

    if curve == "ease_in_out":
        eased_u = f"(0.5-0.5*cos(PI*{u_expr}))"
    else:
        eased_u = u_expr

    is_odd_expr = f"({k_expr}-2*floor({k_expr}/2))"
    dir_prog = f"if(eq({is_odd_expr},0),{eased_u},(1-{eased_u}))"

    if start_direction == "left_to_right":
        return f"({travel_px})*({dir_prog})"
    if start_direction == "right_to_left":
        return f"({travel_px})*(1-({dir_prog}))"
    raise ValueError(f"Unsupported start direction: {start_direction}")


def get_video_segment_fingerprint(
    segment_id: str,
    image_path: Path,
    duration: float,
    start_direction: str,
    width: int,
    height: int,
    fps: int,
    anim_duration: float,
    curve: str,
) -> str:
    """Compute fingerprint for a single animated video segment."""
    stat = image_path.stat()
    return compute_fingerprint(
        {
            "stage": "video_segment_pan_v2",
            "id": segment_id,
            "image_size": stat.st_size,
            "image_mtime_ns": stat.st_mtime_ns,
            "duration": round(float(duration), 6),
            "start_direction": start_direction,
            "width": width,
            "height": height,
            "fps": fps,
            "anim_duration": anim_duration,
            "curve": curve,
            "travel_px": max(width, height) - width,
        }
    )


def try_reuse_cached_video(
    video_path: Path,
    meta_path: Path,
    expected_fingerprint: str,
    expected_duration: float,
) -> bool:
    """Return True if segment video exists, matches fingerprint, and has matching duration."""
    if not video_path.exists() or not video_path.is_file() or video_path.stat().st_size == 0:
        return False
    meta = read_json_safe(meta_path)
    if not meta or meta.get("fingerprint") != expected_fingerprint:
        return False
    cached_dur = float(meta.get("duration", 0.0))
    return abs(cached_dur - expected_duration) <= 0.1


def generate_one_video_segment(
    ffmpeg_exe: str,
    image_path: Path,
    output_video_path: Path,
    duration: float,
    start_direction: str,
    width: int,
    height: int,
    fps: int,
    anim_duration: float,
    curve: str,
) -> None:
    """Render a single horizontal-panning segment MP4 matching exact audio duration."""
    if not image_path.exists():
        raise FileNotFoundError(f"Source image missing for animation: {image_path}")
    if duration <= 0:
        raise ValueError(f"Invalid segment duration {duration} for {image_path}")

    resolved_ffmpeg = resolve_ffmpeg_executable(ffmpeg_exe)
    scale_size = max(width, height)
    travel_px = max(0, scale_size - width)
    x_expr = build_horizontal_pan_expression(
        start_direction=start_direction,
        anim_duration=anim_duration,
        curve=curve,
        travel_px=travel_px,
    )

    vf = (
        f"scale={scale_size}:{scale_size}:force_original_aspect_ratio=decrease,"
        f"pad={scale_size}:{scale_size}:(ow-iw)/2:(oh-ih)/2,"
        f"fps={fps},"
        f"crop={width}:{height}:x='{x_expr}':y=0,"
        f"format=yuv420p"
    )

    cmd = [
        resolved_ffmpeg,
        "-y",
        "-loop",
        "1",
        "-framerate",
        str(fps),
        "-i",
        str(image_path),
        "-vf",
        vf,
        "-t",
        f"{duration:.6f}",
        "-r",
        str(fps),
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-an",
        str(output_video_path),
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        tail = (result.stderr or "").strip()[-1500:]
        raise RuntimeError(f"FFmpeg animation failed for {image_path.name}: {tail}")


def generate_all_videos(
    segments: list[dict[str, str]],
    timeline: list[dict[str, Any]],
    images_dir: Path,
    videos_dir: Path,
    ffmpeg_exe: str,
    width: int,
    height: int,
    fps: int,
    anim_duration: float,
    curve: str,
) -> list[dict[str, Any]]:
    """Generate or reuse cached horizontal-panning video segments in script order."""
    log = get_logger()
    resolved_ffmpeg = resolve_ffmpeg_executable(ffmpeg_exe)
    timeline_by_id = {entry["id"]: entry for entry in timeline}
    results: list[dict[str, Any]] = []

    for seg in segments:
        seg_t0 = time.perf_counter()
        seg_id = seg["id"]
        if seg_id not in timeline_by_id:
            raise ValueError(f"Missing audio timeline for segment '{seg_id}'.")

        duration = float(timeline_by_id[seg_id]["duration"])
        image_path = images_dir / f"{seg_id}.png"
        video_path = videos_dir / f"{seg_id}.mp4"
        meta_path = videos_dir / f"{seg_id}.json"
        start_direction = choose_start_direction(seg_id)

        fingerprint = get_video_segment_fingerprint(
            segment_id=seg_id,
            image_path=image_path,
            duration=duration,
            start_direction=start_direction,
            width=width,
            height=height,
            fps=fps,
            anim_duration=anim_duration,
            curve=curve,
        )

        if try_reuse_cached_video(video_path, meta_path, fingerprint, duration):
            elapsed = format_elapsed(time.perf_counter() - seg_t0)
            log.info(f"      Segment {seg_id}: cached ({duration:.2f}s, {start_direction}) [{elapsed}]")
            results.append(
                {
                    "id": seg_id,
                    "video_path": video_path,
                    "duration": duration,
                    "start_direction": start_direction,
                }
            )
            continue

        anim_t0 = time.perf_counter()
        log.info(f"      Segment {seg_id}: animating ({start_direction}, {curve}, {duration:.2f}s)...")
        generate_one_video_segment(
            ffmpeg_exe=resolved_ffmpeg,
            image_path=image_path,
            output_video_path=video_path,
            duration=duration,
            start_direction=start_direction,
            width=width,
            height=height,
            fps=fps,
            anim_duration=anim_duration,
            curve=curve,
        )
        write_json_atomic(
            meta_path,
            {
                "id": seg_id,
                "duration": duration,
                "start_direction": start_direction,
                "width": width,
                "height": height,
                "fps": fps,
                "anim_duration": anim_duration,
                "curve": curve,
                "fingerprint": fingerprint,
            },
        )
        elapsed = format_elapsed(time.perf_counter() - anim_t0)
        log.info(f"      Segment {seg_id}: animation completed [took {elapsed}]")
        results.append(
            {
                "id": seg_id,
                "video_path": video_path,
                "duration": duration,
                "start_direction": start_direction,
            }
        )

    return results


def write_concat_list(video_items: list[dict[str, Any]], concat_list_path: Path) -> Path:
    """Write an FFmpeg concat demuxer manifest for ordered segment MP4 files."""
    concat_list_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for item in video_items:
        seg_path = Path(item["video_path"]).resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{seg_path}'")
    concat_list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return concat_list_path


def get_final_video_fingerprint(
    safe_title: str,
    video_items: list[dict[str, Any]],
    narration_path: Path,
    srt_path: Path,
    sub_cfg: dict[str, Any],
    play_res_x: int,
    play_res_y: int,
) -> str:
    """Compute fingerprint for final assembled video output."""
    nar_stat = narration_path.stat()
    burn = bool(sub_cfg.get("burn_subtitles", False))
    srt_stat = srt_path.stat() if (burn and srt_path.exists()) else None

    return compute_fingerprint(
        {
            "stage": "final_video_assembly_ass_v1",
            "safe_title": safe_title,
            "play_res_x": play_res_x,
            "play_res_y": play_res_y,
            "narration_size": nar_stat.st_size,
            "narration_mtime_ns": nar_stat.st_mtime_ns,
            "segments": [
                {
                    "id": item["id"],
                    "path": Path(item["video_path"]).resolve().as_posix(),
                    "size": Path(item["video_path"]).stat().st_size,
                    "mtime_ns": Path(item["video_path"]).stat().st_mtime_ns,
                    "duration": round(float(item["duration"]), 6),
                }
                for item in video_items
            ],
            "subtitles": {
                "burn_subtitles": burn,
                "srt_size": srt_stat.st_size if srt_stat else None,
                "srt_mtime_ns": srt_stat.st_mtime_ns if srt_stat else None,
                "subtitle_font": sub_cfg.get("subtitle_font"),
                "subtitle_font_size": sub_cfg.get("subtitle_font_size"),
                "subtitle_primary_color": sub_cfg.get("subtitle_primary_color"),
                "subtitle_outline_color": sub_cfg.get("subtitle_outline_color"),
                "subtitle_back_color": sub_cfg.get("subtitle_back_color"),
                "subtitle_outline_width": sub_cfg.get("subtitle_outline_width"),
                "subtitle_shadow_depth": sub_cfg.get("subtitle_shadow_depth"),
                "subtitle_margin_v": sub_cfg.get("subtitle_margin_v"),
                "subtitle_margin_h": sub_cfg.get("subtitle_margin_h"),
                "horizontal_position": sub_cfg.get("horizontal_position"),
                "vertical_position": sub_cfg.get("vertical_position"),
            },
        }
    )


def assemble_final_video(
    ffmpeg_exe: str,
    safe_title: str,
    video_items: list[dict[str, Any]],
    narration_path: Path,
    srt_path: Path,
    cues: list[dict[str, Any]],
    sub_cfg: dict[str, Any],
    play_res_x: int,
    play_res_y: int,
    output_dir: Path,
    meta_path: Path,
) -> tuple[Path, bool]:
    """Concatenate segment videos, mux narration audio, and optionally burn ASS subtitles."""
    if not video_items:
        raise ValueError("No video segments available for final assembly.")
    if not narration_path.exists() or narration_path.stat().st_size == 0:
        raise FileNotFoundError(f"Assembled narration file missing: {narration_path}")

    burn_subtitles = bool(sub_cfg.get("burn_subtitles", False))
    if burn_subtitles and not cues:
        raise ValueError("No subtitle cues available for burn-in.")

    resolved_ffmpeg = resolve_ffmpeg_executable(ffmpeg_exe)
    final_video_path = output_dir / f"{safe_title}.mp4"
    fingerprint = get_final_video_fingerprint(
        safe_title=safe_title,
        video_items=video_items,
        narration_path=narration_path,
        srt_path=srt_path,
        sub_cfg=sub_cfg,
        play_res_x=play_res_x,
        play_res_y=play_res_y,
    )

    cached_meta = read_json_safe(meta_path)
    if (
        final_video_path.exists()
        and final_video_path.is_file()
        and final_video_path.stat().st_size > 0
        and cached_meta
        and cached_meta.get("fingerprint") == fingerprint
    ):
        return final_video_path, True

    concat_list_path = output_dir / "videos" / "concat_list.txt"
    write_concat_list(video_items, concat_list_path)

    cmd = [
        resolved_ffmpeg,
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_list_path),
        "-i",
        str(narration_path),
    ]

    if burn_subtitles:
        ass_path = write_ass_file(
            cues=cues,
            output_ass_path=output_dir / "sub" / "subtitles.ass",
            sub_cfg=sub_cfg,
            play_res_x=play_res_x,
            play_res_y=play_res_y,
        )
        escaped_ass = _escape_ffmpeg_filter_path(ass_path)
        cmd.extend(
            [
                "-vf",
                f"ass='{escaped_ass}'",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
            ]
        )
    else:
        cmd.extend(["-c:v", "copy"])

    cmd.extend(
        [
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-shortest",
            str(final_video_path),
        ]
    )

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        tail = (result.stderr or "").strip()[-1500:]
        raise RuntimeError(f"Final video assembly failed: {tail}")

    write_json_atomic(
        meta_path,
        {
            "title": safe_title,
            "output_file": final_video_path.name,
            "burn_subtitles": burn_subtitles,
            "segment_count": len(video_items),
            "fingerprint": fingerprint,
        },
    )
    return final_video_path, False


def copy_final_video(final_video_path: Path, copy_dest: str, project_dir: Path) -> Path | None:
    """Copy final_video_path to configured destination (file or directory) if specified."""
    cleaned = copy_dest.strip()
    if not cleaned:
        return None

    raw_target = Path(cleaned)
    if not raw_target.is_absolute():
        raw_target = project_dir / raw_target

    if raw_target.exists() and raw_target.is_dir():
        dest_file = raw_target / final_video_path.name
    elif raw_target.suffix.lower() == ".mp4":
        dest_file = raw_target
    else:
        dest_file = raw_target / final_video_path.name

    dest_file.parent.mkdir(parents=True, exist_ok=True)
    if dest_file.resolve() == final_video_path.resolve():
        return dest_file

    shutil.copy2(final_video_path, dest_file)
    return dest_file


def send_windows_notification(title: str, message: str) -> None:
    """Show a Windows toast notification; never fail the pipeline if unavailable."""
    if os.name != "nt":
        return

    safe_title = title.replace("'", "''")
    safe_message = message.replace("'", "''")
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] > $null; "
        "$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$textNodes = $template.GetElementsByTagName('text'); "
        f"$textNodes.Item(0).AppendChild($template.CreateTextNode('{safe_title}')) > $null; "
        f"$textNodes.Item(1).AppendChild($template.CreateTextNode('{safe_message}')) > $null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($template); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('genvid').Show($toast)"
    )

    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:
        pass


def run_phase7_pipeline(project_dir: Path) -> None:
    """Run Phase 7 with per-step and per-segment timing in terminal and error-only log.txt."""
    pipeline_t0 = time.perf_counter()

    step1_t0 = time.perf_counter()
    config = load_config(project_dir / "config.json")
    dirs = ensure_output_directories(project_dir / config["output"]["directory"])
    log_path = dirs["root"] / "log.txt"
    log = setup_logger(log_path)

    log.info("[1/5] Loading config, secrets, and script...")
    secrets = load_secrets(project_dir / "secrets.json")
    parsed_script = parse_script_file(project_dir / "script.txt")
    validated_segments = validate_segments(parsed_script["segments"])
    resolved_ffmpeg = resolve_ffmpeg_executable(config["ffmpeg"]["executable"])
    log.info(
        f"      Title: {parsed_script['title']} ({len(validated_segments)} segments) "
        f"[step 1 took {format_elapsed(time.perf_counter() - step1_t0)}]"
    )

    step2_t0 = time.perf_counter()
    log.info("[2/5] Generating narration and subtitles...")
    tts_cfg = config["tts"]
    audio_items = generate_all_audio(
        segments=validated_segments,
        audio_dir=dirs["audio"],
        voice=tts_cfg["voice"],
        speed=tts_cfg["speed"],
        sample_rate=tts_cfg["sample_rate"],
        lang_code=tts_cfg["lang_code"],
        repo_id=tts_cfg["repo_id"],
    )

    nar_t0 = time.perf_counter()
    narration_path = dirs["root"] / "narration.wav"
    narration_meta_path = dirs["audio"] / "narration_meta.json"
    total_duration, timeline, narration_cached = assemble_narration(
        audio_items=audio_items,
        sample_rate=tts_cfg["sample_rate"],
        output_narration_path=narration_path,
        meta_path=narration_meta_path,
    )
    nar_status = "cached" if narration_cached else "assembled"
    log.info(
        f"      Narration {nar_status}: {narration_path} ({total_duration:.2f}s audio) "
        f"[{format_elapsed(time.perf_counter() - nar_t0)}]"
    )

    sub_t0 = time.perf_counter()
    sub_cfg = config["subtitles"]
    srt_path = dirs["sub"] / "subtitles.srt"
    srt_meta_path = dirs["sub"] / "subtitles_meta.json"
    cues, srt_cached = generate_srt(
        segments=validated_segments,
        timeline=timeline,
        output_srt_path=srt_path,
        meta_path=srt_meta_path,
        max_lines=sub_cfg["subtitle_max_lines"],
        max_chars_per_line=sub_cfg["subtitle_max_chars_per_line"],
    )
    srt_status = "cached" if srt_cached else "generated"
    log.info(
        f"      Subtitles {srt_status}: {srt_path} ({len(cues)} cues) "
        f"[{format_elapsed(time.perf_counter() - sub_t0)}]"
    )
    log.info(f"      [step 2 took {format_elapsed(time.perf_counter() - step2_t0)}]")

    step3_t0 = time.perf_counter()
    log.info("[3/5] Generating images...")
    image_items = generate_all_images(
        segments=validated_segments,
        images_dir=dirs["images"],
        account_id=secrets["cloudflare_account_id"],
        api_token=secrets["cloudflare_api_token"],
    )
    log.info(
        f"      Images ready: {len(image_items)} files in {dirs['images']} "
        f"[step 3 took {format_elapsed(time.perf_counter() - step3_t0)}]"
    )

    step4_t0 = time.perf_counter()
    log.info("[4/5] Animating video segments...")
    vid_cfg = config["video"]
    anim_cfg = config["animation"]
    video_items = generate_all_videos(
        segments=validated_segments,
        timeline=timeline,
        images_dir=dirs["images"],
        videos_dir=dirs["videos"],
        ffmpeg_exe=resolved_ffmpeg,
        width=vid_cfg["width"],
        height=vid_cfg["height"],
        fps=vid_cfg["fps"],
        anim_duration=anim_cfg["anim_duration"],
        curve=anim_cfg["curve"],
    )
    log.info(
        f"      Video segments ready: {len(video_items)} files in {dirs['videos']} "
        f"[step 4 took {format_elapsed(time.perf_counter() - step4_t0)}]"
    )

    step5_t0 = time.perf_counter()
    log.info("[5/5] Assembling final video...")
    final_meta_path = dirs["root"] / "final_video_meta.json"
    final_video_path, final_cached = assemble_final_video(
        ffmpeg_exe=resolved_ffmpeg,
        safe_title=parsed_script["safe_title"],
        video_items=video_items,
        narration_path=narration_path,
        srt_path=srt_path,
        cues=cues,
        sub_cfg=sub_cfg,
        play_res_x=vid_cfg["width"],
        play_res_y=vid_cfg["height"],
        output_dir=dirs["root"],
        meta_path=final_meta_path,
    )
    final_status = "cached" if final_cached else "assembled"
    log.info(
        f"      Final video {final_status}: {final_video_path} "
        f"[step 5 took {format_elapsed(time.perf_counter() - step5_t0)}]"
    )

    copy_t0 = time.perf_counter()
    copied_path = copy_final_video(
        final_video_path=final_video_path,
        copy_dest=config["final_video_copy"],
        project_dir=project_dir,
    )
    if copied_path is not None:
        log.info(
            f"      Final video copied to: {copied_path} "
            f"[{format_elapsed(time.perf_counter() - copy_t0)}]"
        )

    total_elapsed = format_elapsed(time.perf_counter() - pipeline_t0)
    log.info(f"Done in {total_elapsed}")

    notify_body = f"Saved to {final_video_path.name} ({total_elapsed})"
    if copied_path is not None:
        notify_body += f" and copied to {copied_path}"
    send_windows_notification(title="Video Ready", message=notify_body)


def clean_output_directory(base_output_dir: Path) -> None:
    """Remove all contents of the output directory and recreate clean subfolders."""
    if base_output_dir.exists():
        if not base_output_dir.is_dir():
            raise NotADirectoryError(f"Output path is not a directory: {base_output_dir}")
        for child in base_output_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    ensure_output_directories(base_output_dir)


def clean_output() -> int:
    """CLI entry point for 'uv run clean' to reset the output directory."""
    try:
        config = load_config(Path.cwd() / "config.json")
        output_dir = Path.cwd() / config["output"]["directory"]
        clean_output_directory(output_dir)
        print(f"Cleaned output directory: {output_dir}")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    """CLI entry point."""
    try:
        run_phase7_pipeline(Path.cwd())
        return 0
    except Exception as exc:
        log = get_logger()
        log.error("Pipeline failed: %s", exc, exc_info=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())