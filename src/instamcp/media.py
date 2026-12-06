"""Download a reel and turn it into things a model can read: metadata, transcript, keyframes."""

from __future__ import annotations

import base64
import shutil
import subprocess
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .config import Settings


@dataclass
class MediaBundle:
    caption: str | None = None
    uploader: str | None = None
    duration: float | None = None
    thumbnail_url: str | None = None
    video_path: Path | None = None
    transcript: str | None = None
    language: str | None = None
    frames: list[bytes] = field(default_factory=list)  # JPEG bytes


def fetch(url: str, workdir: Path, settings: Settings) -> MediaBundle:
    """Download the reel with yt-dlp and collect its metadata.

    Photo posts (single image or carousel) have no video: their images are downloaded instead and
    returned as frames, so the vision model can read them like a reel's keyframes.
    """
    import yt_dlp

    workdir.mkdir(parents=True, exist_ok=True)
    opts = {
        "outtmpl": str(workdir / "video.%(ext)s"),
        "format": "best[ext=mp4]/bestvideo*+bestaudio/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "ignore_no_formats_error": True,  # photo posts: keep the metadata instead of failing
    }
    if settings.cookies_file:
        opts["cookiefile"] = settings.cookies_file
    elif settings.cookies_from_browser:
        opts["cookiesfrombrowser"] = (settings.cookies_from_browser,)

    frames: list[bytes] = []
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        entries = [e for e in (info.get("entries") or []) if e] or [info]  # carousel posts
        item = next((e for e in entries if e.get("formats")), None)
        if item:
            ydl.process_ie_result(item, download=True)
        else:
            item = entries[0]
            for e in entries[: max(1, settings.num_frames)]:
                img = _largest_image(e)
                if img:
                    frames.append(_to_jpeg(ydl.urlopen(img).read()))

    video = next((p for p in workdir.glob("video.*") if p.suffix in (".mp4", ".mkv", ".webm", ".mov")), None)
    if not video and not frames:
        raise RuntimeError("This post has no video or images that could be downloaded")
    return MediaBundle(
        caption=info.get("description") or item.get("description") or info.get("title"),
        uploader=info.get("uploader") or info.get("channel") or info.get("uploader_id"),
        duration=item.get("duration"),
        thumbnail_url=item.get("thumbnail") or info.get("thumbnail"),
        video_path=video,
        frames=frames,
    )


def _largest_image(entry: dict) -> str | None:
    thumbs = [t for t in entry.get("thumbnails") or [] if t.get("url")]
    if not thumbs:
        return entry.get("thumbnail")
    return max(thumbs, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))["url"]


def _to_jpeg(data: bytes) -> bytes:
    """Re-encode an image as a JPEG at most 768px wide, like the video keyframes."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is not installed (brew install ffmpeg)")
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-vf", "scale='min(768,iw)':-2",
         "-q:v", "4", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
        input=data, capture_output=True, timeout=60,
    )
    if out.returncode != 0 or not out.stdout:
        raise RuntimeError(f"Could not read a post image: {out.stderr.decode(errors='replace')[:200]}")
    return out.stdout


def extract_frames(video: Path, count: int, duration: float | None) -> list[bytes]:
    """Grab `count` evenly spaced keyframes as JPEGs (max 768px wide)."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is not installed (brew install ffmpeg)")
    duration = duration or _probe_duration(video) or 30.0
    frames: list[bytes] = []
    for i in range(count):
        t = duration * (i + 0.5) / count
        out = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
             "-vf", "scale='min(768,iw)':-2", "-q:v", "4", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
            capture_output=True, timeout=60,
        )
        if out.returncode == 0 and out.stdout:
            frames.append(out.stdout)
    return frames


def _probe_duration(video: Path) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, timeout=30,
    )
    try:
        return float(out.stdout.strip())
    except ValueError:
        return None


@lru_cache(maxsize=1)
def _whisper(model_name: str):
    from faster_whisper import WhisperModel

    return WhisperModel(model_name, device="auto", compute_type="int8")


def transcribe(video: Path, model_name: str) -> tuple[str | None, str | None]:
    """Speech-to-text with faster-whisper. Returns (transcript, language)."""
    try:
        segments, info = _whisper(model_name).transcribe(str(video), vad_filter=True, beam_size=5)
        text = " ".join(s.text.strip() for s in segments).strip()
    except Exception as e:  # silent reels, no audio stream, etc.
        if "audio" in str(e).lower() or "stream" in str(e).lower():
            return None, None
        raise
    return (text or None), getattr(info, "language", None)


def prepare(url: str, workdir: Path, settings: Settings) -> MediaBundle:
    bundle = fetch(url, workdir, settings)
    if bundle.video_path:
        bundle.frames = extract_frames(bundle.video_path, settings.num_frames, bundle.duration)
        bundle.transcript, bundle.language = transcribe(bundle.video_path, settings.whisper_model)
    return bundle


def b64(data: bytes) -> str:
    return base64.standard_b64encode(data).decode("ascii")
