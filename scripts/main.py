#!/usr/bin/env python3
"""
Main orchestrator for video-rough-cut-v2.

Workflow:
  1. Extract audio (16kHz mono WAV)
  2. Silero VAD → speech + silence segments
  3. Whisper on speech segments only (avoids hallucinations in music/silence)
  4. Detect filler words
  5. Analyze voice commands (especially '剪掉')
  6. Merge all proposals, generate report
  7. User review
  8. FFmpeg cut + remap transcript + optional intro
"""
import argparse
import json
import sys
import subprocess
from pathlib import Path

scripts_dir = Path(__file__).parent
sys.path.insert(0, str(scripts_dir))

import extract_audio
import vad_detect
import transcribe_segments
import detect_fillers
import analyze_commands
import cut_and_remap


def check_env() -> bool:
    """Check FFmpeg and Python dependencies."""
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        print("ERROR: FFmpeg not found. Please install FFmpeg.", file=sys.stderr)
        return False

    try:
        import torch
    except ImportError:
        print("ERROR: torch not installed. Run: pip install torch", file=sys.stderr)
        return False

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("ERROR: faster-whisper not installed. Run: pip install faster-whisper", file=sys.stderr)
        return False

    return True


def run(
    video_path: str,
    output_dir: str = "output",
    model_size: str = "small",
    min_silence: float = 1.5,
    auto: bool = False,
    intro_clip: str | None = None,
    language: str = "zh",
) -> dict:
    video = Path(video_path)
    if not video.exists():
        print(f"ERROR: Video not found: {video_path}", file=sys.stderr)
        sys.exit(1)

    stem = video.stem
    out = Path(output_dir) / stem
    out.mkdir(parents=True, exist_ok=True)

    # Step 1: Extract audio
    wav_path = out / "audio.wav"
    if not wav_path.exists():
        print("\n=== Step 1: Extracting audio ===", file=sys.stderr)
        extract_audio.extract_audio(video.as_posix(), wav_path.as_posix())
    else:
        print(f"\n=== Step 1: Using existing audio: {wav_path} ===", file=sys.stderr)

    # Step 2: VAD detection
    vad_json = out / "vad.json"
    if not vad_json.exists():
        print("\n=== Step 2: Silero VAD detection ===", file=sys.stderr)
        vad_result = vad_detect.run_vad(wav_path.as_posix())
        vad_json.write_text(json.dumps(vad_result, indent=2, ensure_ascii=False), encoding="utf-8")
    else:
        print(f"\n=== Step 2: Using existing VAD: {vad_json} ===", file=sys.stderr)
        vad_result = json.loads(vad_json.read_text(encoding="utf-8"))

    # Step 3: Transcribe speech segments only
    transcript_json = out / "transcript.json"
    if not transcript_json.exists():
        print("\n=== Step 3: Whisper on speech segments only ===", file=sys.stderr)
        transcribe_segments.transcribe_speech_segments(
            wav_path.as_posix(),
            vad_json.as_posix(),
            model_size,
            str(out),
            language,
        )
    else:
        print(f"\n=== Step 3: Using existing transcript: {transcript_json} ===", file=sys.stderr)

    # Step 4: Detect fillers
    filler_json = out / "filler_proposals.json"
    if not filler_json.exists():
        print("\n=== Step 4: Detecting filler words ===", file=sys.stderr)
        filler_props = detect_fillers.detect_fillers(transcript_json.as_posix())
        filler_json.write_text(json.dumps(filler_props, indent=2, ensure_ascii=False), encoding="utf-8")
    else:
        print(f"\n=== Step 4: Using existing fillers: {filler_json} ===", file=sys.stderr)

    # Step 5: Analyze voice commands
    command_json = out / "command_proposals.json"
    if not command_json.exists():
        print("\n=== Step 5: Analyzing voice commands ===", file=sys.stderr)
        analyze_commands.analyze(transcript_json.as_posix(), vad_json.as_posix(), str(out))
    else:
        print(f"\n=== Step 5: Using existing commands: {command_json} ===", file=sys.stderr)

    # Step 6: Build VAD silence proposals
    vad_proposals_path = out / "vad_proposals.json"
    if not vad_proposals_path.exists():
        print("\n=== Step 6: Building VAD silence proposals ===", file=sys.stderr)
        vad_props = vad_detect.filter_long_silence(vad_result, min_silence)
        vad_proposals_path.write_text(json.dumps(vad_props, indent=2, ensure_ascii=False), encoding="utf-8")
    else:
        print(f"\n=== Step 6: Using existing VAD proposals: {vad_proposals_path} ===", file=sys.stderr)

    # Step 7: Generate report (merge for display, but don't cut yet)
    print("\n=== Step 7: Generating report ===", file=sys.stderr)
    all_proposal_files = [
        vad_proposals_path.as_posix(),
        filler_json.as_posix(),
        command_json.as_posix(),
    ]
    # Merge for report
    merged = cut_and_remap.merge_all_proposals(all_proposal_files)
    report_path = out / "report.md"
    report_path.write_text(cut_and_remap.build_report(merged), encoding="utf-8")

    print("\n========================================", file=sys.stderr)
    print(" Analysis complete!", file=sys.stderr)
    print("========================================", file=sys.stderr)
    print(f" Report:        {report_path}", file=sys.stderr)
    print(f" Proposals:     {out / 'proposals.json'}", file=sys.stderr)
    print(f" Script (orig): {out / 'script.md'}", file=sys.stderr)
    print("", file=sys.stderr)

    if auto:
        print(" Auto mode: applying cuts...", file=sys.stderr)
        result = cut_and_remap.process(
            video.as_posix(),
            all_proposal_files,
            str(out),
            transcript_json.as_posix(),
            intro_clip,
        )
        print("\n========================================", file=sys.stderr)
        print(" Cut complete!", file=sys.stderr)
        print("========================================", file=sys.stderr)
        print(f" Video:            {out / 'video.mp4'}", file=sys.stderr)
        print(f" Script (cut):     {out / 'script_cut.md'}", file=sys.stderr)
        print(f" Transcript (cut): {out / 'transcript_cut.json'}", file=sys.stderr)
        print("========================================", file=sys.stderr)
        return result
    else:
        print(" Next steps:", file=sys.stderr)
        print(f"  1. Review the report: cat '{report_path}'", file=sys.stderr)
        print(f"  2. If satisfied, apply cuts:", file=sys.stderr)
        print(f"     python scripts/cut_and_remap.py '{video}' --proposals", file=sys.stderr)
        print(f"       '{vad_proposals_path}' '{filler_json}' '{command_json}'", file=sys.stderr)
        print(f"       --output-dir '{out}' --transcript '{transcript_json}'", file=sys.stderr)
        if intro_clip:
            print(f"       --intro-clip '{intro_clip}'", file=sys.stderr)
        print("========================================", file=sys.stderr)
        return {"proposals": merged, "report": str(report_path), "output_dir": str(out)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Video rough-cut v2 orchestrator")
    parser.add_argument("video", help="Input video file")
    parser.add_argument("--output-dir", default="output", help="Output directory")
    parser.add_argument("--model", default="small", help="Whisper model size")
    parser.add_argument("--min-silence", type=float, default=1.5, help="Min silence threshold (seconds)")
    parser.add_argument("--auto", action="store_true", help="Auto-apply cuts without review")
    parser.add_argument("--intro-clip", help="Optional intro video clip to prepend")
    parser.add_argument("--language", default="zh", help="Language code for Whisper")
    args = parser.parse_args()

    if not check_env():
        sys.exit(1)

    run(args.video, args.output_dir, args.model, args.min_silence, args.auto, args.intro_clip, args.language)
