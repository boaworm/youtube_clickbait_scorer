"""Download audio from YouTube using yt-dlp."""

import time
import yt_dlp
from datetime import datetime
from pathlib import Path
from typing import Optional

from .exceptions import DownloadError


def _ts():
    return datetime.now().strftime("[%H:%M:%S]")


class _QuietLogger:
    """Swallow yt-dlp's own output; failures are logged and raised by us instead."""

    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


# Errors that a fresh stream URL will never fix — fail immediately instead of
# burning the retry budget.
_PERMANENT_ERRORS = (
    "video unavailable",
    "private video",
    "members-only",
    "removed by the uploader",
    "is not a valid URL",
    "unsupported URL",
    "sign in to confirm your age",
)


def _is_permanent(error: Exception) -> bool:
    message = str(error).lower()
    return any(marker in message for marker in _PERMANENT_ERRORS)


def download_audio(
    video_url: str,
    output_dir: Path,
    output_format: str = "m4a",
    timeout: int = 300,
    retries: int = 5,
    retry_delay: int = 2,
) -> Optional[Path]:
    """
    Download audio-only from YouTube using yt-dlp.

    Downloads the best available audio stream and converts to specified format.

    Uses yt-dlp's native downloader. Do NOT add `download_ranges` here: it makes
    yt-dlp hand the googlevideo URL to ffmpeg as the downloader, which YouTube
    403s intermittently (surfacing as "ffmpeg exited with code 8") and throttles
    to ~realtime speed when it does work. Trimming happens in audio_extractor
    instead. YouTube still 403s the native downloader now and then, but a fresh
    URL from a retry clears it.

    Args:
        video_url: YouTube video URL
        output_dir: Directory to save downloaded file
        output_format: Output audio format (m4a, mp3, wav)
        timeout: Maximum download time in seconds
        retries: Number of download attempts (each re-extracts a fresh URL)
        retry_delay: Base seconds between attempts, scaled by attempt number

    Returns:
        Path to downloaded audio file

    Raises:
        DownloadError: If every attempt fails
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    # Use safe filename template to avoid Unicode character issues
    output_template = str(output_dir / "%(title)s.%(ext)s")

    ydl_opts = {
        'format': 'bestaudio/best',
        'outtmpl': output_template,
        'quiet': True,
        'no_warnings': True,
        'noprogress': True,
        'progress_hooks': [],
        'logger': _QuietLogger(),
        'timeout': timeout,
        'restrictfilenames': True,  # Use safe filenames (no Unicode chars)
        'postprocessors': [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': output_format,
            'preferredquality': '192',
        }],
    }

    last_error = None
    for attempt in range(1, retries + 1):
        try:
            # A fresh YoutubeDL per attempt re-extracts the stream URL, which is
            # what actually clears a 403.
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(video_url, download=True)

                # Scan directory for the actual downloaded file
                # (yt-dlp may modify the filename during processing)
                for f in output_dir.iterdir():
                    if f.suffix == f'.{output_format}':
                        return f

                # Fallback: construct expected path
                return output_dir / f"{info.get('title', 'audio')}.{output_format}"

        except Exception as e:
            last_error = e
            if _is_permanent(e):
                raise DownloadError(video_url, str(e), retry_count=attempt)
            if attempt < retries:
                print(
                    f"{_ts()} INFO: [{video_url}] Download attempt {attempt}/{retries} "
                    f"failed ({e}), retrying"
                )
                time.sleep(retry_delay * attempt)

    raise DownloadError(video_url, str(last_error), retry_count=retries)

