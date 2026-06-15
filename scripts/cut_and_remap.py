#!/usr/bin/env python3
"""
Merge all proposals (VAD silence + fillers + voice commands),
cut video with FFmpeg, remap transcript to cut timeline.
Optionally prepend an intro clip.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path


def load_json(path: str) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def merge_all_proposals(proposal_files: list[str]) -> list[dict]:
    """Load and merge proposals from multiple JSON files."""
    all_proposals = []
    for f in proposal_files:
        p = Path(f)
        if p.exists():
            all_proposals.extend(load_json(f))

    all_proposals.sort(key=lambda x: x["start"])

    merged = []
    for p in all_proposals:
        if merged:
            last = merged[-1]
            overlap = min(p["end"], last["end"]) - max(p["start"], last["start"])
            if overlap > 0.3:
                last["end"] = max(last["end"], p["end"])
                last["reason"] += f" | also: {p['reason']}"
                if "type" in p and p["type"] not in last.get("type", ""):
                    last["type"] = f"{last['type']}+{p['type']}"
                continue
        merged.append(dict(p))

    return merged


def build_keep_intervals(proposals: list[dict], total_duration: float) -> list[tuple[float, float]]:
    proposals = sorted(proposals, key=lambda x: x["start"])
    keeps = []
    cursor = 0.0
    for p in proposals:
        cut_start = p["start"]
        cut_end = p["end"]
        if cut_start > cursor:
            keeps.append((cursor, cut_start))
        cursor = max(cursor, cut_end)
    if cursor < total_duration:
        keeps.append((cursor, total_duration))
    return keeps


def remap_time(t: float, keep_intervals: list[tuple[float, float]]) -> float | None:
    kept_before = 0.0
    for start, end in keep_intervals:
        if t < start:
            return None
        if start <= t <= end:
            return kept_before + (t - start)
        kept_before += (end - start)
    return None


def calc_cut_duration(keep_intervals: list[tuple[float, float]]) -> float:
    return sum(end - start for start, end in keep_intervals)


def remap_segments(segments: list[dict], proposals: list[dict], total_duration: float) -> tuple[list[dict], float]:
    keep_intervals = build_keep_intervals(proposals, total_duration)
    cut_duration = calc_cut_duration(keep_intervals)
    remapped = []
    for seg in segments:
        new_start = remap_time(seg["start"], keep_intervals)
        new_end = remap_time(seg["end"], keep_intervals)
        if new_start is None or new_end is None or new_end <= new_start:
            continue
        remapped.append({
            **seg,
            "orig_start": seg["start"],
            "orig_end": seg["end"],
            "start": new_start,
            "end": new_end,
        })
    return remapped, cut_duration


def _fmt_time(seconds: float) -> str:
    m = int(seconds // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 100)
    return f"{m:02d}:{s:02d}.{ms:02d}"


def build_script_cut_md(data: dict) -> str:
    lines = [
        "# 视频文案脚本（粗剪后时间轴）",
        "",
        f"> 语言: {data.get('language', 'unknown')} | 粗剪后时长: {data.get('duration', 0)}s",
        "> ⚠️ 此文件时间轴已映射到粗剪后的视频，可直接用于字幕/图文生成。",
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


def build_report(merged: list[dict]) -> str:
    high_types = ("pause", "voice_command")
    mid_types = ("filler",)
    low_types = ("correction",)

    high = [p for p in merged if any(t in p.get("type", "") for t in high_types)]
    mid = [p for p in merged if any(t in p.get("type", "") for t in mid_types)]
    low = [p for p in merged if any(t in p.get("type", "") for t in low_types)]
    classified = set(id(p) for p in high + mid + low)
    low += [p for p in merged if id(p) not in classified]

    lines = [
        "# 剪辑建议报告",
        "",
        f"共 **{len(merged)}** 个剪辑点：",
        f"- **{len(high)}** 个高置信度（长静音 / 明确语音指令）",
    ]
    if mid:
        lines.append(f"- **{len(mid)}** 个中置信度（填充词），建议快速检查")
    if low:
        lines.append(f"- **{len(low)}** 个建议审阅")
    if not mid and not low:
        lines.append("- 无需要审阅的条目，可直接执行剪辑")

    lines.extend(["", "> 所有剪辑点已写入 `proposals.json`。"])

    if mid:
        lines.extend(["", "## 中置信度条目（默认删除，可快速检查）", "",
            "| # | 起始 | 结束 | 类型 | 原因 | 建议操作 |",
            "|---|---|------|------|------|----------|"])
        for idx, p in enumerate(mid, 1):
            lines.append(f"| {idx} | `{_fmt_time(p['start'])}` | `{_fmt_time(p['end'])}` | {p.get('type','')} | {p.get('reason','')} | 默认删除 |")

    if low:
        lines.extend(["", "## 低置信度条目（建议审阅）", "",
            "| # | 起始 | 结束 | 类型 | 原因 | 建议操作 |",
            "|---|---|------|------|------|----------|"])
        for idx, p in enumerate(low, 1):
            lines.append(f"| {idx} | `{_fmt_time(p['start'])}` | `{_fmt_time(p['end'])}` | {p.get('type','')} | {p.get('reason','')} | 检查并删除 |")

    lines.extend(["", "## 操作说明", "",
        "1. 查看上方表格中的审阅项（如有）。",
        "2. 确认无误后直接执行剪辑。",
        "3. 如需跳过某个点，从 `proposals.json` 中删除对应条目后重新运行。", ""])
    return "\n".join(lines)


def cut_video(
    video_path: str,
    proposals: list[dict],
    output_path: str,
) -> str:
    video = Path(video_path)
    if not video.exists():
        raise FileNotFoundError(video_path)

    duration_cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video.as_posix(),
    ]
    result = subprocess.run(duration_cmd, capture_output=True, text=True, check=True)
    total_duration = float(result.stdout.strip())
    print(f"[cut_video] Video duration: {total_duration:.2f}s", file=sys.stderr)

    keep_intervals = build_keep_intervals(proposals, total_duration)
    if not keep_intervals:
        print("[cut_video] WARNING: Nothing to keep!", file=sys.stderr)
        return ""

    print(f"[cut_video] Keeping {len(keep_intervals)} segments, deleting {len(proposals)} regions", file=sys.stderr)

    v_trims = []
    a_trims = []
    for i, (s, e) in enumerate(keep_intervals):
        v_trims.append(f"[0:v]trim=start={s}:end={e},setpts=PTS-STARTPTS[v{i}]")
        a_trims.append(f"[0:a]atrim=start={s}:end={e},asetpts=PTS-STARTPTS[a{i}]")

    concat_inputs = "".join(f"[v{i}][a{i}]" for i in range(len(keep_intervals)))
    concat = f"{concat_inputs}concat=n={len(keep_intervals)}:v=1:a=1[outv][outa]"
    filter_complex = ";".join(v_trims + a_trims + [concat])

    cmd = [
        "ffmpeg", "-y",
        "-fflags", "+genpts",
        "-i", video.as_posix(),
        "-filter_complex", filter_complex,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-async", "1",
        output_path,
    ]

    print(f"[cut_video] Running FFmpeg...", file=sys.stderr)
    subprocess.run(cmd, check=True, capture_output=True)
    print(f"[cut_video] Saved: {output_path}", file=sys.stderr)
    return output_path


def ensure_av_sync(video_path: str, threshold_ms: float = 10.0) -> bool:
    """Check and fix A/V timestamp misalignment. Returns True if fixed."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "stream=start_time",
        "-of", "json",
        video_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return False

    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    if len(streams) < 2:
        return False

    try:
        v_start = float(streams[0].get("start_time", 0))
        a_start = float(streams[1].get("start_time", 0))
    except (ValueError, TypeError):
        return False

    diff_ms = abs(v_start - a_start) * 1000
    if diff_ms <= threshold_ms:
        return False

    print(
        f"[ensure_av_sync] Detected misalignment: video={v_start:.4f}s, "
        f"audio={a_start:.4f}s, diff={diff_ms:.1f}ms. Fixing...",
        file=sys.stderr,
    )
    temp_path = video_path + ".syncfix.tmp.mp4"
    fix_cmd = [
        "ffmpeg", "-y",
        "-i", video_path,
        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-fflags", "+genpts",
        "-fps_mode", "cfr",
        "-async", "1",
        temp_path,
    ]
    subprocess.run(fix_cmd, check=True, capture_output=True)
    Path(temp_path).replace(video_path)
    print(f"[ensure_av_sync] Fixed: {video_path}", file=sys.stderr)
    return True


