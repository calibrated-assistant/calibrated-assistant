"""Reels: script, edit, burned-in Arabic subtitles, SRT, thumbnail, light phone preview (toolkit batch 4, 28 Dec 2026).

Pipeline (all local, ffmpeg + libass, nothing is published):

    script  ->  scenes (on-screen text, seconds)  ->  1080x1920 video with the scenes' Arabic subtitles burned in
            ->  .srt beside it  ->  thumbnail.jpg  ->  preview.mp4 (540x960, H.264, faststart: opens on a phone)

`verify_reel` checks the result before Allan sees it: resolution, duration, audio track, the moov atom at the start
(fast start), and that every subtitle cue is exactly the scripted text, inside the video, in order, without overlap.

Claims guard: a script may not carry a number that is not in Allan's brief, nor promise returns («مضمون», «ربح أكيد»,
"guaranteed", "risk-free"). A script that fails is returned with the problems, not rendered.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import media
from .language_tools import numbers

W, H = 1080, 1920
PREVIEW = (540, 960)
MAX_SCENE_CHARS = 90
_PROMISE = re.compile(r"مضمون|مضمونة|ربح\s+أكيد|ربح\s+اكيد|بدون\s+مخاطر|بلا\s+مخاطر|\bguarantee(?:d)?\b|\brisk[- ]free\b|"
                      r"\bsure\s+profit\b|\b100%\s+(?:win|profit)", re.I)


class ReelError(RuntimeError):
    pass


@dataclass
class Scene:
    text: str
    seconds: float


@dataclass
class Script:
    title: str
    scenes: list[Scene]
    problems: list[str] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return round(sum(s.seconds for s in self.scenes), 2)


SCRIPT_PROMPT = (
    "Write a short vertical video (reel) script in Arabic for Allan's brand from his brief. Return ONLY JSON: "
    '{"title": "...", "scenes": [{"text": "...", "seconds": 3.5}]}. 4 to 8 scenes, 2 to 6 seconds each, total under '
    "45 seconds. Each scene text is what appears on screen and is spoken: one short sentence, at most 90 characters. "
    "Scene 1 is a hook, the last scene a clear call to action. Use ONLY facts and numbers from the brief. Never promise "
    "profit or returns, never say guaranteed or risk-free."
)


def check_script(sc: Script, brief: str) -> Script:
    allowed = set(numbers(brief))
    sc.problems = []
    for i, s in enumerate(sc.scenes, 1):
        if not s.text.strip():
            sc.problems.append(f"scene {i}: empty")
        if len(s.text) > MAX_SCENE_CHARS:
            sc.problems.append(f"scene {i}: longer than {MAX_SCENE_CHARS} characters")
        if not 1.0 <= s.seconds <= 8.0:
            sc.problems.append(f"scene {i}: {s.seconds}s is outside 1 to 8 seconds")
        extra = [n for n in numbers(s.text) if n not in allowed]
        if extra:
            sc.problems.append(f"scene {i}: numbers not in the brief: {', '.join(extra)}")
        if _PROMISE.search(s.text):
            sc.problems.append(f"scene {i}: promises a result («{_PROMISE.search(s.text).group(0)}»)")
    if not sc.scenes:
        sc.problems.append("no scenes")
    if sc.duration > 60:
        sc.problems.append(f"total {sc.duration}s is over 60 seconds")
    return sc


def parse_script(raw: str) -> Script:
    m = re.search(r"\{.*\}", raw or "", re.S)
    d = json.loads(m.group(0)) if m else {}
    return Script(str(d.get("title") or "reel"),
                  [Scene(str(x.get("text", "")).strip(), float(x.get("seconds", 3))) for x in d.get("scenes") or []])


def write_script(model, brief: str) -> Script:
    raw = model.converse(SCRIPT_PROMPT, [{"role": "user", "content": brief}], max_tokens=1200, temperature=0.4)
    return check_script(parse_script(raw), brief)


def segments(sc: Script) -> list[media.Segment]:
    out, t = [], 0.0
    for s in sc.scenes:
        out.append(media.Segment(round(t, 3), round(t + s.seconds - 0.05, 3), s.text))
        t += s.seconds
    return out


def arabic_font() -> str:
    """A font that has Arabic glyphs, or ReelError. libass shapes Arabic with fribidi + harfbuzz."""
    if shutil.which("fc-list"):
        out = subprocess.run(["fc-list", ":lang=ar", "family"], capture_output=True, text=True, timeout=20).stdout
        fams = [x.split(",")[0].strip() for x in out.splitlines() if x.strip()]
        for pref in ("Noto Naskh Arabic", "Noto Sans Arabic", "Amiri", "DejaVu Sans", "FreeSerif"):
            if pref in fams:
                return pref
        if fams:
            return fams[0]
    raise ReelError("no_arabic_font")


def _run(args: list[str], timeout: int = 600) -> None:
    r = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    if r.returncode != 0:
        raise ReelError("ffmpeg_failed: " + (r.stderr or b"").decode("utf-8", "replace")[-300:])


def render(sc: Script, out_dir: Path, *, audio: Path | None = None, colors=("0x0b1220", "0x13294b")) -> dict:
    """Render the reel. Returns paths: video, srt, thumbnail, preview. Never overwrites: out_dir must be new/empty."""
    if sc.problems:
        raise ReelError("script_has_problems")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ReelError("out_dir_not_empty")
    ff = shutil.which("ffmpeg") or "ffmpeg"
    font = arabic_font()
    srt = out / "reel.srt"
    srt.write_text(media.to_srt(segments(sc), max_chars=MAX_SCENE_CHARS + 10), encoding="utf-8")
    dur = sc.duration
    style = (f"FontName={font},FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,"
             "Outline=2,Shadow=0,Alignment=2,MarginV=70,WrapStyle=0")
    src_v = ["-f", "lavfi", "-i", f"gradients=s={W}x{H}:c0={colors[0]}:c1={colors[1]}:d={dur}:speed=0.01:r=30"]
    src_a = ["-i", str(audio)] if audio else ["-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={dur}"]
    video = out / "reel.mp4"
    _run_in(out, [ff, "-nostdin", "-y", "-v", "error", *src_v, *src_a,
                  "-vf", f"subtitles={srt.name}:charenc=UTF-8:force_style='{style}'",
                  "-map", "0:v", "-map", "1:a", "-t", str(dur), "-c:v", "libx264", "-preset", "veryfast",
                  "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                  video.name])
    thumb = out / "thumbnail.jpg"
    _run([ff, "-nostdin", "-y", "-v", "error", "-ss", str(min(1.0, dur / 2)), "-i", str(video), "-frames:v", "1",
          "-q:v", "3", str(thumb)])
    preview = out / "preview.mp4"
    _run([ff, "-nostdin", "-y", "-v", "error", "-i", str(video), "-vf", f"scale={PREVIEW[0]}:{PREVIEW[1]}",
          "-c:v", "libx264", "-profile:v", "main", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(preview)])
    return {"video": video, "srt": srt, "thumbnail": thumb, "preview": preview}


def _run_in(cwd: Path, args: list[str]) -> None:
    """ffmpeg's subtitles filter takes a filename; running inside the folder avoids escaping a path."""
    r = subprocess.run(args, capture_output=True, timeout=900, check=False, cwd=str(cwd))
    if r.returncode != 0:
        raise ReelError("ffmpeg_failed: " + (r.stderr or b"").decode("utf-8", "replace")[-300:])


