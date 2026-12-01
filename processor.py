from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import re
import shutil
import struct
import subprocess
import time
import unicodedata
import wave
from pathlib import Path
from typing import Callable, Optional

import imageio_ffmpeg
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel
import yt_dlp


class _HighlightItem(BaseModel):
    start: float
    end: float
    text: str


class _VideoAIOutput(BaseModel):
    highlights: list[_HighlightItem]
    post_caption: str
    ad_post_lines: list[str]


class _DualVideoAIOutput(BaseModel):
    highlights_1: list[_HighlightItem]
    post_caption_1: str
    ad_post_lines_1: list[str]
    highlights_2: list[_HighlightItem]
    post_caption_2: str
    ad_post_lines_2: list[str]


LAO_FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Lao Sangam MN.ttf",
    "/System/Library/Fonts/Supplemental/Lao MN.ttc",
    "/Library/Fonts/NotoSansLao-Bold.ttf",
    "/Library/Fonts/NotoSansLao-Regular.ttf",
]


def get_ffmpeg_exe() -> str:
    return imageio_ffmpeg.get_ffmpeg_exe()


def find_lao_font() -> str:
    for path in LAO_FONT_CANDIDATES:
        if os.path.exists(path):
            return path
    raise FileNotFoundError(
        "Không tìm thấy font tiếng Lào trên máy (Lao Sangam MN.ttf)."
    )


def get_video_info(video_path: str) -> dict:
    """Probe video width, height, duration, and audio presence via ffmpeg."""
    ffmpeg = get_ffmpeg_exe()
    cmd = [ffmpeg, "-i", video_path]
    proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace")
    stderr = proc.stderr

    width, height = 1080, 1920
    m_res = re.search(r"Stream #.*Video:.*?\b(\d{2,5})x(\d{2,5})\b", stderr)
    if m_res:
        width, height = int(m_res.group(1)), int(m_res.group(2))

    duration = 0.0
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if m_dur:
        h, m, s = int(m_dur.group(1)), int(m_dur.group(2)), float(m_dur.group(3))
        duration = h * 3600 + m * 60 + s

    has_audio = bool(re.search(r"Stream #.*Audio:", stderr))
    return {
        "width": width,
        "height": height,
        "duration": duration,
        "has_audio": has_audio,
    }


def download_tiktok(url: str, dest_dir: str, progress_cb: Callable[[str], None]) -> tuple[str, str]:
    """Download TikTok video using yt-dlp. Returns (video_path, title)."""
    progress_cb("Đang tải video từ link TikTok...")
    os.makedirs(dest_dir, exist_ok=True)
    out_template = os.path.join(dest_dir, "original.%(ext)s")

    ydl_opts = {
        "outtmpl": out_template,
        "format": "mp4/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or info.get("id") or "tiktok_video"

    # Find downloaded file
    for fname in os.listdir(dest_dir):
        if fname.startswith("original.") and fname.endswith((".mp4", ".mov", ".mkv", ".webm")):
            return os.path.join(dest_dir, fname), title

    raise RuntimeError("Tải video TikTok thất bại. Vui lòng kiểm tra lại link.")


def extract_audio(video_path: str, audio_path: str) -> bool:
    """Extract lightweight MP3 audio for fast Gemini upload."""
    ffmpeg = get_ffmpeg_exe()
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        video_path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "48k",
        audio_path,
    ]
    res = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace")
    return res.returncode == 0 and os.path.exists(audio_path) and os.path.getsize(audio_path) > 0


def _clean_highlights(items: list, duration: float) -> list[dict]:
    cleaned = []
    for item in items:
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        start = max(0.0, float(item.get("start", 0.0)))
        end = min(duration, float(item.get("end", start + 2.5)))
        if end <= start:
            end = min(duration, start + 2.0)
        cleaned.append({"start": start, "end": end, "text": text})
    return cleaned


def _format_ad_post(parsed_lines, fallback_str: str = "") -> str:
    if isinstance(parsed_lines, list) and parsed_lines:
        return "\n".join(str(x).strip() for x in parsed_lines if str(x).strip())
    return str(fallback_str or "").strip()


