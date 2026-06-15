#!/usr/bin/env python3
"""Extract 16kHz mono WAV from video using FFmpeg."""
import argparse
import subprocess
import sys
from pathlib import Path


def extract_audio(video_path: str, output_path: str) -> str:
    video = Path(video_path)
    if not video.exists():
        raise FileNotFoundError(video_path)

    cmd = [
        "ffmpeg", "-y", "-i", video.as_posix(),
        "-vn", "-acodec", "pcm_s16le",
        "-ar", "16000", "-ac", "1",
        output_path,
    ]
    print(f"[extract_audio] Running FFmpeg...", file=sys.stderr)
    subprocess.run(cmd, check=True, capture_output=True)
    print(f"[extract_audio] Saved: {output_path}", file=sys.stderr)
    return output_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Extract audio from video")
    parser.add_argument("video", help="Input video file")
    parser.add_argument("-o", "--output", required=True, help="Output WAV file")
    args = parser.parse_args()
    extract_audio(args.video, args.output)
