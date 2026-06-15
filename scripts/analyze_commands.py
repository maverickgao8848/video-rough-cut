#!/usr/bin/env python3
"""
Detect voice commands (especially '剪掉') and determine what to cut.
Uses VAD boundaries + transcript analysis for smart backtracking.
"""
import argparse
import json
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path


def load_json(path: str) -> dict | list:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _find_vad_boundary_before(vad_data: dict, timestamp: float) -> float:
    """Find the start of the previous VAD speech segment before timestamp."""
    speech = vad_data.get("speech_segments", [])
    best = 0.0
    for seg in speech:
        if seg["end"] <= timestamp:
            best = seg["start"]
        else:
            break
    return best


def _normalize_for_similarity(text: str) -> str:
    """Normalize spoken transcript text for fuzzy take-to-take matching."""
    return re.sub(r"[\s，。！？、,.!?;；:：\"'“”‘’（）()\[\]【】]+", "", text.lower())


def _collect_block_text(
    segments: list[dict],
    start_idx: int,
    end_idx: int,
    max_chars: int = 140,
) -> str:
    parts = []
    for seg in segments[start_idx:end_idx]:
        text = _normalize_for_similarity(seg.get("text", ""))
        if not text:
            continue
        parts.append(text)
        if sum(len(p) for p in parts) >= max_chars:
            break
    return "".join(parts)[:max_chars]


def _previous_command_end(
    cmd_idx: int,
    segments: list[dict],
    keywords: list[str],
) -> float:
    """Do not let a repeated-block backtrack cross an earlier edit command."""
    for idx in range(cmd_idx - 1, -1, -1):
        text = segments[idx].get("text", "")
        lower_text = text.lower()
        if any(kw in text or kw in lower_text for kw in keywords):
            return segments[idx]["end"]
    return 0.0


def _find_repeated_block_start(
    cmd_idx: int,
    segments: list[dict],
    keywords: list[str],
    window_before: float = 90.0,
    window_after: float = 45.0,
    min_similarity: float = 0.65,
    block_chars: int = 70,
) -> tuple[float | None, float]:
    """
    Detect "bad take -> 剪掉 -> re-say good take" at block level.

    Adjacent sentence matching is too narrow for spoken "刚才整段剪掉" commands:
    the corrected take often starts several segments after the command and repeats
    a whole paragraph. This searches prior paragraph starts against the post-command
    paragraph and returns the best matching prior start.
    """
    cmd_seg = segments[cmd_idx]
    post_start_idx = cmd_idx + 1
    if post_start_idx >= len(segments):
        return None, 0.0

    post_deadline = cmd_seg["end"] + window_after
    post_end_idx = post_start_idx
    while post_end_idx < len(segments) and segments[post_end_idx]["start"] <= post_deadline:
        post_end_idx += 1

    post_text = _collect_block_text(segments, post_start_idx, post_end_idx, max_chars=block_chars)
    if len(post_text) < 8:
        return None, 0.0

    lower_bound = max(
        cmd_seg["start"] - window_before,
        _previous_command_end(cmd_idx, segments, keywords),
    )

    best_start = None
    best_score = 0.0
    for idx in range(cmd_idx - 1, -1, -1):
        seg = segments[idx]
        if seg["start"] < lower_bound:
            break

        candidate_text = _collect_block_text(segments, idx, cmd_idx, max_chars=len(post_text))
        if len(candidate_text) < 8:
            continue

        score = SequenceMatcher(None, candidate_text, post_text[:len(candidate_text)]).ratio()
        if score > best_score:
            best_score = score
            best_start = seg["start"]

    if best_start is not None and best_score >= min_similarity:
        return best_start, best_score
    return None, best_score


