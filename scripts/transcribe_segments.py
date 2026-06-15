#!/usr/bin/env python3
"""
Transcribe audio using faster-whisper, but ONLY on VAD speech segments.
This avoids Whisper hallucinations in background music / long silences.
Outputs transcript with timestamps mapped back to the original audio timeline.
"""
import argparse
import json
import sys
import tempfile
from pathlib import Path

import numpy as np

try:
    from faster_whisper import WhisperModel
except ImportError as e:
    print("ERROR: faster-whisper not installed. Run: pip install faster-whisper", file=sys.stderr)
    sys.exit(1)


def read_wav(wav_path: str) -> tuple[np.ndarray, int]:
    """Read mono 16-bit WAV into numpy int16 array."""
    import wave
    with wave.open(wav_path, "rb") as wf:
        n_channels = wf.getnchannels()
        framerate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)
        audio = np.frombuffer(raw, dtype=np.int16)
        if n_channels > 1:
            audio = audio.reshape(-1, n_channels).mean(axis=1).astype(np.int16)
        return audio, framerate


def write_wav(wav_path: str, audio: np.ndarray, framerate: int) -> None:
    """Write mono 16-bit WAV from numpy int16 array."""
    import wave
    with wave.open(wav_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(framerate)
        wf.writeframes(audio.astype(np.int16).tobytes())


def build_concatenated_audio(
    audio: np.ndarray,
    framerate: int,
    speech_segments: list[dict],
    gap_sec: float = 0.05,
) -> tuple[np.ndarray, list[dict]]:
    """
    Concatenate speech segments with small silent gaps.
    Returns (concat_audio, boundaries) where boundaries map concat timestamps
    back to original timestamps.
    """
    if not speech_segments:
        return np.array([], dtype=np.int16), []

    gap_samples = int(gap_sec * framerate)
    separator = np.zeros(gap_samples, dtype=np.int16)

    chunks = []
    boundaries = []
    concat_samples = 0

    for seg in speech_segments:
        start_sample = int(seg["start"] * framerate)
        end_sample = int(seg["end"] * framerate)
        # Clamp to audio bounds
        start_sample = max(0, min(start_sample, len(audio)))
        end_sample = max(0, min(end_sample, len(audio)))
        if start_sample >= end_sample:
            continue

        chunk = audio[start_sample:end_sample]

        if chunks:
            chunks.append(separator)
            concat_samples += gap_samples

        boundaries.append({
            "orig_start": seg["start"],
            "orig_end": seg["end"],
            "concat_start": concat_samples / framerate,
            "concat_end": (concat_samples + len(chunk)) / framerate,
        })
        chunks.append(chunk)
        concat_samples += len(chunk)

    if not chunks:
        return np.array([], dtype=np.int16), []

    concat_audio = np.concatenate(chunks)
    return concat_audio, boundaries


def map_timestamp(t: float, boundaries: list[dict]) -> float:
    """Map a timestamp from concatenated audio back to original audio."""
    if not boundaries:
        return t

    # Before first segment
    if t <= boundaries[0]["concat_start"]:
        return boundaries[0]["orig_start"]

    # After last segment
    if t >= boundaries[-1]["concat_end"]:
        return boundaries[-1]["orig_end"]

    for b in boundaries:
        if b["concat_start"] <= t <= b["concat_end"]:
            return b["orig_start"] + (t - b["concat_start"])

    # Falls in a gap between segments -> snap to end of previous segment
    for i in range(len(boundaries) - 1):
        if boundaries[i]["concat_end"] < t < boundaries[i + 1]["concat_start"]:
            return boundaries[i]["orig_end"]

    return boundaries[-1]["orig_end"]


def transcribe_speech_segments(
    wav_path: str,
    vad_json: str,
    model_size: str = "small",
    output_dir: str = "output",
    language: str = "zh",
) -> dict:
    wav = Path(wav_path)
    if not wav.exists():
        raise FileNotFoundError(wav_path)

    # Load VAD result
    vad_data = json.loads(Path(vad_json).read_text(encoding="utf-8"))
    speech_segments = vad_data.get("speech_segments", [])
    if not speech_segments:
        print("[transcribe_segments] WARNING: No speech segments found. Falling back to full audio.", file=sys.stderr)
        speech_segments = [{"start": 0.0, "end": vad_data.get("duration", 0.0)}]

    # Read and concatenate speech segments
    print(f"[transcribe_segments] Loading audio: {wav_path}", file=sys.stderr)
    audio, framerate = read_wav(wav_path)

    print(f"[transcribe_segments] Building speech-only audio ({len(speech_segments)} segments)...", file=sys.stderr)
    concat_audio, boundaries = build_concatenated_audio(audio, framerate, speech_segments)

    if len(concat_audio) == 0:
        raise RuntimeError("No valid audio after extracting speech segments")

    # Save temporary concatenated audio
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_path = tmp.name
    write_wav(tmp_path, concat_audio, framerate)

    try:
        print(f"[transcribe_segments] Loading faster-whisper model: {model_size}", file=sys.stderr)
        model = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=4)

        print(f"[transcribe_segments] Transcribing speech-only audio ({len(concat_audio)/framerate:.2f}s)...", file=sys.stderr)
        segments, info = model.transcribe(
            tmp_path,
            beam_size=5,
            word_timestamps=True,
            language=language,
        )

        result_segments = []
        full_text_parts = []
        for seg in segments:
            words = []
            if seg.words:
                for w in seg.words:
                    words.append({
                        "word": w.word,
                        "start": round(map_timestamp(w.start, boundaries), 3),
                        "end": round(map_timestamp(w.end, boundaries), 3),
                    })

            seg_dict = {
                "id": seg.id,
                "start": round(map_timestamp(seg.start, boundaries), 3),
                "end": round(map_timestamp(seg.end, boundaries), 3),
                "text": seg.text.strip(),
                "words": words,
            }
            result_segments.append(seg_dict)
            full_text_parts.append(seg.text.strip())

        result = {
            "language": info.language,
            "language_probability": info.language_probability,
            "duration": round(vad_data.get("duration", 0), 2),
            "segments": result_segments,
            "full_text": " ".join(full_text_parts),
        }

        # Save outputs
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        json_path = out_dir / "transcript.json"
        json_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[transcribe_segments] Transcript JSON saved: {json_path}", file=sys.stderr)

        script_path = out_dir / "script.md"
        script_path.write_text(_build_script_md(result), encoding="utf-8")
        print(f"[transcribe_segments] Script MD saved: {script_path}", file=sys.stderr)

        return result
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def _build_script_md(data: dict) -> str:
    lines = [
        "# 视频文案脚本",
        "",
        f"> 语言: {data.get('language', 'unknown')} | 时长: {data.get('duration', 0)}s",
        "> 此文件由 video-rough-cut-v2 自动生成，供后续 skill 读取。",
        "",
        "## 带时间戳全文",
        "",
        "| 时间 | 内容 |",
        "|------|------|",
    ]
    for seg in data["segments"]:
        ts = _fmt_time(seg["start"])
        text = seg["text"].replace("|", "\\|").replace("\n", " ")
        lines.append(f"| `{ts}` | {text} |")

    lines.extend(["", "## 关键时间点", ""])
    for seg in data["segments"]:
        ts = _fmt_time(seg["start"])
        text = seg["text"].strip()
        if len(text) > 40:
            text = text[:40] + "..."
        lines.append(f"- `{ts}` — {text}")

    lines.append("")
    return "\n".join(lines)


def _fmt_time(seconds: float) -> str:
    m = int(seconds // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 100)
    return f"{m:02d}:{s:02d}.{ms:02d}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Transcribe speech segments only")
    parser.add_argument("wav", help="Input WAV file")
    parser.add_argument("vad_json", help="VAD JSON with speech_segments")
    parser.add_argument("--model", default="small", help="Whisper model size")
    parser.add_argument("--language", default="zh", help="Language code")
    parser.add_argument("--output-dir", default="output", help="Output directory")
    args = parser.parse_args()

    result = transcribe_speech_segments(args.wav, args.vad_json, args.model, args.output_dir, args.language)
    print(json.dumps(result, indent=2, ensure_ascii=False))
