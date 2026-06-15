---
name: video-rough-cut-v2
description: >-
  OBS 录屏口播粗剪 v2。采用 Silero VAD 先验驱动的工作流：
  1) VAD 提取纯语音段 → 2) Whisper 仅在语音段上转录（避免音乐/静音幻觉）→
  3) 识别填充词（嗯、啊、那个等）→ 4) 检测"剪掉"语音指令并智能回溯 →
  5) 合并静音+填充词+指令剪辑点 → 6) FFmpeg 执行剪辑并自动重映射时间轴 →
  7) 可选 MoviePy 片头。输出与下游字幕/卡片 skill 完全兼容。
  触发词：粗剪v2、新粗剪、视频剪辑v2、rough cut v2、cut my video v2。
---

# /video-rough-cut-v2 — VAD 先验驱动的口播粗剪

兼容性：需要 FFmpeg、Python 3.10+。依赖包：torch, faster-whisper, numpy。MoviePy 为可选；未安装时用 FFmpeg concat 替代片头拼接。Windows/macOS/Linux 均支持。

本 skill 是对原有 video-rough-cut-skill 的重构，核心改进：

| 维度 | 旧 skill | v2 (本 skill) |
|------|---------|---------------|
| VAD 角色 | 仅检测长静音，作为信号之一 | **先验驱动**：先切出全部语音段，再交给 Whisper |
| Whisper 输入 | 完整音频（含音乐/静音） | **仅语音段拼接后的音频**（杜绝音乐幻觉） |
| 填充词 | 仅在做 correction 时顺带检测 | **独立检测阶段**，词级时间戳精确切除 |
| "剪掉"回溯 | 纯文本启发式 | **VAD 边界辅助**，更精确找到坏镜头起点 |
| 片头 | 不支持 | **支持 MoviePy / FFmpeg 片头拼接** |
| 下游兼容 | ✅ | ✅ 完全一致 |

## Trigger

用户说以下任意内容时触发：

```
/video-rough-cut-v2 帮我粗剪一下这个视频
粗剪v2
用新粗剪流程处理这个录屏
去掉停顿、口误和填充词
rough cut v2
```

## Workflow

### Step 1: 环境检查

运行前检查：
- `ffmpeg -version` 是否可用
- Python 依赖：`torch`, `faster-whisper`, `numpy`
- 如未安装，提示用户运行：
  ```bash
  pip install torch faster-whisper numpy
  ```
- 如需 MoviePy 高级片头功能：
  ```bash
  pip install moviepy
  ```

### Step 2: 创建输出目录 + 提取音频

```bash
mkdir -p output/<stem>
python scripts/extract_audio.py <video.mp4> -o output/<stem>/audio.wav
```

输出 16kHz 单声道 WAV。

### Step 3: Silero VAD 检测

```bash
python scripts/vad_detect.py output/<stem>/audio.wav --min-silence 1.5 -o output/<stem>/vad.json
```

**与旧 skill 的关键区别**：VAD 不只输出静音段，还输出**全部语音段**（`speech_segments`）。这些语音段将用于下一步的"分段转录"。

VAD 阈值默认 0.5，对背景音乐和底噪的鲁棒性优于 FFmpeg `silencedetect`。

### Step 4: Whisper 仅在语音段上转录

```bash
python scripts/transcribe_segments.py output/<stem>/audio.wav output/<stem>/vad.json \
  --model small --output-dir output/<stem>
```

**核心创新**：
1. 读取 VAD 的 `speech_segments`
2. 将各语音段从原始 WAV 中切出，用 50ms 静音拼接成临时音频
3. 对临时音频运行 Whisper
4. 将时间戳**精确映射回原始时间轴**

这样做的好处：
- 背景音乐段落不会被 Whisper"幻觉"出歌词/文字
- 长静音不会被转录成重复的标点或乱码
- 整体转录更准确， especially for 口播视频

输出：
- `output/<stem>/transcript.json` — 完整转录（原始时间轴）
- `output/<stem>/script.md` — 带时间戳文案脚本

### Step 5: 填充词检测

```bash
python scripts/detect_fillers.py output/<stem>/transcript.json -o output/<stem>/filler_proposals.json
```

基于**词级时间戳**检测以下填充词：

