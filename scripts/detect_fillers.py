#!/usr/bin/env python3
"""
Detect filler words from Whisper transcript with word-level timestamps.
Outputs cut proposals for consecutive filler blocks.
"""
import argparse
import json
import re
import sys
from pathlib import Path

# Chinese + English filler patterns
FILLER_WORDS = {
    # Single character fillers
    "嗯", "啊", "呃", "唉", "哦", "喔", "哎",
    # Multi-character fillers
    "那个", "这个", "就是", "然后", "对吧", "是不是",
    "那个什么", "你知道", "我的意思是", "怎么说呢",
    # English fillers
    "um", "uh", "like", "you know", "so", "well", "actually",
    "basically", "literally", "kind of", "sort of",
}

# Regex for single-char fillers that may repeat
FILLER_REPEAT_RE = re.compile(r"^[嗯啊呃唉哦喔哎]+$")


def is_filler(text: str) -> bool:
    t = text.strip().lower()
    if t in FILLER_WORDS:
        return True
    if FILLER_REPEAT_RE.match(text.strip()):
        return True
    return False


def detect_fillers(transcript_json: str, min_block_duration: float = 0.3) -> list[dict]:
    data = json.loads(Path(transcript_json).read_text(encoding="utf-8"))
    segments = data.get("segments", [])
    proposals = []

    for seg in segments:
        words = seg.get("words", [])
        if not words:
            continue

        # Group consecutive filler words
        filler_blocks = []
        current_block = []

        for w in words:
            word_text = w["word"].strip()
            if is_filler(word_text):
                current_block.append(w)
            else:
                if current_block:
                    filler_blocks.append(current_block)
                    current_block = []
        if current_block:
            filler_blocks.append(current_block)

        for block in filler_blocks:
            if not block:
                continue
            start = block[0]["start"]
            end = block[-1]["end"]
            duration = end - start

            if duration < min_block_duration and len(block) == 1:
                # Skip isolated very short fillers to avoid over-cutting
                continue

            filler_text = "".join(w["word"] for w in block)
            proposals.append({
                "start": round(start, 3),
                "end": round(end, 3),
                "type": "filler",
                "reason": f"Filler words: '{filler_text}' ({len(block)} words, {round(duration, 2)}s)",
                "source_text": filler_text,
            })

    print(f"[detect_fillers] Found {len(proposals)} filler blocks", file=sys.stderr)
    return proposals


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Detect filler words from transcript")
    parser.add_argument("transcript_json", help="Transcript JSON with word timestamps")
    parser.add_argument("--min-duration", type=float, default=0.3, help="Minimum filler block duration")
    parser.add_argument("-o", "--output", help="Output JSON file")
    args = parser.parse_args()

    proposals = detect_fillers(args.transcript_json, args.min_duration)
    json_out = json.dumps(proposals, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(json_out, encoding="utf-8")
    else:
        print(json_out)