def prepend_intro_ffmpeg(main_video: str, intro_video: str, output_path: str) -> str:
    """Prepend intro clip using FFmpeg concat demuxer (no re-encode)."""
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        f.write(f"file '{Path(intro_video).resolve().as_posix()}'\n")
        f.write(f"file '{Path(main_video).resolve().as_posix()}'\n")
        concat_list = f.name

    try:
        cmd = [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-fflags", "+genpts",
            "-i", concat_list,
            "-c", "copy",
            output_path,
        ]
        print(f"[cut_video] Prepending intro with FFmpeg concat...", file=sys.stderr)
        subprocess.run(cmd, check=True, capture_output=True)
        print(f"[cut_video] Saved with intro: {output_path}", file=sys.stderr)
        ensure_av_sync(output_path)
        return output_path
    finally:
        Path(concat_list).unlink(missing_ok=True)


def process(
    video_path: str,
    proposal_files: list[str],
    output_dir: str,
    transcript_json: str | None = None,
    intro_clip: str | None = None,
) -> dict:
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Merge proposals
    merged = merge_all_proposals(proposal_files)
    proposals_path = out_dir / "proposals.json"
    proposals_path.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[cut_and_remap] Merged proposals saved: {proposals_path}", file=sys.stderr)

    # Report
    report_path = out_dir / "report.md"
    report_path.write_text(build_report(merged), encoding="utf-8")
    print(f"[cut_and_remap] Report saved: {report_path}", file=sys.stderr)

    # Cut video (or copy if no proposals)
    temp_video = out_dir / "_temp_cut.mp4"
    if not merged:
        print("[cut_and_remap] No proposals to cut. Copying video as-is.", file=sys.stderr)
        import shutil
        shutil.copy(video_path, temp_video)
    else:
        cut_video(video_path, merged, str(temp_video))

    # Optional intro
    out_video = out_dir / "video.mp4"
    if intro_clip and Path(intro_clip).exists():
        prepend_intro_ffmpeg(str(temp_video), intro_clip, str(out_video))
        temp_video.unlink(missing_ok=True)
    else:
        temp_video.replace(out_video)

    # Ensure A/V sync on final output
    ensure_av_sync(str(out_video))

    # Remap transcript if provided
    if transcript_json and Path(transcript_json).exists():
        print(f"[cut_and_remap] Remapping transcript: {transcript_json}", file=sys.stderr)
        with open(transcript_json, "r", encoding="utf-8") as f:
            orig_data = json.load(f)

        # Get original duration from video
        duration_cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            video_path,
        ]
        result = subprocess.run(duration_cmd, capture_output=True, text=True, check=True)
        total_duration = float(result.stdout.strip())

        orig_segments = orig_data.get("segments", [])
        remapped, cut_duration = remap_segments(orig_segments, merged, total_duration)

        if remapped:
            cut_data = {
                **orig_data,
                "duration": round(cut_duration, 2),
                "segments": remapped,
                "full_text": " ".join(seg.get("text", "").strip() for seg in remapped if seg.get("text", "").strip()),
            }
            cut_json_path = out_dir / "transcript_cut.json"
            cut_json_path.write_text(json.dumps(cut_data, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"[cut_and_remap] Saved: {cut_json_path}", file=sys.stderr)

            cut_md_path = out_dir / "script_cut.md"
            cut_md_path.write_text(build_script_cut_md(cut_data), encoding="utf-8")
            print(f"[cut_and_remap] Saved: {cut_md_path}", file=sys.stderr)
        else:
            print("[cut_and_remap] WARNING: No segments remain after remapping.", file=sys.stderr)

    return {"proposals": merged, "output_video": str(out_dir / "video.mp4")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Cut video and remap transcript")
    parser.add_argument("video", help="Input video file")
    parser.add_argument("--proposals", nargs="+", required=True, help="Proposal JSON files")
    parser.add_argument("--output-dir", required=True, help="Output directory")
    parser.add_argument("--transcript", help="Original transcript JSON for remapping")
    parser.add_argument("--intro-clip", help="Optional intro video to prepend")
    args = parser.parse_args()

    process(args.video, args.proposals, args.output_dir, args.transcript, args.intro_clip)