def _probe(path: Path) -> dict:
    r = subprocess.run([shutil.which("ffprobe") or "ffprobe", "-v", "error", "-show_entries",
                        "format=duration:stream=codec_type,width,height", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=60, check=False)
    return json.loads(r.stdout or "{}")


def _faststart(path: Path) -> bool:
    head = Path(path).read_bytes()[:200_000]
    m, d = head.find(b"moov"), head.find(b"mdat")
    return m != -1 and (d == -1 or m < d)


def verify_reel(paths: dict, sc: Script) -> list[str]:
    """Problems found in the rendered reel ([] = ready to show Allan)."""
    bad = []
    for key, size in (("video", (W, H)), ("preview", PREVIEW)):
        p = _probe(paths[key])
        streams = p.get("streams") or []
        v = next((s for s in streams if s.get("codec_type") == "video"), {})
        if (v.get("width"), v.get("height")) != size:
            bad.append(f"{key}: size {v.get('width')}x{v.get('height')}, expected {size[0]}x{size[1]}")
        if not any(s.get("codec_type") == "audio" for s in streams):
            bad.append(f"{key}: no audio track")
        dur = float((p.get("format") or {}).get("duration") or 0)
        if abs(dur - sc.duration) > 0.5:
            bad.append(f"{key}: {dur:.2f}s, expected {sc.duration}s")
        if not _faststart(paths[key]):
            bad.append(f"{key}: not fast-start (a phone waits for the whole file)")
    cues = media.parse_srt(Path(paths["srt"]).read_text(encoding="utf-8"))
    if [c.text for c in cues] != [s.text for s in sc.scenes]:
        bad.append("srt text differs from the script")
    for a, b in zip(cues, cues[1:]):
        if b.start < a.end:
            bad.append(f"srt cues overlap at {b.start:.2f}s")
    if cues and cues[-1].end > sc.duration + 0.01:
        bad.append("srt runs past the end of the video")
    if Path(paths["preview"]).stat().st_size > 8_000_000:
        bad.append("preview larger than 8 MB")
    return bad
