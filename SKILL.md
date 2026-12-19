---
name: video-transcript
description: 从视频链接、本地音视频或播客提取字幕、转写逐字稿、总结内容并生成可核对的 Markdown。适用于“这个视频讲了什么”“把录音转成文字”等请求，支持 B 站、YouTube、小宇宙、抖音、小红书、阿里云百炼和本地 faster-whisper，也可整理图文笔记。
---

# 视频与音频转写

在技能目录运行命令，输入文件和输出目录使用绝对路径。安装与排错见 [README](README.md)。

## 1. 选择输入和识别方式

- 链接先探测。查看 `has_subtitles`、`chosen`、`duration` 和 `asr_plan`。本地文件直接识别。图文链接走下方图文流程。
- 默认优先字幕。字幕不可用时，按用户指定的引擎识别。未指定时，私密录音优先本地，普通公开视频可用已配置的阿里云。没有密钥时检查本地模型。
- 用户要求本地处理时始终传 `--asr local`，失败时不要改用云端。完全离线还需本地文件和 `--offline`。仅在明确要求重听、字幕有误或限时试跑时加 `--force-asr`。
- 长视频或需要云端识别时，说明范围和处理方式。只使用获授权的登录态，避免在回复中暴露密钥、Cookie 和签名链接。

```bash
python scripts/video_transcript.py "<来源>" --probe --asr local
python scripts/video_transcript.py "<来源>" --asr local --out "<输出目录>"
python scripts/video_transcript.py "<来源>" --asr aliyun --out "<输出目录>"
```

选择其中一条转写命令。以最后一行 JSON 的 `ok`、`transcript`、`meta` 和 `method` 为准。失败时区分来源访问、音轨下载和模型错误，说明已完成范围。

## 2. 按需求交付

仅要文字稿时直接给文本文件。仅要总结时基于全文回答。需要完整笔记时，先写标题、来源、时长、识别方式和覆盖范围，再写一句话结论、关键论据和内容脉络。优先采用真实章节，缺少时间依据时不要编造时间戳。专名存疑时标注，保留原文。

用脚本生成原文段落，追加到摘要之后，再校验整个文件。

```bash
python scripts/render_original.py "<目录>/transcript.txt" --meta "<目录>/meta.json" --out "<目录>/original.md"
python scripts/render_original.py "<目录>/transcript.txt" --verify "<目录>/笔记.md"
```

确认校验通过，抽查首尾、重复段落和遗漏。试跑只总结已处理部分。回复给出结论、文件链接和识别局限。

## 小宇宙播客

1. 使用单集链接 `https://www.xiaoyuzhoufm.com/episode/<单集ID>`。去掉分享参数，先用 `--probe` 查看标题和时长。不要把节目简介或时间轴当成逐字稿。
2. 按上文选择引擎。公开免费单集优先下载页面提供的音频，无需登录。用户需要音频时加 `--keep-media`，从本次输出的 `_work` 子目录定位 `media.m4a`。仅试跑可加 `--max-seconds 30`，仍会下载整期。
3. 对照 `meta.json` 核实节目名、单集标题和时长。完整转写前后核对音频长度，避免将试听片段当成全集。没有说话人标签时不要猜测发言人。受限单集使用用户有权提供的本地文件。

## 图文笔记

```bash
python scripts/browser_fetch.py note "<链接>" --out "<输出目录>"
```

按原顺序核对图片和正文。需要时逐张 OCR，标明图片序号和模糊处，区分作者正文、图片文字和总结。
