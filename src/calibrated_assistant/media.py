"""Audio and video to text, with timestamps (toolkit batch 1; SRT is used by batch 4).

* `extract_audio`: any audio or video file -> mono 16 kHz Opus (ffmpeg, local, no network).
* `split_audio`: cut long audio into pieces of SEGMENT_SECONDS (Groq Whisper takes 25 MB per request).
* `transcribe_long`: transcribe every piece and shift its timestamps, so a one-hour meeting comes back as one
  transcript with segments. The Whisper call is passed in (`segment_fn`), so tests run with no network and the real
  call lives in `groq_segments`.
* `to_srt`: subtitles from the segments (cue length capped, lines wrapped).

Nothing here uploads anywhere except the Groq transcription request that the owner's own voice feature already makes.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

SEGMENT_SECONDS = 600
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".ogg", ".oga", ".opus", ".flac", ".aac", ".amr"}
MAX_SRT_CHARS = 84            # two lines of 42


class MediaError(RuntimeError):
    pass


@dataclass
class Segment:
    start: float
    end: float
    text: str


@dataclass
class Transcript:
    text: str
    segments: list[Segment] = field(default_factory=list)
    language: str = ""
    pieces: int = 1


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise MediaError("no_ffmpeg")
    return exe


def duration(path: Path) -> float | None:
    probe = shutil.which("ffprobe")
    if not probe:
        return None
    try:
        out = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of",
                              "default=nw=1:nk=1", str(path)], capture_output=True, text=True, timeout=30, check=False)
        return float(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def extract_audio(src: Path, dest_dir: Path) -> Path:
    src = Path(src)
    if src.suffix.lower() not in VIDEO_EXT | AUDIO_EXT:
        raise MediaError("unsupported_format")
    out = Path(dest_dir) / (src.stem[:40] + ".ogg")
    r = subprocess.run([_ffmpeg(), "-nostdin", "-y", "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "libopus", "-b:a", "24k", str(out)], capture_output=True, timeout=1800, check=False)
    if r.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        raise MediaError("no_audio_track" if b"does not contain any stream" in (r.stderr or b"") else "extract_failed")
    return out


def split_audio(path: Path, dest_dir: Path, seconds: int = SEGMENT_SECONDS) -> list[Path]:
    dur = duration(path)
    if dur is not None and dur <= seconds + 1:
        return [Path(path)]
    pattern = Path(dest_dir) / "piece_%03d.ogg"
    r = subprocess.run([_ffmpeg(), "-nostdin", "-y", "-v", "error", "-i", str(path), "-f", "segment", "-segment_time",
                        str(seconds), "-c", "copy", str(pattern)], capture_output=True, timeout=1800, check=False)
    pieces = sorted(Path(dest_dir).glob("piece_*.ogg"))
    if r.returncode != 0 or not pieces:
        raise MediaError("split_failed")
    return pieces


def transcribe_long(src: Path, segment_fn, *, seconds: int = SEGMENT_SECONDS) -> Transcript:
    """segment_fn(path) -> (text, [Segment], language). Timestamps are shifted by each piece's real start."""
    with tempfile.TemporaryDirectory(prefix="othman-media-") as tmp:
        audio = extract_audio(Path(src), Path(tmp))
        pieces = split_audio(audio, Path(tmp), seconds)
        texts, segs, lang, offset = [], [], "", 0.0
        for p in pieces:
            text, ps, lg = segment_fn(p)
            lang = lang or lg
            texts.append((text or "").strip())
            for s in ps or []:
                segs.append(Segment(round(s.start + offset, 2), round(s.end + offset, 2), s.text.strip()))
            offset += duration(p) or float(seconds)
    return Transcript("\n".join(t for t in texts if t), segs, lang, len(pieces))


def groq_segments(api_key: str, language: str | None = "ar"):
    """The real Whisper call (verbose_json with segments) as a segment_fn. httpx is imported here, not at the top."""
    import httpx
    from .voice import GROQ_AUDIO_URL, WHISPER_MODELS

    def fn(path: Path):
        if not api_key:
            raise MediaError("no_key")
        last = MediaError("transcribe_failed")
        for model in WHISPER_MODELS:
            with open(path, "rb") as f:
                data = {"model": model, "response_format": "verbose_json"}
                if language and language.lower() != "auto":
                    data["language"] = language
                try:
                    r = httpx.post(GROQ_AUDIO_URL, headers={"Authorization": f"Bearer {api_key}"}, data=data,
                                   files={"file": (path.name, f, "application/octet-stream")}, timeout=180)
                except httpx.HTTPError as e:
                    last = MediaError(f"network:{type(e).__name__}")
                    continue
            if r.status_code != 200:
                last = MediaError(f"http:{r.status_code}")
                continue
            d = r.json()
            segs = [Segment(float(s.get("start", 0)), float(s.get("end", 0)), str(s.get("text", "")))
                    for s in d.get("segments") or []]
            return (d.get("text") or "").strip(), segs, (d.get("language") or "")[:8]
        raise last
    return fn


def _ts(t: float) -> str:
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _wrap(text: str, width: int = 42) -> str:
    words, lines, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        lines.append(cur)
    return "\n".join(lines[:2]) if len(lines) <= 2 else "\n".join([lines[0], " ".join(lines[1:])])


def to_srt(segments: list[Segment], *, max_chars: int = MAX_SRT_CHARS) -> str:
    """SRT text. A long segment is split into cues of at most max_chars, time shared by length."""
    cues: list[tuple[float, float, str]] = []
    for s in segments:
        text = re.sub(r"\s+", " ", s.text).strip()
        if not text or s.end <= s.start:
            continue
        parts, cur = [], ""
        for w in text.split():
            if cur and len(cur) + 1 + len(w) > max_chars:
                parts.append(cur)
                cur = w
            else:
                cur = (cur + " " + w).strip()
        parts.append(cur)
        total = sum(len(p) for p in parts) or 1
        t = s.start
        for p in parts:
            d = (s.end - s.start) * len(p) / total
            cues.append((t, t + d, p))
            t += d
    return "\n".join(f"{i}\n{_ts(a)} --> {_ts(b)}\n{_wrap(txt)}\n" for i, (a, b, txt) in enumerate(cues, 1))


def parse_srt(text: str) -> list[Segment]:
    out = []
    for block in re.split(r"\n\s*\n", (text or "").strip()):
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)\s*\n(.+)", block, re.S)
        if not m:
            continue
        g = [int(x) for x in m.groups()[:8]]
        a = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        b = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        out.append(Segment(a, b, m.group(9).replace("\n", " ").strip()))
    return out