| 中文填充词 | 英文填充词 |
|-----------|-----------|
| 嗯、啊、呃、唉、哦 | um, uh |
| 那个、这个、就是、然后 | like, you know |
| 对吧、是不是、那个什么 | so, well, actually |
| 我的意思是、怎么说呢 | basically, literally |

策略：
- 连续填充词聚合成"块"（block）
- 小于 0.3s 的孤立填充词不过度剪辑（避免误伤正常语气词）
- 每个 block 生成精确的 `{start, end}` 剪辑点

### Step 6: 语音指令分析（"剪掉"处理）

```bash
python scripts/analyze_commands.py output/<stem>/transcript.json \
  --vad-json output/<stem>/vad.json --output-dir output/<stem>
```

检测指令关键词：`剪掉`、`删掉`、`cut`、`delete`、`重来`、`重新来`。

**"剪掉"回溯逻辑 v3**（改进点）：

当用户没有说"过去 X 秒"时，系统需要判断**从哪开始剪**。v3 采用三层策略：

1. **Correction 优先**：检测"说错(A) → 剪掉 → 重说(B)"模式（A/B 相似度 >0.75），直接从 A 的开头剪。
2. **VAD 边界辅助回溯**：
   - 从"剪掉"往前遍历 transcript segments
   - 遇到 >2s 间隔、restart marker（"ok"/"那下面"/"首先"）或回溯达 15s 时停止
   - **新增**：同时查询 VAD 的 `speech_segments`，找到"剪掉"之前上一个**独立语音段的起始点**
   - 如果 VAD 起点比文本回溯点更早且在 20s 内，优先采用 VAD 起点（更精确，能切到真正的停顿处）
3. **保底**：取前一个 segment 的 start

**为什么用 VAD 辅助？**
- 文本 segment 的边界由 Whisper 决定，可能不准确
- VAD 的语音/静音边界是音频级别的，能更精确地定位"用户从哪句话开始卡壳"

输出：`output/<stem>/command_proposals.json`

### Step 7: 合并提案并生成报告

```bash
python scripts/main.py <video.mp4> --output-dir output
# （默认在报告生成后暂停，等待用户确认）
```

自动合并三类剪辑点：
- **VAD 长静音**（>1s）
- **填充词 blocks**
- **语音指令 cuts**

重叠的提案会自动合并（取并集）。

报告分层：
- **高置信度**：长静音 / 明确语音指令
- **中置信度**：填充词（默认删除，可快速检查）
- **低置信度**：correction 模式（建议审阅）

### Step 8: 执行剪辑（用户确认后）

**自动模式**（agent 可直接使用）：
```bash
python scripts/main.py <video.mp4> --output-dir output --auto
```

**手动模式**：
```bash
python scripts/cut_and_remap.py <video.mp4> \
  --proposals output/<stem>/vad_proposals.json \
             output/<stem>/filler_proposals.json \
             output/<stem>/command_proposals.json \
  --output-dir output/<stem> \
  --transcript output/<stem>/transcript.json
```

剪辑时：
1. FFmpeg `filter_complex` 一次性拼接所有保留段（最快、无损画质）
2. 自动读取原始 `transcript.json`，根据剪辑点重映射时间轴
3. 输出 `transcript_cut.json` + `script_cut.md`

#### 可选：添加片头

```bash
python scripts/main.py <video.mp4> --auto --intro-clip path/to/intro.mp4
```

- 如果安装了 **MoviePy**，可用其做更复杂的片头（文字动画、渐入等）
- 如果未安装 MoviePy，自动回退到 **FFmpeg concat**（直接拼接，不转码）

### Step 9: 清理中间文件

```bash
rm -f output/<stem>/audio.wav output/<stem>/vad.json
# proposals.json 保留，供下游 skill 做二次映射或手动调整
```

## Output Files

每个视频在 `output/<stem>/` 下生成独立文件夹：