def _smart_backtrack_v3(
    cmd_start: float,
    cmd_idx: int,
    segments: list[dict],
    vad_data: dict | None,
) -> float:
    """
    Smart backtrack to find the start of the bad-take block.
    Uses VAD speech boundaries and transcript cues.
    """
    prev = [s for s in segments if s["end"] <= cmd_start]
    if not prev:
        return max(0.0, cmd_start - 3.0)

    restart_markers = (
        "ok", "好", "那下面", "下一个", "首先", "第一个", "我们进入",
        "开始", "回到", "重来", "重新", "下面", "接下来",
    )

    # Try VAD boundary first
    vad_boundary = None
    if vad_data:
        vad_boundary = _find_vad_boundary_before(vad_data, cmd_start)

    best_start = prev[-1]["start"]

    for idx in range(len(prev) - 1, -1, -1):
        s = prev[idx]
        text = s["text"].strip().lower()

        # Condition 1: >2s gap → natural break
        if idx < len(prev) - 1:
            gap = prev[idx + 1]["start"] - s["end"]
            if gap > 2.0:
                best_start = prev[idx + 1]["start"]
                break

        # Condition 2: restart marker
        if any(text.startswith(m) for m in restart_markers):
            best_start = s["start"]
            break

        # Condition 3: max 15s backtrack
        if cmd_start - s["start"] > 15.0:
            best_start = s["start"]
            break

        best_start = s["start"]

    # If VAD boundary is earlier but within reason, prefer it (it's more precise)
    if vad_boundary is not None and vad_boundary < best_start and cmd_start - vad_boundary <= 20.0:
        return vad_boundary

    return best_start


def find_voice_commands(
    segments: list[dict],
    vad_data: dict | None = None,
    similarity_threshold: float = 0.75,
) -> list[dict]:
    """
    Detect '剪掉' / '删掉' / 'cut' / 'delete' commands.
    Smart determination of what should be cut.
    """
    proposals = []
    keywords = ["剪掉", "删掉", "cut", "delete", "重来", "重新来"]
    time_pattern = re.compile(
        r"(?:过去|前面|previous|last)\s*(\d+(?:\.\d+)?)\s*(秒|秒钟|秒鐘|分钟|分鐘|min|minute|seconds?|s)"
    )

    for i, seg in enumerate(segments):
        text = seg["text"]
        lower_text = text.lower()

        matched_kw = None
        for kw in keywords:
            if kw in text or kw in lower_text:
                matched_kw = kw
                break
        if not matched_kw:
            continue

        # Explicit time reference: "剪掉过去10秒"
        match = time_pattern.search(text)
        if match:
            val = float(match.group(1))
            unit = match.group(2)
            if unit in ("分钟", "分鐘", "min", "minute"):
                val *= 60
            cmd_time = seg["start"]
            cut_start = max(0.0, cmd_time - val)
            cut_end = seg["end"]
            proposals.append({
                "start": round(cut_start, 3),
                "end": round(cut_end, 3),
                "type": "voice_command",
                "reason": f"Voice command '{matched_kw}' with explicit time: -{val}s",
                "source_text": text,
            })
            continue

        # No explicit time — smart detection
        cmd_start = seg["start"]
        cmd_end = seg["end"]
        best_start = None
        reason = ""

        # Strategy A: correction pattern "say wrong(A) → 剪掉 → re-say(B)"
        if i > 0 and i < len(segments) - 1:
            prev_seg = segments[i - 1]
            next_seg = segments[i + 1]
            t_prev = prev_seg["text"].strip()
            t_next = next_seg["text"].strip()

            if t_prev and t_next:
                len_ratio = min(len(t_prev), len(t_next)) / max(len(t_prev), len(t_next)) if max(len(t_prev), len(t_next)) > 0 else 0
                if len_ratio >= 0.5:
                    sim = SequenceMatcher(None, t_prev, t_next).ratio()
                    if sim >= similarity_threshold:
                        best_start = prev_seg["start"]
                        reason = (
                            f"Voice command '{matched_kw}' + correction detected "
                            f"(preceding mistake sim={sim:.2f})"
                        )

        # Strategy A2: repeated paragraph/block "bad take → 剪掉 → re-say"
        if best_start is None:
            block_start, block_sim = _find_repeated_block_start(i, segments, keywords)
            if block_start is not None:
                best_start = block_start
                reason = (
                    f"Voice command '{matched_kw}' + repeated block detected "
                    f"(block sim={block_sim:.2f})"
                )

        # Strategy B: deep backtrack to bad-take block
        if best_start is None:
            best_start = _smart_backtrack_v3(cmd_start, i, segments, vad_data)
            reason = (
                f"Voice command '{matched_kw}' detected; smart backtrack "
                f"(-{cmd_start - best_start:.1f}s) + command removed"
            )

        proposals.append({
            "start": round(best_start, 3),
            "end": round(cmd_end, 3),
            "type": "voice_command",
            "reason": reason,
            "source_text": text,
        })

    return proposals