def _call_gemini_structured(api_key: str, audio_path: str, prompt: str, schema_cls, progress_cb: Callable[[str], None]) -> dict:
    client = genai.Client(
        api_key=api_key.strip(),
        http_options=types.HttpOptions(
            timeout=22000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    audio_bytes = Path(audio_path).read_bytes()
    audio_part = types.Part.from_bytes(data=audio_bytes, mime_type="audio/mp3")

    candidate_models = [
        ("gemini-3.5-flash-lite", "MINIMAL"),
        ("gemini-3.1-flash-lite", "MINIMAL"),
        ("gemini-3.7-flash", "LOW"),
        ("gemini-3.8-flash", "LOW"),
        ("gemini-2.5-flash-lite", None),
    ]
    response = None
    last_err = None
    for model_name, think_level in candidate_models:
        try:
            progress_cb(f"Đang tạo chữ Lào, content nhiều icon & bài QC bằng {model_name}...")
            cfg_kwargs = {
                "response_mime_type": "application/json",
                "response_schema": schema_cls,
                "temperature": 0.4,
            }
            if think_level:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(
                    thinking_level=think_level
                )
            response = client.models.generate_content(
                model=model_name,
                contents=[audio_part, prompt],
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            if response and (response.text or "").strip():
                break
        except Exception as e:
            last_err = e
            continue

    if response is None or not (response.text or "").strip():
        raise RuntimeError(
            f"Gemini AI không phản hồi kịp hoặc đang quá tải, vui lòng thử lại. ({last_err})"
        )
    raw_text = (response.text or "").strip()
    raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
    raw_text = re.sub(r"\s*```$", "", raw_text)
    return json.loads(raw_text)


def generate_lao_subtitles(
    api_key: str,
    audio_path: str,
    duration: float,
    progress_cb: Callable[[str], None],
    caption_lang: str = "lao",
) -> tuple[list[dict], str, str]:
    """Use Gemini API to pick 3-5 Lao highlight callouts, a rich-icon short TikTok caption,
    AND a structured 5-bullet Ad Post with icons."""
    progress_cb("Đang gửi âm thanh lên Gemini AI tạo chữ Lào, content nhiều icon & bài quảng cáo...")

    if caption_lang == "vi":
        caption_lang_rule = "Write both post_caption and ad_post_lines in natural, persuasive Vietnamese (Tiếng Việt)."
    elif caption_lang == "both":
        caption_lang_rule = (
            "Write post_caption and ad_post_lines in 100% pure Lao first, followed by a concise Vietnamese version."
        )
    else:
        caption_lang_rule = (
            "Write both post_caption and ad_post_lines in 100% pure Lao script (ພາສາລາວ) ONLY — "
            "NEVER mix any Thai characters."
        )

    prompt = (
        f"Listen carefully to this TikTok video audio (total duration: {duration:.2f} seconds).\n"
        "Return a structured JSON object with keys: highlights, post_caption, ad_post_lines.\n\n"
        "1. highlights: DO NOT create full subtitles for every sentence!\n"
        "Pick ONLY the 3 to 5 MOST IMPACTFUL / CATCHY / IMPORTANT highlight moments "
        "(opening hook, key price/offer, standout benefit, memorable line, or call-to-action).\n"
        "For each highlight moment, write a SHORT, PUNCHY Lao callout text (ພາສາລາວ):\n"
        "- Very short (3 to 7 words max, 1 short line), standard pure Lao script WITHOUT extra spaces between syllables.\n"
        "- Accurate start/end timestamps when spoken (2.2 to 3.5 seconds each, with clean gaps).\n"
        "- If music only (no speech), return 2-3 catchy Lao highlight captions.\n\n"
        "2. post_caption: A SHORT, super eye-catching TikTok caption (2 to 3 short punchy sentences):\n"
        f"- {caption_lang_rule}\n"
        "- MUST include 5 to 7 lively, relevant emojis/icons throughout the sentences (e.g. 🔥✨💥😍🎁🚚👇🛒) "
        "— put icons at the start of every sentence and around key offers/CTA so it looks lively on TikTok!\n"
        "- End with 3 to 5 relevant hashtags.\n\n"
        "3. ad_post_lines: A list of 6 short lines for a high-converting Facebook/TikTok AD POST based on the product in the audio:\n"
        "- Line 1 (Title): starts with ✨ and ends with 🌟 (e.g. ✨ ເກີບແຕະຊາຍດີໄຊທຣາມ 🌟)\n"
        "- Lines 2 to 5 (4-5 bullet highlights): each starts with ONE relevant emoji/icon (💥, 🖤, 👌, 📏, 🚚, 🛡️) followed by a short clear product highlight.\n"
        "- Last line (CTA): starts with 👉 (e.g. 👉 ສົນໃຈທັກແຊັດຫາທາງຮ້ານໄດ້ເລີຍ!)\n"
        f"- {caption_lang_rule}\n"
        "- Plain text with emojis only, NO markdown asterisks."
    )

    parsed = _call_gemini_structured(api_key, audio_path, prompt, _VideoAIOutput, progress_cb)
    items = parsed.get("highlights") or []
    post_caption = str(parsed.get("post_caption") or "").strip()
    ad_post = _format_ad_post(parsed.get("ad_post_lines"), parsed.get("ad_post", ""))
    return _clean_highlights(items, duration), post_caption, ad_post


def generate_dual_lao_content(
    api_key: str,
    audio_path: str,
    duration: float,
    progress_cb: Callable[[str], None],
    caption_lang: str = "lao",
) -> tuple[dict, dict]:
    """Generate TWO distinct, non-duplicate variants (for 2 TikTok channels) in ONE fast Gemini call."""
    progress_cb("Đang tạo 2 bộ chữ Lào + 2 bộ content nhiều icon KHÁC NHAU cho 2 kênh TikTok...")

    if caption_lang == "vi":
        caption_lang_rule = "Write captions and ad_post_lines in natural, persuasive Vietnamese (Tiếng Việt)."
    elif caption_lang == "both":
        caption_lang_rule = "Write captions and ad_post_lines in 100% pure Lao first, then a short Vietnamese version."
    else:
        caption_lang_rule = (
            "Write captions and ad_post_lines in 100% pure Lao script (ພາສາລາວ) ONLY — "
            "NEVER mix any Thai characters."
        )

    prompt = (
        f"Listen carefully to this TikTok video audio (total duration: {duration:.2f} seconds).\n"
        "You are creating TWO COMPLETELY DIFFERENT content versions for 2 separate TikTok channels "
        "selling the same product so they do NOT duplicate each other.\n"
        "Return a structured JSON object with keys: "
        "highlights_1, post_caption_1, ad_post_lines_1, highlights_2, post_caption_2, ad_post_lines_2.\n\n"
        "Rules for BOTH Version 1 (focus on deal/price/urgency) and Version 2 (focus on quality/benefits/experience):\n"
        "- highlights_1 & highlights_2: Each has 3 to 5 SHORT, PUNCHY Lao callouts (3-7 words max, pure Lao script, "
        "accurate start/end timestamps 2.2-3.5s each). Version 2 MUST use noticeably different wording & angle from Version 1!\n"
        "- post_caption_1 & post_caption_2: Each is a SHORT TikTok caption (2-3 punchy sentences) with DIFFERENT hooks/wording/hashtags, "
        "and MUST contain 5 to 7 lively, relevant emojis/icons (🔥✨💥😍🎁🚚👇🛒) across the sentences!\n"
        f"  {caption_lang_rule}\n"
        "- ad_post_lines_1 & ad_post_lines_2: Each is a list of 6 lines (Title ✨...🌟 + 4 icon bullets + 👉 CTA) with DIFFERENT wording & icons.\n"
        f"  {caption_lang_rule}\n"
        "- Plain text with emojis only, NO markdown asterisks."
    )

    parsed = _call_gemini_structured(api_key, audio_path, prompt, _DualVideoAIOutput, progress_cb)
    v1 = {
        "subtitles": _clean_highlights(parsed.get("highlights_1") or [], duration),
        "post_caption": str(parsed.get("post_caption_1") or "").strip(),
        "ad_post": _format_ad_post(parsed.get("ad_post_lines_1")),
    }
    v2 = {
        "subtitles": _clean_highlights(parsed.get("highlights_2") or [], duration),
        "post_caption": str(parsed.get("post_caption_2") or "").strip(),
        "ad_post": _format_ad_post(parsed.get("ad_post_lines_2")),
    }
    return v1, v2


def _lao_clusters(text: str) -> list[str]:
    """Group Lao base characters with their combining vowel/tone marks."""
    clusters: list[str] = []
    for ch in text:
        if clusters and unicodedata.category(ch) in ("Mn", "Mc"):
            clusters[-1] += ch
        else:
            clusters.append(ch)
    return clusters


def wrap_lao_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    """Wrap Lao text cleanly (grapheme-safe) so it never overflows max_width."""
    lines = []
    for paragraph in text.splitlines():
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        bbox = draw.textbbox((0, 0), paragraph, font=font, stroke_width=2)
        if bbox[2] - bbox[0] <= max_width:
            lines.append(paragraph)
            continue

        # Split by spaces first; if any chunk is still wider than max_width, wrap by Lao grapheme cluster
        words = paragraph.split(" ")
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip() if current else word
            c_bbox = draw.textbbox((0, 0), candidate, font=font, stroke_width=2)
            if c_bbox[2] - c_bbox[0] <= max_width:
                current = candidate
                continue

            if current:
                lines.append(current)
                current = ""

            # Check if single word fits on its own line
            w_bbox = draw.textbbox((0, 0), word, font=font, stroke_width=2)
            if w_bbox[2] - w_bbox[0] <= max_width:
                current = word
            else:
                for cluster in _lao_clusters(word):
                    cand = current + cluster
                    if draw.textbbox((0, 0), cand, font=font, stroke_width=2)[2] <= max_width:
                        current = cand
                    else:
                        if current:
                            lines.append(current)
                        current = cluster
        if current:
            lines.append(current)
    return lines or [text]


def render_subtitle_png(
    text: str,
    video_width: int,
    video_height: int,
    font_path: str,
    out_path: str,
    position: str = "bottom",
) -> str:
    """Render Lao text onto a transparent PNG sized to the video frame."""
    img = Image.new("RGBA", (video_width, video_height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    font_size = max(28, int(video_width * 0.052))
    font = ImageFont.truetype(font_path, font_size)

    max_text_w = int(video_width * 0.84)
    lines = wrap_lao_text(draw, text, font, max_text_w)

    line_heights = []
    line_widths = []
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font, stroke_width=2)
        line_widths.append(bbox[2] - bbox[0])
        line_heights.append(bbox[3] - bbox[1])

    line_gap = int(font_size * 0.35)
    total_h = sum(line_heights) + line_gap * max(0, len(lines) - 1)
    max_w = max(line_widths) if line_widths else 100

    pad_x = int(font_size * 0.65)
    pad_y = int(font_size * 0.45)
    box_w = max_w + pad_x * 2
    box_h = total_h + pad_y * 2

    box_x = (video_width - box_w) // 2
    if position == "top":
        box_y = int(video_height * 0.12)
    elif position == "center":
        box_y = (video_height - box_h) // 2
    else:
        box_y = int(video_height * 0.76) - box_h // 2

    # Rounded dark semi-transparent pill background
    radius = min(24, box_h // 3)
    draw.rounded_rectangle(
        [box_x, box_y, box_x + box_w, box_y + box_h],
        radius=radius,
        fill=(0, 0, 0, 175),
    )

    # Draw each line centered with subtle dark stroke for readability
    cur_y = box_y + pad_y
    for i, line in enumerate(lines):
        lw = line_widths[i]
        lh = line_heights[i]
        tx = (video_width - lw) // 2
        draw.text(
            (tx, cur_y),
            line,
            font=font,
            fill=(255, 255, 255, 255),
            stroke_width=2,
            stroke_fill=(0, 0, 0, 230),
        )
        cur_y += lh + line_gap

    img.save(out_path, "PNG")
    return out_path


def _format_ass_time(seconds: float) -> str:
    """Format float seconds into ASS timestamp H:MM:SS.cc"""
    seconds = max(0.0, seconds)
    cs = int(round(seconds * 100))
    h = cs // 360000
    cs %= 360000
    m = cs // 6000
    cs %= 6000
    s = cs // 100
    cs %= 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    text = text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
    text = text.replace("\r\n", "\\N").replace("\n", "\\N")
    return text


FONTS_DIR = str(Path(__file__).resolve().parent / "fonts")

# TikTok safe-zone fractions from ffmpeg-skill (_platforms.py)
TIKTOK_SAFE = {"top": 0.125, "bottom": 0.22, "left": 0.06, "right": 0.17}

# Voice enhancement chain from ffmpeg-skill (audio.py VOICE_LEVELS["light"]) + TikTok -14 LUFS (loudness.py)
FFMPEG_SKILL_VOICE_LIGHT = "highpass=f=80,acompressor=threshold=-18dB:ratio=2:attack=5:release=80:makeup=1"
FFMPEG_SKILL_LOUDNORM_TIKTOK = "loudnorm=I=-14:TP=-1.0:LRA=11"

# CapCut Pro viral 2-layer glowing + kinetic karaoke styles using ultra-bold Noto Sans Lao Black (900)
# ASS colors are &HAABBGGRR
TEXT_STYLES = {
    "gold": {
        "font": "Noto Sans Lao",
        "base": "&H00FFFFFF",        # Pure bold white
        "active": "&H0028E8FF",      # Vibrant CapCut gold-yellow (#FFE828)
        "outline": "&H000A0A0A",     # Thick charcoal outline
        "shadow": "&HB0000000",
        "glow": "&H0000B8FF",        # Warm golden glow halo
        "tilt": -2.0,
    },
    "neon": {
        "font": "Noto Sans Lao Looped",
        "base": "&H00FFFFFF",
        "active": "&H0055FF45",      # Electric neon lime-green (#45FF55)
        "outline": "&H000A0A0A",
        "shadow": "&HB0000000",
        "glow": "&H0035E820",        # Soft neon green halo
        "tilt": 1.8,
    },
    "hot_sale": {
        "font": "Noto Sans Lao",
        "base": "&H00FFFFFF",
        "active": "&H002BE8FF",      # Bright gold highlight over fiery red aura
        "outline": "&H00180055",     # Deep crimson outline
        "shadow": "&HBB000000",
        "glow": "&H003018FF",        # Fiery red-pink viral sales halo
        "tilt": -1.8,
    },
    # Keep backwards-compatible keys mapped cleanly
    "white_black": {
        "font": "Noto Sans Lao",
        "base": "&H00FFFFFF",
        "active": "&H00FFE838",      # Electric cyan-blue highlight
        "outline": "&H000A0A0A",
        "shadow": "&HB0000000",
        "glow": "&H00E8C820",
        "tilt": -1.5,
    },
    "white_red": {
        "font": "Noto Sans Lao",
        "base": "&H00FFFFFF",
        "active": "&H002BE8FF",
        "outline": "&H00180055",
        "shadow": "&HBB000000",
        "glow": "&H003018FF",
        "tilt": -1.8,
    },
}


def _generate_pop_sfx(out_wav: str) -> str:
    """Synthesize a crisp, pleasant CapCut-style bubble 'pop' SFX WAV (0.095s, 48kHz mono)."""
    sr = 48000
    dur = 0.095
    n_samples = int(sr * dur)
    samples = []
    phase = 0.0
    for i in range(n_samples):
        t = i / sr
        p = t / dur
        # Smooth upward pitch chirp 360Hz -> 940Hz with quick exponential decay
        freq = 360.0 + 580.0 * (p ** 0.65)
        phase += 2.0 * math.pi * freq / sr
        env = math.sin(math.pi * min(1.0, p * 4.0)) if p < 0.125 else math.exp(-5.8 * (p - 0.125))
        # Subtle warm second harmonic for glossy CapCut pop feel
        val = (0.78 * math.sin(phase) + 0.22 * math.sin(2.0 * phase)) * env * 0.42
        samples.append(int(max(-32767, min(32767, val * 32767))))

    with wave.open(out_wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return out_wav


def _split_lao_chunks(text: str) -> list[str]:
    """Split a short Lao callout into 2-4 balanced visual chunks for CapCut karaoke word-pop."""
    text = text.strip()
    if not text:
        return []
    parts = [p for p in text.split(" ") if p]
    if len(parts) >= 2:
        # Merge very short 1-2 char fragments so each chunk has visual weight
        merged: list[str] = []
        for p in parts:
            if merged and len(p) <= 2:
                merged[-1] = merged[-1] + " " + p
            else:
                merged.append(p)
        # Keep at most 4 punchy steps so each pop is readable and snappy
        while len(merged) > 4:
            # Merge the two shortest adjacent items
            best_i = min(range(len(merged) - 1), key=lambda k: len(merged[k]) + len(merged[k + 1]))
            merged[best_i] = merged[best_i] + " " + merged[best_i + 1]
            merged.pop(best_i + 1)
        return merged

    # Single unspaced Lao phrase: split cleanly at grapheme cluster midpoint into 2 halves
    clusters = _lao_clusters(text)
    if len(clusters) >= 8:
        mid = len(clusters) // 2
        return ["".join(clusters[:mid]), "".join(clusters[mid:])]
    return [text]


def _kinetic_entrance_tag(anim: str, tilt: float, video_width: int, video_height: int, position: str) -> str:
    """Juicy, unmistakable CapCut-style kinetic entrance tag."""
    t_start = tilt - 4.5 if tilt <= 0 else tilt + 4.5
    t_over = tilt + 2.0 if tilt <= 0 else tilt - 2.0
    if anim == "slide":
        x = int(video_width * (0.5 - (TIKTOK_SAFE["right"] - TIKTOK_SAFE["left"]) * 0.16))
        if position == "top":
            y = int(video_height * 0.105)
        elif position == "center":
            y = int(video_height * 0.50)
        elif position == "bottom_low":
            y = int(video_height * 0.855)
        else:
            y = int(video_height * (1.0 - TIKTOK_SAFE["bottom"] - 0.02))
        rise = max(50, int(video_height * 0.048))
        return (
            f"\\fad(120,0)\\move({x},{y + rise},{x},{y},0,260)"
            f"\\frz{t_start:.1f}\\t(0,220,\\frz{tilt:.1f})"
            f"\\fscx75\\fscy75\\t(0,220,\\fscx106\\fscy106)\\t(220,320,\\fscx100\\fscy100)"
        )
    if anim == "fade":
        return f"\\fad(220,0)\\frz{tilt:.1f}\\fscx92\\fscy92\\t(0,260,\\fscx100\\fscy100)"
    # Default "pop": unmistakable elastic CapCut bounce + playful tilt snap
    return (
        f"\\fad(90,0)\\frz{t_start:.1f}\\t(0,180,\\frz{t_over:.1f})\\t(180,300,\\frz{tilt:.1f})"
        f"\\fscx35\\fscy35\\t(0,170,\\fscx118\\fscy118)\\t(170,260,\\fscx95\\fscy95)\\t(260,340,\\fscx100\\fscy100)"
    )


def build_ass_file(
    subtitles: list[dict],
    speed: float,
    video_width: int,
    video_height: int,
    out_path: str,
    position: str = "bottom_low",
    text_style: str = "gold",
    text_anim: str = "pop",
) -> str:
    """Create a 2-layer glowing CapCut Viral Kinetic Karaoke ASS file with Noto Sans Lao Black."""
    st = TEXT_STYLES.get(text_style, TEXT_STYLES["gold"])
    use_noto = os.path.exists(os.path.join(FONTS_DIR, "NotoSansLao-Black.ttf"))
    font_name = st["font"] if use_noto else "Lao Sangam MN"
    bold_flag = 0 if use_noto else -1  # Black TTF is already 900 weight

    font_size = max(42, int(video_width * 0.074))

    # Enforce TikTok safe margins from ffmpeg-skill (_platforms.py)
    margin_l = max(32, int(video_width * TIKTOK_SAFE["left"]))
    margin_r = max(56, int(video_width * (TIKTOK_SAFE["right"] * 0.72)))

    # ASS Alignment: 2=bottom-center, 5=middle-center, 8=top-center
    if position == "top":
        alignment = 8
        margin_v = int(video_height * 0.085)
    elif position == "center":
        alignment = 5
        margin_v = 0
    elif position == "bottom_low":
        alignment = 2
        margin_v = int(video_height * 0.13)
    else:
        alignment = 2
        margin_v = int(video_height * (TIKTOK_SAFE["bottom"] + 0.015))

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {video_width}
PlayResY: {video_height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Glow,{font_name},{font_size},{st['glow']},{st['glow']},{st['glow']},&H00000000,{bold_flag},0,0,0,100,100,0,0,1,12,0,{alignment},{margin_l},{margin_r},{margin_v},1
Style: Main,{font_name},{font_size},{st['base']},{st['base']},{st['outline']},{st['shadow']},{bold_flag},0,0,0,100,100,0,0,1,5.5,4,{alignment},{margin_l},{margin_r},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    tilt = st["tilt"]
    active_color = st["active"]
    base_color = st["base"]

    for sub in subtitles:
        start_t = sub["start"] / speed
        end_t = sub["end"] / speed
        if end_t <= start_t:
            end_t = start_t + 2.5
        raw_txt = sub["text"].strip()
        if not raw_txt:
            continue

        chunks = _split_lao_chunks(raw_txt)
        n = len(chunks)
        total_dur = max(0.8, end_t - start_t)
        # Weight each chunk's active highlight duration by its character length
        weights = [max(2, len(c)) for c in chunks]
        total_w = sum(weights)

        cur = start_t
        for i, chunk in enumerate(chunks):
            seg_dur = total_dur * (weights[i] / total_w)
            seg_start = cur
            seg_end = end_t if i == n - 1 else cur + seg_dur
            cur = seg_end

            # Entrance animation on step 0, crisp pop-out on final step
            if i == 0:
                base_fx = _kinetic_entrance_tag(text_anim, tilt, video_width, video_height, position)
            else:
                base_fx = f"\\frz{tilt:.1f}"

            if i == n - 1:
                seg_ms = max(200, int(round((seg_end - seg_start) * 1000)))
                out_ms = min(200, seg_ms // 2)
                base_fx += f"\\fad(0,{out_ms})\\t({seg_ms - out_ms},{seg_ms},\\fscx84\\fscy84)"

            # Build synchronized Glow (Layer 0) and Main (Layer 1) strings with identical active-word scaling
            sep = " " if " " in raw_txt else ""
            glow_parts = []
            main_parts = []
            for j, ch in enumerate(chunks):
                esc = _escape_ass_text(ch)
                if j == i:
                    # Active word pops up 115% and glows bright gold/neon!
                    glow_parts.append(f"{{\\fscx115\\fscy115}}{esc}{{\\fscx100\\fscy100}}")
                    main_parts.append(f"{{\\c{active_color}&\\fscx115\\fscy115}}{esc}{{\\c{base_color}&\\fscx100\\fscy100}}")
                else:
                    glow_parts.append(esc)
                    main_parts.append(esc)

            glow_line = f"{{\\blur14\\alpha&H72&{base_fx}}}{sep.join(glow_parts)}"
            main_line = f"{{{base_fx}}}{sep.join(main_parts)}"

            st_str = _format_ass_time(seg_start)
            en_str = _format_ass_time(seg_end)
            lines.append(f"Dialogue: 0,{st_str},{en_str},Glow,,0,0,0,,{glow_line}\n")
            lines.append(f"Dialogue: 1,{st_str},{en_str},Main,,0,0,0,,{main_line}\n")

    with open(out_path, "w", encoding="utf-8") as f:
        f.writelines(lines)
    return out_path


def edit_video(
    input_video: str,
    output_video: str,
    subtitles: list[dict],
    speed: float = 1.06,
    brightness: float = 0.05,
    contrast: float = 1.06,
    saturation: float = 1.10,
    warmth: float = 0.0,
    base_zoom: float = 1.0,
    trim_start: float = 0.0,
    add_transitions: bool = True,
    add_punch_zoom: bool = True,
    enhance_audio: bool = True,
    add_sfx: bool = True,
    text_position: str = "bottom_low",
    text_style: str = "gold",
    text_anim: str = "pop",
    work_dir: str = "",
    progress_cb: Optional[Callable[[str], None]] = None,
) -> str:
    """CapCut-style viral TikTok pipeline: bright frame-0 thumbnail (NO black start fade!),
    smooth keyframe zoom, 2-layer glowing kinetic Lao callouts, pop SFX, voice & -14 LUFS."""
    if progress_cb:
        progress_cb("Đang render chữ động CapCut, bìa sáng nét, zoom mượt & chuẩn -14 LUFS...")

    info = get_video_info(input_video)
    width, height = info["width"], info["height"]
    even_w = width - (width % 2)
    even_h = height - (height % 2)
    orig_duration = max(1.0, (info["duration"] or 15.0) - trim_start)
    has_audio = info["has_audio"]
    new_duration = orig_duration / speed

    # Shift subtitle timestamps if trim_start > 0
    shifted_subs = []
    for s in subtitles:
        ns = max(0.0, s["start"] - trim_start)
        ne = max(ns + 1.2, s["end"] - trim_start)
        if ns < orig_duration - 0.3:
            shifted_subs.append({"start": ns, "end": min(orig_duration, ne), "text": s["text"]})

    ass_path = os.path.join(work_dir, "subs_lao.ass")
    build_ass_file(
        subtitles=shifted_subs,
        speed=speed,
        video_width=even_w,
        video_height=even_h,
        out_path=ass_path,
        position=text_position,
        text_style=text_style,
        text_anim=text_anim,
    )
    # Cross-platform ffmpeg filtergraph path escaping (Windows C:\... -> C\:/...)
    ass_escaped = ass_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    fonts_escaped = FONTS_DIR.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")

    ffmpeg = get_ffmpeg_exe()
    cmd_inputs = []
    if trim_start > 0.01:
        cmd_inputs.extend(["-ss", f"{trim_start:.2f}"])
    cmd_inputs.extend(["-i", input_video])
    filter_parts = []

    # Step 1: Speed + vibrant color polish + sharpen + optional subtle base framing zoom + 30fps
    color_part = f"eq=brightness={brightness:.3f}:contrast={contrast:.3f}:saturation={saturation:.3f}:gamma=1.03"
    if abs(warmth) > 0.001:
        color_part += f",colorbalance=rs={warmth:.3f}:bs={-warmth:.3f}"

    if base_zoom > 1.005:
        bw = int(round(even_w * base_zoom))
        bh = int(round(even_h * base_zoom))
        bw += bw % 2
        bh += bh % 2
        frame_part = f"scale={bw}:{bh}:flags=lanczos,crop={even_w}:{even_h}:(iw-{even_w})/2:(ih-{even_h})*0.40"
    else:
        frame_part = f"scale={even_w}:{even_h}"

    base_chain = (
        f"[0:v]setpts=PTS/{speed:.4f},"
        f"{color_part},"
        f"unsharp=3:3:0.35:3:3:0.0,"
        f"{frame_part},fps=30,format=yuv420p[vbase]"
    )
    filter_parts.append(base_chain)

    # Step 2: Smooth CapCut Keyframe Zoom-In/Out synced to Lao highlight moments
    cur_v = "vbase"
    if add_punch_zoom and shifted_subs and new_duration > 3.0:
        zoom_terms = []
        for sub in shifted_subs:
            zs = max(0.15, round(sub["start"] / speed, 2))
            ze = min(new_duration - 0.2, round(sub["end"] / speed, 2))
            if ze - zs >= 1.0:
                zoom_terms.append(
                    f"(between(t,{zs:.2f},{ze:.2f})*min(1,(t-{zs:.2f})/0.35)*min(1,({ze:.2f}-t)/0.40))"
                )
        if zoom_terms:
            z_expr = f"1+0.085*min(1,{'+'.join(zoom_terms)})"
            filter_parts.append(
                f"[{cur_v}]scale=w='trunc(iw*({z_expr})/2)*2':h='trunc(ih*({z_expr})/2)*2':eval=frame,"
                f"crop={even_w}:{even_h}:(iw-{even_w})/2:(ih-{even_h})*0.35[vzoomed]"
            )
            cur_v = "vzoomed"

    # IMPORTANT: NEVER use fade=t=in at st=0 (it makes Frame 0 pitch-black so TikTok cover is black!).
    # Only apply a gentle fade-out at the very end when add_transitions is enabled.
    if add_transitions and new_duration > 2.0:
        fade_out_start = max(1.0, new_duration - 0.35)
        filter_parts.append(
            f"[{cur_v}]fade=t=out:st={fade_out_start:.2f}:d=0.35[vfaded]"
        )
        cur_v = "vfaded"

    # Step 3: Burn 2-layer glowing kinetic Lao ASS callouts with Noto Sans Lao Black
    ass_filter = f"ass='{ass_escaped}'"
    if os.path.isdir(FONTS_DIR):
        ass_filter += f":fontsdir='{fonts_escaped}'"
    filter_parts.append(f"[{cur_v}]{ass_filter}[vout]")

    # Step 4: Audio speed + voice enhancement + subtle CapCut 'pop' SFX on each highlight + TikTok -14 LUFS
    map_args = ["-map", "[vout]"]
    if has_audio:
        a_filters = [f"atempo={speed:.4f}"]
        if enhance_audio:
            a_filters.append(FFMPEG_SKILL_VOICE_LIGHT)
        filter_parts.append(f"[0:a]{','.join(a_filters)}[avoice]")

        audio_src = "avoice"
        if add_sfx and shifted_subs:
            pop_wav = os.path.join(work_dir, "pop_sfx.wav")
            _generate_pop_sfx(pop_wav)
            cmd_inputs.extend(["-i", pop_wav])
            pop_times_ms = [max(0, int(round((sub["start"] / speed) * 1000))) for sub in shifted_subs[:6]]
            n_pops = len(pop_times_ms)
            if n_pops == 1:
                filter_parts.append(f"[1:a]adelay={pop_times_ms[0]}|{pop_times_ms[0]},volume=0.35[sfx0]")
                sfx_labels = "[sfx0]"
            else:
                split_out = "".join(f"[sp{i}]" for i in range(n_pops))
                filter_parts.append(f"[1:a]asplit={n_pops}{split_out}")
                sfx_labels = ""
                for i, ms in enumerate(pop_times_ms):
                    filter_parts.append(f"[sp{i}]adelay={ms}|{ms},volume=0.35[sfx{i}]")
                    sfx_labels += f"[sfx{i}]"
            filter_parts.append(
                f"[{audio_src}]{sfx_labels}amix=inputs={n_pops + 1}:duration=first:normalize=0[amixed]"
            )
            audio_src = "amixed"

        if enhance_audio:
            filter_parts.append(f"[{audio_src}]{FFMPEG_SKILL_LOUDNORM_TIKTOK}[aout]")
        else:
            filter_parts.append(f"[{audio_src}]anull[aout]")
        map_args.extend(["-map", "[aout]"])

    filter_complex = ";".join(filter_parts)

    cmd = [
        ffmpeg,
        "-y",
        *cmd_inputs,
        "-filter_complex",
        filter_complex,
        *map_args,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "19",
        "-pix_fmt",
        "yuv420p",
    ]
    if has_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "128k", "-ar", "48000"])
    cmd.extend(["-movflags", "+faststart", output_video])

    res = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError(f"Lỗi ffmpeg khi xuất video:\n{res.stderr[-800:]}")

    return output_video


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/*?:"<>|\n\r]+', "_", name).strip(" ._")
    return (name[:60] if name else "tiktok_lao")


def run_full_pipeline(
    tiktok_url: str,
    api_key: str,
    output_dir: str,
    temp_dir: str,
    speed: float = 1.06,
    brightness: float = 0.05,
    add_transitions: bool = True,
    add_punch_zoom: bool = True,
    enhance_audio: bool = True,
    add_sfx: bool = True,
    text_position: str = "bottom_low",
    text_style: str = "gold",
    text_anim: str = "pop",
    caption_lang: str = "lao",
    custom_lao_text: str = "",
    progress_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """End-to-end: Download TikTok -> Gemini Lao highlights & short caption -> Edit -> Save to disk."""
    def log(msg: str):
        if progress_cb:
            progress_cb(msg)

    job_id = f"job_{int(time.time())}"
    job_temp = os.path.join(temp_dir, job_id)
    os.makedirs(job_temp, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)

    try:
        video_path, title = download_tiktok(tiktok_url, job_temp, log)
        info = get_video_info(video_path)
        duration = info["duration"] or 15.0

        subtitles = []
        post_caption = ""
        ad_post = ""
        if custom_lao_text.strip():
            log("Sử dụng nội dung chữ tiếng Lào bạn đã nhập...")
            subtitles = [{"start": 0.0, "end": duration, "text": custom_lao_text.strip()}]
            if api_key.strip():
                audio_path = os.path.join(job_temp, "audio.mp3")
                if extract_audio(video_path, audio_path):
                    try:
                        _, post_caption, ad_post = generate_lao_subtitles(
                            api_key, audio_path, duration, log, caption_lang=caption_lang
                        )
                    except Exception:
                        post_caption = ""
                        ad_post = ""
        else:
            if not api_key.strip():
                raise ValueError("Vui lòng nhập Gemini API Key để tự động tạo chữ tiếng Lào & content.")
            audio_path = os.path.join(job_temp, "audio.mp3")
            has_extracted = extract_audio(video_path, audio_path)
            if has_extracted:
                subtitles, post_caption, ad_post = generate_lao_subtitles(
                    api_key, audio_path, duration, log, caption_lang=caption_lang
                )
            else:
                subtitles = [{"start": 0.0, "end": duration, "text": "ວິດີໂອມ່ວນໆ"}]
                post_caption = "🔥 ວິດີໂອດີໆຫ້າມພາດ! ✨ ກົດຕິດຕາມໄວ້ເລີຍ 👇 #tiktoklao"
                ad_post = (
                    "✨ ສິນຄ້າຄຸນນະພາບດີ ລາຄາສຸດຄຸ້ມ 🌟\n"
                    "🔥 ອອກແບບສວຍງາມ ທັນສະໄໝ\n"
                    "👌 ໃຊ້ງານງ່າຍ ທົນທານ ຄຸ້ມຄ່າ\n"
                    "🚚 ມີບໍລິການຈັດສົ່ງທົ່ວປະເທດ\n"
                    "👉 ສົນໃຈທັກແຊັດຫາທາງຮ້ານໄດ້ເລີຍ!"
                )

        safe_name = sanitize_filename(title)
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        output_filename = f"{safe_name}_LAO_{timestamp}.mp4"
        output_path = os.path.join(output_dir, output_filename)

        edit_video(
            input_video=video_path,
            output_video=output_path,
            subtitles=subtitles,
            speed=speed,
            brightness=brightness,
            add_transitions=add_transitions,
            add_punch_zoom=add_punch_zoom,
            enhance_audio=enhance_audio,
            add_sfx=add_sfx,
            text_position=text_position,
            text_style=text_style,
            text_anim=text_anim,
            work_dir=job_temp,
            progress_cb=log,
        )

        # Auto-save companion content & ad post .txt file next to the video
        caption_path = ""
        if post_caption or ad_post:
            caption_path = os.path.splitext(output_path)[0] + "_content.txt"
            sections = []
            if post_caption:
                sections.append("=== CONTENT NGẮN ===\n" + post_caption)
            if ad_post:
                sections.append("=== BÀI QUẢNG CÁO ===\n" + ad_post)
            Path(caption_path).write_text("\n\n".join(sections), encoding="utf-8")

        log("Hoàn tất! Video, content & bài quảng cáo đã được lưu tự động vào máy.")
        return {
            "output_path": output_path,
            "caption_path": caption_path,
            "filename": output_filename,
            "subtitles": subtitles,
            "post_caption": post_caption,
            "ad_post": ad_post,
            "duration": round(duration / speed, 2),
        }
    finally:
        shutil.rmtree(job_temp, ignore_errors=True)


def run_dual_pipeline(
    tiktok_url: str,
    api_key: str,
    output_dir: str,
    temp_dir: str,
    speed: float = 1.06,
    brightness: float = 0.05,
    add_transitions: bool = True,
    add_punch_zoom: bool = True,
    enhance_audio: bool = True,
    add_sfx: bool = True,
    text_position: str = "bottom_low",
    text_style: str = "gold",
    text_anim: str = "pop",
    caption_lang: str = "lao",
    custom_lao_text: str = "",
    progress_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Create 2 DISTINCT video edits + 2 DISTINCT rich-icon captions/ad posts from 1 TikTok link in parallel."""
    def log(msg: str):
        if progress_cb:
            progress_cb(msg)

    job_id = f"dual_{int(time.time())}"
    job_temp = os.path.join(temp_dir, job_id)
    work1 = os.path.join(job_temp, "v1")
    work2 = os.path.join(job_temp, "v2")
    os.makedirs(work1, exist_ok=True)
    os.makedirs(work2, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)

    try:
        video_path, title = download_tiktok(tiktok_url, job_temp, log)
        info = get_video_info(video_path)
        duration = info["duration"] or 15.0

        if not api_key.strip():
            raise ValueError("Vui lòng nhập Gemini API Key để tự động tạo 2 bản chữ tiếng Lào & 2 content khác nhau.")

        audio_path = os.path.join(job_temp, "audio.mp3")
        has_extracted = extract_audio(video_path, audio_path)
        if has_extracted:
            v1_ai, v2_ai = generate_dual_lao_content(
                api_key, audio_path, duration, log, caption_lang=caption_lang
            )
        else:
            v1_ai = {
                "subtitles": [{"start": 0.0, "end": duration, "text": "ສິນຄ້າດີລາຄາຖືກ!"}],
                "post_caption": "🔥 ສິນຄ້າຄຸນນະພາບດີ ລາຄາສຸດຄຸ້ມ! ✨😍 🛒 ທັກແຊັດເລີຍ 👇 #tiktoklao",
                "ad_post": "✨ ສິນຄ້າຄຸນນະພາບດີ 🌟\n🔥 ລາຄາຖືກຄຸ້ມຄ່າ\n👌 ໃຊ້ງານດີແທ້\n🚚 ມີເກັບປາຍທາງ\n👉 ສົນໃຈທັກແຊັດໄດ້ເລີຍ!",
            }
            v2_ai = {
                "subtitles": [{"start": 0.0, "end": duration, "text": "ຄຸ້ມຄ່າຕ້ອງມີໄວ້ໃຊ້!"}],
                "post_caption": "💥 ໃຜກຳລັງຊອກຫາຫ້າມພາດເດີ້! 🌟🎁 🚚 ຈັດສົ່ງໄວທົ່ວປະເທດ 👇 #lao #review",
                "ad_post": "✨ ຂອງດີບອກຕໍ່ 🌟\n💎 ວັດສະດຸແຂງແຮງທົນທານ\n⚡ ໃຊ້ງານສະດວກສະບາຍ\n🎁 ໂປຣໂມຊັນພິເສດ\n👉 ທັກຫາຮ້ານສັ່ງຊື້ໄດ້ເລີຍ!",
            }

        if custom_lao_text.strip():
            v1_ai["subtitles"] = [{"start": 0.0, "end": duration, "text": custom_lao_text.strip()}]
            v2_ai["subtitles"] = [{"start": 0.0, "end": duration, "text": custom_lao_text.strip()}]

        safe_name = sanitize_filename(title)
        ts = time.strftime("%Y%m%d_%H%M%S")
        out1 = os.path.join(output_dir, f"{safe_name}_KENH1_{ts}.mp4")
        out2 = os.path.join(output_dir, f"{safe_name}_KENH2_{ts}.mp4")

        # Distinct visual styling for Channel 2 so the two videos look genuinely different
        alt_style_map = {"gold": "hot_sale", "hot_sale": "neon", "neon": "gold"}
        style2 = alt_style_map.get(text_style, "hot_sale")
        anim2 = "slide" if text_anim == "pop" else "pop"
        speed2 = min(1.35, round(speed + 0.03, 2))
        bright2 = min(0.25, round(brightness + 0.02, 3))

        log("Đang render song song 2 video khác nhau (Kênh 1 & Kênh 2)...")
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                edit_video,
                input_video=video_path,
                output_video=out1,
                subtitles=v1_ai["subtitles"],
                speed=speed,
                brightness=brightness,
                contrast=1.06,
                saturation=1.10,
                warmth=0.0,
                base_zoom=1.0,
                trim_start=0.0,
                add_transitions=add_transitions,
                add_punch_zoom=add_punch_zoom,
                enhance_audio=enhance_audio,
                add_sfx=add_sfx,
                text_position=text_position,
                text_style=text_style,
                text_anim=text_anim,
                work_dir=work1,
                progress_cb=None,
            )
            f2 = pool.submit(
                edit_video,
                input_video=video_path,
                output_video=out2,
                subtitles=v2_ai["subtitles"],
                speed=speed2,
                brightness=bright2,
                contrast=1.09,
                saturation=1.14,
                warmth=0.025,
                base_zoom=1.04,
                trim_start=0.18 if duration > 4.0 else 0.0,
                add_transitions=add_transitions,
                add_punch_zoom=add_punch_zoom,
                enhance_audio=enhance_audio,
                add_sfx=add_sfx,
                text_position=text_position,
                text_style=style2,
                text_anim=anim2,
                work_dir=work2,
                progress_cb=None,
            )
            f1.result()
            f2.result()

        # Save companion .txt content files for both variants
        cap1_path = os.path.splitext(out1)[0] + "_content.txt"
        Path(cap1_path).write_text(
            f"=== CONTENT NGẮN (KÊNH 1) ===\n{v1_ai['post_caption']}\n\n=== BÀI QUẢNG CÁO (KÊNH 1) ===\n{v1_ai['ad_post']}",
            encoding="utf-8",
        )
        cap2_path = os.path.splitext(out2)[0] + "_content.txt"
        Path(cap2_path).write_text(
            f"=== CONTENT NGẮN (KÊNH 2) ===\n{v2_ai['post_caption']}\n\n=== BÀI QUẢNG CÁO (KÊNH 2) ===\n{v2_ai['ad_post']}",
            encoding="utf-8",
        )

        log("Hoàn tất! Đã tạo xong 2 video khác nhau & 2 bộ content cho Kênh 1 và Kênh 2.")
        return {
            "dual_mode": True,
            "output_path": out1,
            "caption_path": cap1_path,
            "filename": os.path.basename(out1),
            "subtitles": v1_ai["subtitles"],
            "post_caption": v1_ai["post_caption"],
            "ad_post": v1_ai["ad_post"],
            "duration": round(duration / speed, 2),
            "variant2": {
                "output_path": out2,
                "caption_path": cap2_path,
                "filename": os.path.basename(out2),
                "subtitles": v2_ai["subtitles"],
                "post_caption": v2_ai["post_caption"],
                "ad_post": v2_ai["ad_post"],
                "duration": round(max(1.0, duration - 0.18) / speed2, 2),
            },
        }
    finally:
        shutil.rmtree(job_temp, ignore_errors=True)
