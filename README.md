# video-rough-cut

OBS 横屏口播视频粗剪工具。它用 Silero VAD 先找出真实语音段，再只把语音段交给 faster-whisper 转录，最后合并长静音、填充词和口头剪辑指令，生成干净版视频和重映射后的字幕时间轴。

这个仓库当前上传的是 `video-rough-cut-v2`，适合放在 MaV/Ying 横屏长视频工作流前面，用来清理 OBS 原始录屏。

## 核心能力

- VAD 先验驱动：先识别语音段，再转录，减少背景音乐和长静音导致的 Whisper 幻觉。
- 长静音剪除：默认剪掉超过 `1.5s` 的静音。
- 填充词检测：识别 `嗯`、`啊`、`那个`、`就是`、`um`、`uh` 等口播填充词。
- 语音指令剪辑：识别 `剪掉`、`删掉`、`重来`、`cut`、`delete` 等指令，并结合 VAD 边界回溯。
- 时间轴重映射：输出 `transcript_cut.json` 和 `script_cut.md`，下游字幕、图文、包装层可直接读取。
- 可选片头拼接：支持 `--intro-clip`，未安装 MoviePy 时使用 FFmpeg concat 兜底。

## 环境要求

- Python 3.10+
- FFmpeg 和 FFprobe
- Python 依赖：

```bash
pip install -r requirements.txt
```

如果 `torch` 安装失败，可改用 CPU 版本：

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install faster-whisper numpy
```

确认 FFmpeg 可用：

```bash
ffmpeg -version
ffprobe -version
```

## 快速开始

自动分析并直接剪辑：

```bash
python scripts/main.py path/to/input.mp4 --auto --min-silence 1.5
```

指定输出目录和 Whisper 模型：

```bash
python scripts/main.py path/to/input.mp4 \
  --output-dir output \
  --model small \
  --language zh \
  --auto
```

生成报告但先不剪辑：

```bash
python scripts/main.py path/to/input.mp4 --min-silence 1.5
```

确认 `output/<video-stem>/report.md` 后，再手动应用剪辑：

```bash
python scripts/cut_and_remap.py path/to/input.mp4 \
  --proposals output/<video-stem>/vad_proposals.json \
              output/<video-stem>/filler_proposals.json \
              output/<video-stem>/command_proposals.json \
  --output-dir output/<video-stem> \
  --transcript output/<video-stem>/transcript.json
```

添加片头：

```bash
python scripts/main.py path/to/input.mp4 --auto --intro-clip path/to/intro.mp4
```

## 输出文件

默认输出到 `output/<video-stem>/`：

| 文件 | 说明 |
| --- | --- |
| `video.mp4` | 粗剪后的干净视频 |
| `transcript_cut.json` | 粗剪后时间轴的完整转录 |
| `script_cut.md` | 粗剪后时间轴的文案脚本，下游首选 |
| `transcript.json` | 原始时间轴转录 |
| `script.md` | 原始时间轴文案脚本 |
| `proposals.json` | 合并后的剪辑点 |
| `report.md` | 剪辑建议报告 |
| `vad.json` | VAD 语音段和静音段 |
| `vad_proposals.json` | 长静音剪辑建议 |
| `filler_proposals.json` | 填充词剪辑建议 |
| `command_proposals.json` | 语音指令剪辑建议 |

下游工作流应该优先读取 `script_cut.md` 和 `transcript_cut.json`。如果不存在，才回退到 `script.md` 和 `transcript.json`。

## 参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--output-dir` | `output` | 输出根目录 |
| `--model` | `small` | faster-whisper 模型，可用 `tiny`、`base`、`small`、`medium` |
| `--min-silence` | `1.5` | 最小静音阈值，单位秒 |
| `--language` | `zh` | Whisper 语言代码 |
| `--auto` | 关闭 | 跳过人工审阅，直接执行剪辑 |
| `--intro-clip` | 无 | 可选片头视频路径 |

## 工作流

```text
input.mp4
  -> extract_audio.py
  -> vad_detect.py
  -> transcribe_segments.py
  -> detect_fillers.py
  -> analyze_commands.py
  -> cut_and_remap.py
  -> output/<video-stem>/video.mp4
```

## 与 Ying 横屏包装衔接

原始 OBS 录屏建议先执行：

```bash
python scripts/main.py path/to/obs-recording.mp4 --auto --min-silence 1.5
```

然后把 `output/<video-stem>/video.mp4`、`transcript_cut.json`、`script_cut.md` 交给 Ying Composer、字幕层、Storyboard、QA 和最终导出。

## Codex Skill

`SKILL.md` 保留了 Codex/Agent 使用的完整 skill 说明。如果要安装到本地 agent workspace，可将整个目录复制到：

```text
.agents/skills/video-rough-cut-v2/
```

## Troubleshooting

| 问题 | 处理方式 |
| --- | --- |
| `FFmpeg not found` | 安装 FFmpeg，并确认 `ffmpeg -version` 可运行 |
| `torch not installed` | 执行 `pip install torch`，或安装 CPU 版 torch |
| `faster-whisper not installed` | 执行 `pip install faster-whisper` |
| Silero VAD 首次运行很慢 | 首次会通过 torch hub 下载模型，后续会走本地缓存 |
| 转录太慢 | 把 `--model small` 改为 `--model base` 或 `--model tiny` |
| 字幕时间轴不对 | 确认下游读取的是 `script_cut.md` / `transcript_cut.json` |
