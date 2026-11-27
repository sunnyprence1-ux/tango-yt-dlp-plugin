"""Capture one JPEG from the current Tango broadcast."""
import re
import subprocess
import sys

from yt_dlp import YoutubeDL


def capture(stream_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{22}", stream_id):
        raise ValueError("Invalid Tango stream ID.")
    with YoutubeDL({"quiet": True, "socket_timeout": 5}) as downloader:
        info = downloader.extract_info(f"https://www.tango.me/stream/{stream_id}", download=False)
        if not info["is_live"]:
            raise ValueError("This broadcast has ended.")
        formats = [item for item in info["formats"] if item.get("vcodec") != "none"]
        source = min(formats, key=lambda item: item.get("height") or float("inf"))
        # The extractor's playlist relay stays alive until FFmpeg has its frame.
        return subprocess.check_output([
            "ffmpeg", "-nostdin", "-loglevel", "error", "-rw_timeout", "5000000",
            "-i", source["url"], "-map", "0:v:0", "-frames:v", "1",
            "-vf", "scale=240:-2", "-c:v", "mjpeg", "-threads:v", "1",
            "-f", "image2pipe", "pipe:1",
        ], timeout=8)


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(capture(sys.argv[1]))
    except Exception:
        sys.exit(1)
