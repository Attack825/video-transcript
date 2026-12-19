# video-transcript

把链接或本地音视频转成 UTF-8 文字稿。命令行输出原文和元数据，支持该技能的助手可进一步整理摘要与 Markdown 笔记。

| 场景 | 选项 | 数据去向 |
| --- | --- | --- |
| 在线视频有字幕 | 默认优先使用 | 从平台读取字幕 |
| 阿里云百炼 | `--asr aliyun`（默认） | 无字幕或字幕提取失败时上传音频分片，可能计费 |
| 本地识别 | `--asr local` | faster-whisper 在本机推理，首次可能下载模型 |
| 完全离线 | `--asr local --offline` | 仅接受本地文件和已缓存模型或模型目录 |

## 安装

建议 Python 3.11 或 3.12。将仓库克隆到助手的技能目录即可作为技能使用，也可以在任意目录独立运行。已有同名目录时直接进入该目录。

```bash
git clone https://github.com/Attack825/video-transcript.git
cd video-transcript
python -m pip install -U yt-dlp
ffmpeg -version
ffprobe -version
```

确保 FFmpeg 和 ffprobe 在 PATH 中。Windows 可用 `winget install Gyan.FFmpeg`，macOS 可用 `brew install ffmpeg`。纯本地文件无需 yt-dlp。

### 本地识别

在运行脚本的同一个 Python 环境中安装依赖。默认使用 CPU 和 base 模型，中文长音频可尝试更大的模型。首次在线运行完成模型下载后，可使用第二条命令离线处理。

```bash
python -m pip install faster-whisper
python scripts/video_transcript.py "meeting.wav" --asr local --local-model base --langs zh --out output
python scripts/video_transcript.py "meeting.wav" --asr local --offline --out output
```

`--local-model` 也接受 CTranslate2 模型目录。已配置 GPU 运行库时可加 `--device cuda`。出现模型加载错误时检查当前 Python、缓存目录和设备。在线链接仍需联网访问平台。本地识别失败不会自动切换到云端。

### 阿里云百炼

通过环境变量 `DASHSCOPE_API_KEY` 或用户主目录下的 `.dashscope/api_key.txt` 单行文件配置密钥。请勿提交密钥。默认模型为 `qwen3-asr-flash`，可通过 `--model` 修改。仅在需要调用云端时读取密钥。

```bash
python scripts/video_transcript.py "https://www.bilibili.com/video/BV1LYxd6EEAH/" --probe
python scripts/video_transcript.py "https://www.bilibili.com/video/BV1LYxd6EEAH/" --asr aliyun --langs zh --force-asr --max-seconds 30 --out output/cloud
```

第二条仅识别前 30 秒，仍可能下载完整音轨。去掉 `--force-asr --max-seconds 30` 即可优先取字幕并处理全片。换为 `--asr local` 可在本机识别同一链接。

## 输出与校验

最后一行标准输出是 JSON。成功时按照 `dir` 找到以下文件，进度消息写入标准错误。

- `transcript.txt` 保存字幕或识别原文。
- `meta.json` 保存来源、标题、原始时长、章节和 `method`。试跑时原始时长仍指整段媒体。
- `_work/` 存放中间文件。用 `--keep-media` 保留音轨。不同引擎或试跑请使用不同输出目录，避免覆盖。

```bash
python scripts/render_original.py "<目录>/transcript.txt" --meta "<目录>/meta.json" --out "<目录>/original.md"
python scripts/render_original.py "<目录>/transcript.txt" --verify "<目录>/original.md"
```

校验只检查排版后的文字是否忠于文字稿。人名、数字和术语仍需对照音频核实。

## 常用选项与排错

- `--langs zh` 提示识别语言，混合语言可省略。云端默认每片 260 秒，遇到时长限制可减小 `--chunk`。
- `--probe` 仅探测。登录受限时可用 `--cookies-from-browser firefox` 或 `--cookies "<文件>"`。用 `python scripts/check_cookies.py "<文件>" --domain bilibili.com` 检查 Netscape 格式文件。
- 抖音和小红书的浏览器回退需本机 Chrome 和 `python -m pip install websocket-client`，会使用浏览器配置。可加 `--no-browser` 禁用。图文流程见 [SKILL.md](SKILL.md)。
- 完整参数见 `python scripts/video_transcript.py --help`。只处理有权访问的内容，妥善保管登录信息和转写结果。

## 小宇宙播客

支持公开免费单集。脚本移除分享参数，从页面读取节目名、标题、时长和公开音频链接。页面结构变化、缺少直链时会尝试 yt-dlp。付费或私密内容请使用有权处理的本地文件。

```bash
python scripts/video_transcript.py "https://www.xiaoyuzhoufm.com/episode/6ac77fd3e742e36efcbfdde6" --probe --asr local
python scripts/video_transcript.py "https://www.xiaoyuzhoufm.com/episode/6ac77fd3e742e36efcbfdde6" --asr local --langs zh --keep-media --max-seconds 30 --out output/xiaoyuzhou
```

第二条下载整期并在本机试转前 30 秒。完整转写请去掉 `--max-seconds 30`，另选输出目录。使用百炼时将 `--asr local` 改成 `--asr aliyun`，音频将分片上传并可能计费。保留的音频位于单集目录下的 `_work/<本次运行目录>/media.m4a`，可直接作为下一次转写的输入，避免重复下载。
