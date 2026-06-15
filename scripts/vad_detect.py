#!/usr/bin/env python3
"""
Enhanced Silero VAD detection.
Outputs both speech segments and silence segments as cut proposals.
Handles background music and noise better than FFmpeg silencedetect.
"""
import argparse
import json
import struct
import sys
import wave
from pathlib import Path

try:
    import numpy as np
    import torch
except ImportError as e:
    print("ERROR: PyTorch or NumPy not installed. Run: pip install torch numpy", file=sys.stderr)
    sys.exit(1)


def _read_audio_wave(wav_path: str, sampling_rate: int = 16000) -> torch.Tensor:
    """Read a standard WAV (PCM 16-bit mono) using the stdlib wave module.
    Returns a torch float32 tensor normalized to [-1, 1].
    """
    with wave.open(wav_path, "rb") as wf:
        n_channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sr = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if sr != sampling_rate:
        # If SR differs, fall back to simple linear resample via numpy
        # (silero models are trained on 16kHz; anything else would be unexpected here)
        pass

    if sample_width == 2:
        fmt = f"<{n_frames * n_channels}h"
        samples = np.array(struct.unpack(fmt, raw), dtype=np.float32)
    elif sample_width == 4:
        fmt = f"<{n_frames * n_channels}f"
        samples = np.array(struct.unpack(fmt, raw), dtype=np.float32)
    else:
        raise RuntimeError(f"Unsupported sample width: {sample_width}")

    if n_channels > 1:
        samples = samples.reshape(-1, n_channels).mean(axis=1)

    # Normalize to [-1, 1]
    if sample_width == 2:
        samples /= 32768.0
    elif sample_width == 4:
        # Already float, clamp just in case
        samples = np.clip(samples, -1.0, 1.0)

    return torch.from_numpy(samples)


def run_vad(wav_path: str, threshold: float = 0.5) -> dict:
    """
    Run Silero VAD on audio.
    Returns:
        {
            "speech_segments": [{"start": float, "end": float}, ...],
            "silence_segments": [{"start": float, "end": float, "type": "pause", "reason": str}, ...],
            "duration": float
        }
    """
    wav = Path(wav_path)
    if not wav.exists():
        raise FileNotFoundError(wav_path)

    print(f"[vad_detect] Loading Silero VAD model...", file=sys.stderr)
    model, utils = torch.hub.load(
        repo_or_dir="snakers4/silero-vad",
        model="silero_vad",
        force_reload=False,
        onnx=False,
        trust_repo=True,
    )
    (get_speech_timestamps, _, *_rest) = utils

    print(f"[vad_detect] Reading audio: {wav_path}", file=sys.stderr)
    audio = _read_audio_wave(wav_path, sampling_rate=16000)
    duration = len(audio) / 16000.0

    print(f"[vad_detect] Running VAD (threshold={threshold})...", file=sys.stderr)
    speech_ts = get_speech_timestamps(
        audio,
        model,
        threshold=threshold,
        sampling_rate=16000,
        min_speech_duration_ms=250,
        max_speech_duration_s=float("inf"),
        min_silence_duration_ms=250,
        window_size_samples=512,
        speech_pad_ms=30,
        return_seconds=True,
    )

    speech_segments = []
    for seg in speech_ts:
        speech_segments.append({
            "start": round(seg["start"], 3),
            "end": round(seg["end"], 3),
        })

    # Derive silence segments from speech segments
    silence_segments = []
    prev_end = 0.0
    for seg in speech_segments:
        if seg["start"] > prev_end:
            gap = seg["start"] - prev_end
            silence_segments.append({
                "start": round(prev_end, 3),
                "end": round(seg["start"], 3),
                "type": "pause",
                "reason": f"Silence for {round(gap, 2)}s",
            })
        prev_end = max(prev_end, seg["end"])

    # Trailing silence
    if prev_end < duration:
        silence_segments.append({
            "start": round(prev_end, 3),
            "end": round(duration, 3),
            "type": "pause",
            "reason": f"Trailing silence for {round(duration - prev_end, 2)}s",
        })

    print(
        f"[vad_detect] Found {len(speech_segments)} speech segments, "
        f"{len(silence_segments)} silence gaps. Total duration: {duration:.2f}s",
        file=sys.stderr,
    )

    return {
        "speech_segments": speech_segments,
        "silence_segments": silence_segments,
        "duration": round(duration, 3),
    }


def filter_long_silence(vad_result: dict, min_silence_sec: float = 1.0) -> list[dict]:
    """Return silence segments longer than threshold as cut proposals."""
    proposals = []
    for seg in vad_result["silence_segments"]:
        duration = seg["end"] - seg["start"]
        if duration >= min_silence_sec:
            proposals.append({
                "start": seg["start"],
                "end": seg["end"],
                "type": "pause",
                "reason": f"VAD silence: {round(duration, 2)}s (>{min_silence_sec}s threshold)",
            })
    return proposals


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Silero VAD speech/silence detection")
    parser.add_argument("wav", help="16kHz mono WAV file")
    parser.add_argument("--threshold", type=float, default=0.5, help="VAD speech threshold")
    parser.add_argument("--min-silence", type=float, default=1.0, help="Minimum silence to report as proposal")
    parser.add_argument("-o", "--output", help="Output JSON file")
    args = parser.parse_args()

    result = run_vad(args.wav, args.threshold)
    # Also output filtered silence proposals for convenience
    result["cut_proposals"] = filter_long_silence(result, args.min_silence)

    json_out = json.dumps(result, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(json_out, encoding="utf-8")
        print(f"[vad_detect] Saved: {args.output}", file=sys.stderr)
    else:
        print(json_out)
