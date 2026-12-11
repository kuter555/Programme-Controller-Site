"""ffmpeg: animated background + overlay + audio -> a 10-second Story MP4."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageFilter

W, H, FPS, DURATION = 1080, 1920, 30, 10
FRAMES = FPS * DURATION
BG_SCALE = 2             # render the zoom on a 2x image so it doesn't jitter
BG_BLUR = 28
ZOOM_END = 1.08
MAX_FILE_MB = 8          # our own target. Instagram's limit is 100MB.


class RenderError(RuntimeError):
    pass


def make_background(cover_path: Path, out_path: Path) -> None:
    """Cover scaled and cropped to fill 9:16 at 2x, then blurred."""
    bw, bh = W * BG_SCALE, H * BG_SCALE
    img = Image.open(cover_path).convert("RGB")
    scale = max(bw / img.width, bh / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.BICUBIC)
    left, top = (img.width - bw) // 2, (img.height - bh) // 2
    img.crop((left, top, left + bw, top + bh)).filter(ImageFilter.GaussianBlur(BG_BLUR * BG_SCALE)).save(out_path, quality=95)


def video_filter(purple: str, opacity: float, supplied_clip: bool) -> str:
    if supplied_clip:
        base = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                f"fps={FPS},setsar=1")
    else:
        step = (ZOOM_END - 1) / (FRAMES - 1)
        # Gentle drift to the right and up as it zooms.
        base = (f"[0:v]zoompan=z='1+{step:.8f}*on':"
                f"x='(iw-iw/zoom)/2+(iw-iw/zoom)*0.25*on/{FRAMES}':"
                f"y='(ih-ih/zoom)/2-(ih-ih/zoom)*0.15*on/{FRAMES}':"
                f"d={FRAMES}:s={W}x{H}:fps={FPS},setsar=1")
    return (f"{base},drawbox=x=0:y=0:w=iw:h=ih:color={purple}@{opacity}:t=fill[bg];"
            f"[bg][1:v]overlay=0:0:format=auto,scale=out_range=tv,format=yuv420p[v]")  # JPEG sources are full range


def audio_filter(clip_seconds: float) -> str:
    fade_out = max(clip_seconds - 1, 0)
    return (f"apad,atrim=0:{clip_seconds},afade=t=in:st=0:d=0.5,afade=t=out:st={fade_out}:d=1,"
            "aformat=sample_rates=44100:channel_layouts=stereo")


def ffmpeg_command(background: Path, overlay: Path, out: Path, purple: str, opacity: float,
                   audio_path: Path | None, clip_start: float, clip_seconds: float,
                   supplied_clip: Path | None = None) -> list[str]:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if supplied_clip:
        cmd += ["-stream_loop", "-1", "-i", str(supplied_clip)]
    else:
        cmd += ["-i", str(background)]
    cmd += ["-i", str(overlay)]
    if audio_path:
        cmd += ["-ss", str(clip_start), "-i", str(audio_path)]
        graph = f"{video_filter(purple, opacity, bool(supplied_clip))};[2:a]{audio_filter(clip_seconds)}[a]"
    else:
        # Silence rather than no audio track, so every file has the same shape.
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
        graph = f"{video_filter(purple, opacity, bool(supplied_clip))};[2:a]aformat=sample_rates=44100:channel_layouts=stereo[a]"
    cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-profile:v", "high", "-preset", "medium", "-crf", "24",
            "-maxrate", "6M", "-bufsize", "12M", "-pix_fmt", "yuv420p", "-r", str(FPS),
            "-bf", "0",  # with no edit list, B-frames would delay the video start and run past 10s
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            # Instagram wants the moov atom first and no edit lists (AAC adds one by default).
            "-movflags", "+faststart", "-use_editlist", "0",
            "-frames:v", str(FRAMES), "-t", str(DURATION), str(out)]
    return cmd


def run(cmd: list[str]) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RenderError(f"{cmd[0]} failed: {result.stderr.strip()[-800:]}")


def extract_still(mp4: Path, out: Path) -> None:
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(mp4), "-frames:v", "1", "-q:v", "3", str(out)])


def probe(mp4: Path) -> dict:
    result = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(mp4)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RenderError(f"ffprobe failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


@dataclass
class Spec:
    width: int = W
    height: int = H
    duration: float = DURATION
    tolerance: float = 0.1
    max_bytes: int = MAX_FILE_MB * 1024 * 1024


def check_probe(info: dict, spec: Spec = Spec()) -> list[str]:
    """Everything wrong with a rendered file; an empty list means it can be published."""
    problems = []
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v:
        return ["no video stream"]
    if (v.get("width"), v.get("height")) != (spec.width, spec.height):
        problems.append(f"resolution {v.get('width')}x{v.get('height')}")
    if v.get("codec_name") != "h264":
        problems.append(f"video codec {v.get('codec_name')}")
    if v.get("pix_fmt") != "yuv420p":
        problems.append(f"pixel format {v.get('pix_fmt')}")
    if v.get("profile") != "High":
        problems.append(f"profile {v.get('profile')}")
    if not a:
        problems.append("no audio stream")
    else:
        if a.get("codec_name") != "aac":
            problems.append(f"audio codec {a.get('codec_name')}")
        if str(a.get("sample_rate")) != "44100" or a.get("channels") != 2:
            problems.append(f"audio {a.get('sample_rate')}Hz/{a.get('channels')}ch")
    fmt = info.get("format", {})
    duration = float(fmt.get("duration", 0))
    if abs(duration - spec.duration) > spec.tolerance:
        problems.append(f"duration {duration:.2f}s")
    size = int(fmt.get("size", 0))
    if size > spec.max_bytes:
        problems.append(f"size {size / 1048576:.1f}MB")
    return problems