| 文件 | 说明 | 下游可用性 |
|------|------|-----------|
| `video.mp4` | 剪辑后的视频成片 | — |
| `script_cut.md` | **粗剪后时间轴的文案脚本** ⭐ | ✅ 字幕、图文 Skill **首选** |
| `transcript_cut.json` | 粗剪后时间轴的完整转录 | ✅ 字幕、图文 Skill **首选** |
| `script.md` | 原始时间轴文案脚本（粗剪前） | ⚠️ Fallback |
| `transcript.json` | 原始时间轴完整转录（粗剪前） | ⚠️ Fallback |
| `proposals.json` | 合并后的结构化剪辑点 | ✅ 供字幕 Skill 做二次映射 |
| `report.md` | 剪辑建议报告 | — |
| `vad.json` | VAD 语音段+静音段（中间产物） | — |
| `filler_proposals.json` | 填充词剪辑点（中间产物） | — |
| `command_proposals.json` | 语音指令剪辑点（中间产物） | — |

> **A/V 同步防护**：剪辑完成后会自动检测音视频时间戳对齐。如果发现视频流起始时间戳与音频流不一致（>10ms），会自动触发 FFmpeg 重编码修复，确保导入剪映/Premiere 时不会出现无声或时长缩短的问题。

> **给下游 Skill 的建议**：优先读取 `script_cut.md` / `transcript_cut.json`。如果找不到，再回退到 `script.md`，但需要用户额外提供 `proposals.json` 做时间轴映射。

## Parameters

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--model` | `small` | Whisper 模型：tiny/base/small/medium |
| `--min-silence` | `1.5` | 最小静音阈值（秒） |
| `--language` | `zh` | Whisper 语言代码 |
| `--auto` | `false` | 是否自动执行剪辑（跳过人工审阅） |
| `--intro-clip` | `None` | 片头视频路径 |

## Troubleshooting

| 问题 | 解决方案 |
|------|---------|
| torch 安装失败 | 改用 CPU 版：`pip install torch --index-url https://download.pytorch.org/whl/cpu` |
| Silero VAD 下载失败 | 检查网络，或手动下载模型放到 torch hub 缓存目录 |
| faster-whisper 太慢 | 改用 `tiny` 或 `base` 模型 |
| 填充词误判太多 | 在 `detect_fillers.py` 中调高 `min_block_duration` |
| 正常语气词被误剪 | 将 `嗯`、`啊` 等从 `FILLER_WORDS` 中移除 |
| "剪掉"没识别到 | 检查 `transcript.json` 中该词是否被 Whisper 正确识别 |
| 时间轴映射后字幕不对齐 | 确保下游 skill 读取的是 `script_cut.md` 而非 `script.md` |

## 与下游 Skill 的衔接

本 skill 的输出格式与旧 skill **完全一致**，下游 skill 无需任何修改即可对接：

```
video-rough-cut-v2
     │
     ├──► video-subtitle-skill ──► <stem>-subtitled.mp4
     │      （读取 script_cut.md / transcript_cut.json）
     │
     ├──► ying-packaging-composer ──► playbook.md + layer_plan.json
     │      （优先读取 transcript_cut.json / script_cut.md，使用粗剪后时间轴）
     │
     ├──► video-glass-cards ──► glass-cards/final.mp4
     │      （读取 script_cut.md → segments.json → cards_design.json）
     │
     ├──► video-to-article-skill ──► article.md + screenshots
     │      （读取 script_cut.md，使用 video.mp4 截关键帧）
     │
     └──► thumbnail-prompt-skill ──► thumbnail-prompt.md
            （读取 script.md / script_cut.md）
```

**关键约定**：
1. 字幕 skill 若使用原始时间轴文件，需提供 `--proposals proposals.json` 进行二次映射
2. 公众号图文截取关键帧时，**务必使用** `video.mp4`（干净版本），不要用带字幕或卡片的版本
3. Composer 做横屏包装规划时，必须使用 `transcript_cut.json` / `script_cut.md` 和 `video.mp4`，确保所有 Layer 对齐粗剪后时间轴
4. Glass Cards 的输入视频建议指向 `<stem>-subtitled.mp4`，实现字幕+卡片叠加

## Ying Silence-Cut Contract

Ying Layer skills do not cut silence. For raw OBS recordings, run this skill first:

```bash
python .agents/skills/video-rough-cut-v2/scripts/main.py <video> --auto --min-silence 1.5
```

VAD silence longer than `1.5s` enters `vad_proposals.json`, is merged into final `proposals.json`, and `--auto` renders the clean `video.mp4` plus remapped `transcript_cut.json` and `script_cut.md`. Ying Composer, subtitles, Storyboard, QA, and Export should consume that cut timeline.