def find_corrections(segments: list[dict], similarity_threshold: float = 0.75) -> list[dict]:
    """Detect adjacent 'say wrong → immediately rephrase' patterns."""
    proposals = []
    for i in range(len(segments) - 1):
        s1 = segments[i]
        s2 = segments[i + 1]
        t1 = s1["text"].strip()
        t2 = s2["text"].strip()

        if not t1 or not t2:
            continue

        len_ratio = min(len(t1), len(t2)) / max(len(t1), len(t2)) if max(len(t1), len(t2)) > 0 else 0
        if len_ratio < 0.5:
            continue

        sim = SequenceMatcher(None, t1, t2).ratio()
        if sim >= similarity_threshold:
            filler_count_1 = len(re.findall(r"[嗯啊那个这个].{0,2}", t1))
            filler_count_2 = len(re.findall(r"[嗯啊那个这个].{0,2}", t2))

            if len(t2) <= len(t1) or filler_count_2 < filler_count_1:
                proposals.append({
                    "start": round(s1["start"], 3),
                    "end": round(s1["end"], 3),
                    "type": "correction",
                    "reason": f"Probable mistake (sim={sim:.2f}, corrected in next segment)",
                    "source_text": t1,
                    "corrected_text": t2,
                    "similarity": round(sim, 3),
                })
    return proposals


def analyze(
    transcript_json: str,
    vad_json: str | None,
    output_dir: str = "output",
) -> list[dict]:
    transcript = load_json(transcript_json)
    segments = transcript.get("segments", [])
    print(f"[analyze] Loaded {len(segments)} segments", file=sys.stderr)

    vad_data = load_json(vad_json) if vad_json and Path(vad_json).exists() else None

    cmd_props = find_voice_commands(segments, vad_data, similarity_threshold=0.75)
    print(f"[analyze] Found {len(cmd_props)} voice commands", file=sys.stderr)

    corr_props = find_corrections(segments)
    print(f"[analyze] Found {len(corr_props)} correction patterns", file=sys.stderr)

    all_props = cmd_props + corr_props
    all_props.sort(key=lambda x: x["start"])

    # Merge overlapping
    merged = []
    for p in all_props:
        if merged:
            last = merged[-1]
            overlap = min(p["end"], last["end"]) - max(p["start"], last["start"])
            if overlap > 0.3:
                last["end"] = max(last["end"], p["end"])
                last["reason"] += f" | also: {p['reason']}"
                continue
        merged.append(dict(p))

    print(f"[analyze] Total unique command proposals: {len(merged)}", file=sys.stderr)

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd_path = out_dir / "command_proposals.json"
    cmd_path.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[analyze] Saved: {cmd_path}", file=sys.stderr)

    return merged


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Analyze transcript for voice commands")
    parser.add_argument("transcript_json", help="Transcript JSON")
    parser.add_argument("--vad-json", help="VAD JSON for boundary hints")
    parser.add_argument("--output-dir", default="output", help="Output directory")
    args = parser.parse_args()

    merged = analyze(args.transcript_json, args.vad_json, args.output_dir)
    print(json.dumps(merged, indent=2, ensure_ascii=False))
