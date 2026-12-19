#!/usr/bin/env python3
"""取视频字幕：优先平台原生字幕，拿不到就用阿里云或本地 faster-whisper 转写。

用法:
    python video_transcript.py <url 或本地文件> [选项]

产出 <out>/<slug>/transcript.txt 与 meta.json，stdout 打印一行 JSON 结果。
依赖与可选组件见 README.md。
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import tempfile
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from pathlib import Path

PREF_LANGS = [
    "zh-Hans", "zh-CN", "zh", "zh-Hant", "zh-TW", "zh-HK",
    "en", "en-US", "en-GB", "ja", "ko", "yue",
]

CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
DEFAULT_API_BASE = "https://dashscope.aliyuncs.com/api/v1"
KEY_FILE = Path.home() / ".dashscope" / "api_key.txt"

# Windows 控制台默认 GBK，调用方通常按 UTF-8 读，统一成 UTF-8 免得中文变乱码。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


class Fail(Exception):
    """可预期的失败，直接给使用者看。"""


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def resolve_api_key(explicit: str = "") -> str:
    """按 参数 → 环境变量 → 密钥文件 找 key。

    GUI 启动的进程里，临时 export 的环境变量常常传不进子进程，所以密钥文件也算一等公民：
    把 key 写进文件，比每次 export 可靠。
    """
    if explicit.strip():
        return explicit.strip()
    env = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if env:
        return env
    candidates = []
    custom = os.getenv("DASHSCOPE_KEY_FILE", "").strip()
    if custom:
        candidates.append(Path(custom).expanduser())
    candidates.append(KEY_FILE)
    for path in candidates:
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace").strip()
                first = text.splitlines()[0].strip() if text else ""
                if first:
                    return first
        except OSError:
            continue
    raise Fail(
        "没有原生字幕，也没有找到 DashScope API Key，无法走阿里云 ASR。任选一种：\n"
        f"  1) 把 key 写进 {KEY_FILE}（单行即可）\n"
        "  2) 设置环境变量 DASHSCOPE_API_KEY 后重跑\n"
        "  3) 本次调用加 --api-key sk-xxx\n"
        "key 在百炼控制台获取：https://bailian.console.aliyun.com/"
    )


# --------------------------------------------------------------------------- #
# 外部命令
# --------------------------------------------------------------------------- #

def yt_dlp_cmd() -> list[str]:
    """yt-dlp 的调用前缀。pip 装的没有 .exe，所以优先 python -m yt_dlp。"""
    if shutil.which("yt-dlp"):
        return ["yt-dlp"]
    try:
        r = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--version"],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode == 0:
            return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    raise Fail(
        "找不到 yt-dlp。请先安装：\n"
        "  python -m pip install -U yt-dlp      # 或 winget install yt-dlp\n"
        "装完重跑本脚本。"
    )


def run(cmd: list[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return r


def ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise Fail("找不到 ffmpeg。请安装（winget install Gyan.FFmpeg / brew install ffmpeg）并确认在 PATH 里。")
    return exe


def ffprobe_duration(path: Path) -> float | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    r = run([exe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)], timeout=120)
    try:
        return float((r.stdout or "").strip())
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# 元信息 / 字幕探测
# --------------------------------------------------------------------------- #

def podcast_page(src: str) -> tuple[str, dict]:
    """Normalize shared Xiaoyuzhou links and supplement yt-dlp metadata."""
    if not src.startswith(("https://", "http://")):
        return src, {}
    url = urlsplit(src)
    match = re.fullmatch(r"/episode/([a-f0-9]{24})/?", url.path)
    if url.hostname not in ("www.xiaoyuzhoufm.com", "xiaoyuzhoufm.com") or not match:
        return src, {}
    eid = match[1]
    page = f"https://www.xiaoyuzhoufm.com/episode/{eid}"
    fields = {"id": eid, "webpage_url": page}
    try:
        with urllib.request.urlopen(page, timeout=20) as response:
            html = response.read().decode("utf-8")
        data = html.split('__NEXT_DATA__"')[1].split(">", 1)[1].split("</script>")[0]
        episode = json.loads(data)["props"]["pageProps"]["episode"]
        if episode.get("eid") == eid:
            audio = re.search(r'<meta property="og:audio" content="(https://media[.]xyzcdn[.]net/[^"]+)"', html)
            if episode.get("isPrivateMedia") or episode.get("payType") not in (None, "FREE"):
                raise Fail("该单集未标为公开免费，请使用获授权的本地音频。")
            if audio:
                fields["public_audio"] = audio.group(1)
            fields.update({k: v for k, v in {
                "title": episode.get("title"),
                "duration": episode.get("duration"),
                "channel": (episode.get("podcast") or {}).get("title"),
            }.items() if v})
    except (OSError, ValueError, IndexError, KeyError, TypeError, AttributeError):
        log("· 无法补全小宇宙元数据，继续使用 yt-dlp")
    return page, fields


def probe_url(url: str, extra: list[str]) -> dict:
    cmd = yt_dlp_cmd() + ["--no-playlist", "--skip-download", "-J", url] + extra
    r = run(cmd, timeout=300)
    if r.returncode != 0:
        tail = (r.stderr or "").strip().splitlines()[-8:]
        raise Fail("yt-dlp 解析视频失败：\n" + "\n".join(tail))
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise Fail(f"yt-dlp 返回的 JSON 无法解析：{e}")


def pick_subtitle(info: dict) -> tuple[str, bool] | None:
    """返回 (语言码, 是否自动生成)；没有字幕返回 None。

    优先手动字幕（质量更高），同类型内按 PREF_LANGS 顺序；都没有就退回任意一条。
    """
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}

    def choose(table: dict) -> str | None:
        for want in PREF_LANGS:
            if want in table:
                return want
        for want in PREF_LANGS:
            for key in table:
                if key.split("-")[0] == want.split("-")[0]:
                    return key
        return next(iter(table), None) if table else None

    if manual:
        lang = choose(manual)
        if lang:
            return lang, False
    if auto:
        lang = choose(auto)
        if lang:
            return lang, True
    return None


def slugify(text: str, fallback: str = "video", limit: int = 60) -> str:
    # emoji 留在目录名里既难读又容易在不同终端出问题，先剔掉
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]", "", text or "")
    # # 和 % 会在 Obsidian / URL 里被当成锚点或转义，方括号是 PowerShell 通配符，一并去掉
    text = re.sub(r"[\\/:*?\"<>|#%\[\]{}\r\n\t]+", " ", text or "")
    text = re.sub(r"\.{2,}", " ", text)   # 标题里的省略号会进文件名，统一换成空格
    text = re.sub(r"\s+", " ", text).strip(" .")
    text = text[:limit].strip(" .")
    return text or fallback


# --------------------------------------------------------------------------- #
# 字幕解析与清洗
# --------------------------------------------------------------------------- #

SRT_TIME = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
VTT_TIME = re.compile(
    r"(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{1,3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{1,3})"
)


def _ts(h, m, s, ms) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000.0


def parse_subtitles(path: Path) -> list[tuple[float, float, str]]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    raw = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues: list[tuple[float, float, str]] = []
    blocks = re.split(r"\n{2,}", raw)
    for block in blocks:
        lines = [ln for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        if block.lstrip().upper().startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            # WEBVTT 头可能和第一个 cue 同块，剥掉非时间轴行
            lines = [ln for ln in lines if "-->" in ln or not ln.upper().startswith(("WEBVTT", "NOTE", "STYLE", "REGION"))]
        idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if idx is None:
            continue
        m = SRT_TIME.search(lines[idx]) or VTT_TIME.search(lines[idx])
        if not m:
            continue
        g = m.groups()
        start = _ts(g[0], g[1], g[2], g[3])
        end = _ts(g[4], g[5], g[6], g[7])
        text = " ".join(lines[idx + 1:]).strip()
        if text:
            cues.append((start, end, text))
    return cues


TAG_RE = re.compile(r"<[^>]*>")
ASS_RE = re.compile(r"\{\\[^}]*\}")
ENTITY = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&#39;": "'", "&nbsp;": " "}


def clean_cue(text: str) -> str:
    text = TAG_RE.sub("", text)
    text = ASS_RE.sub("", text)
    for k, v in ENTITY.items():
        text = text.replace(k, v)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _overlap(prev: str, new: str, limit: int = 60) -> int:
    """prev 的结尾与 new 的开头重合多少字符（滚动字幕常见的接续方式）。"""
    m = min(len(prev), len(new), limit)
    for k in range(m, 1, -1):
        if prev.endswith(new[:k]):
            return k
    return 0


def dedupe_cues(cues: list[tuple[float, float, str]]) -> list[list]:
    """去掉滚动式字幕的重复。

    YouTube 自动字幕是按"当前显示的两行"切 cue 的，于是相邻 cue 会整段复述上一句、
    或者只重复上一行的尾巴。不处理的话原文会明显读重，摘要时容易把一句话当成两句。
    """
    out: list[list] = []
    for start, end, raw in cues:
        t = clean_cue(raw)
        if not t:
            continue
        if not out:
            out.append([start, end, t])
            continue
        last = out[-1]
        prev = last[2]
        if t == prev:
            last[1] = max(last[1], end)
            continue
        if prev.endswith(t) and len(t) < len(prev):
            last[1] = max(last[1], end)
            continue
        if t.startswith(prev):
            last[2] = t
            last[1] = end
            continue
        k = _overlap(prev, t)
        if k >= 2:
            merged = prev + t[k:]
            if len(merged) > len(prev):
                last[2] = merged
                last[1] = end
                continue
        out.append([start, end, t])
    return out


def _sep(a: str, b: str) -> str:
    if not a or not b:
        return ""
    if CJK_RE.search(a[-1]) or CJK_RE.search(b[0]):
        return ""
    return " "


def build_paragraphs(cues: list[list], max_chars: int = 450, gap: float = 4.0) -> str:
    paras: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    prev_end = None
    for start, end, text in cues:
        if cur and ((prev_end is not None and start - prev_end > gap) or cur_len > max_chars):
            paras.append(cur)
            cur, cur_len = [], 0
        cur.append(text)
        cur_len += len(text)
        prev_end = end
    if cur:
        paras.append(cur)

    out = []
    for para in paras:
        buf = ""
        for piece in para:
            buf = buf + _sep(buf, piece) + piece if buf else piece
        out.append(buf.strip())
    return "\n\n".join(p for p in out if p)


# --------------------------------------------------------------------------- #
# 音频提取与切片
# --------------------------------------------------------------------------- #

def extract_audio(src: Path, dst: Path, max_seconds: int = 0) -> None:
    cmd = [ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(src)]
    if max_seconds > 0:
        cmd += ["-t", str(max_seconds)]
    cmd += ["-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "libmp3lame", "-b:a", "32k", str(dst)]
    r = run(cmd, timeout=3600)
    if r.returncode != 0 or not dst.exists():
        raise Fail("ffmpeg 提取音频失败：\n" + (r.stderr or "")[-800:])


def segment_audio(mp3: Path, outdir: Path, chunk_sec: int) -> list[Path]:
    outdir.mkdir(parents=True, exist_ok=True)
    pattern = str(outdir / "chunk_%04d.mp3")
    r = run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(mp3), "-ac", "1", "-ar", "16000",
             "-c:a", "libmp3lame", "-b:a", "32k",
             "-f", "segment", "-segment_time", str(chunk_sec),
             "-reset_timestamps", "1", pattern], timeout=3600)
    chunks = sorted(outdir.glob("chunk_*.mp3"))
    if r.returncode != 0 or not chunks:
        raise Fail("ffmpeg 切片失败：\n" + (r.stderr or "")[-800:])
    return chunks


# --------------------------------------------------------------------------- #
# 阿里云百炼 ASR
# --------------------------------------------------------------------------- #

class DashScopeError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"HTTP {status}: {body[:500]}")


def _post(url: str, payload: dict, api_key: str, timeout: int = 180) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise DashScopeError(e.code, e.read().decode("utf-8", "replace"))


def _extract_text(resp: dict) -> str:
    """兼容两种返回形态：output.choices[].message.content[].text 与 output.text。"""
    out = resp.get("output") or {}
    if isinstance(out.get("text"), str):
        return out["text"]
    for choice in out.get("choices") or []:
        content = ((choice or {}).get("message") or {}).get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    return item["text"]
        if isinstance(content, str):
            return content
    return ""


# DashScope 原生多模态接口对 content 项有两种写法。文档对 qwen3-asr-flash 给的是
# {"audio": ...}，新版多维表格示例给的是 {"type":"input_audio","input_audio":{...}}，
# 两种都试一次，记住哪个被接受，后续切片不再探测。
_AUDIO_SHAPES = ("audio", "input_audio")
_shape_cache: dict[str, str] = {}


def _payload(shape: str, model: str, data_uri: str, language: str | None) -> dict:
    if shape == "input_audio":
        item = {"type": "input_audio", "input_audio": {"data": data_uri}}
    else:
        item = {"audio": data_uri}
    params: dict = {"asr_options": {"enable_itn": False}}
    if language:
        params["asr_options"]["language"] = language
    if model.startswith("qwen-audio"):
        # qwen-audio 系列要求显式声明格式与采样率，必须和实际切片一致（我们统一转 16k 单声道 mp3）
        params["format"] = "mp3"
        params["sample_rate"] = "16000"
    return {
        "model": model,
        "input": {"messages": [{"role": "user", "content": [item]}]},
        "parameters": params,
    }


def asr_chunk(path: Path, api_key: str, base: str, model: str,
              language: str | None, retries: int = 3) -> str:
    """转写一个切片。返回文本（可能为空，表示该片段没有语音）。"""
    size = path.stat().st_size
    if size > 9 * 1024 * 1024:
        raise Fail(f"切片 {path.name} 有 {size/1048576:.1f} MB，超过 10MB 上限；请调小 --chunk。")
    mime = mimetypes.guess_type(path.name)[0] or "audio/mpeg"
    data_uri = f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode()}"

    shapes = [_shape_cache[model]] if model in _shape_cache else list(_AUDIO_SHAPES)
    last_err: Exception | None = None
    for shape in shapes:
        payload = _payload(shape, model, data_uri, language)
        for attempt in range(retries):
            try:
                resp = _post(f"{base}/services/aigc/multimodal-generation/generation",
                             payload, api_key)
            except DashScopeError as e:
                last_err = e
                if e.status == 401:
                    raise Fail("DashScope 鉴权失败（401）：API Key 无效或已过期。") from e
                if e.status == 403:
                    raise Fail("DashScope 拒绝访问（403）：确认已开通百炼服务、模型可用、账户未欠费。") from e
                if e.status == 400 and shape != shapes[-1]:
                    break  # content 写法不被接受，换另一种
                if e.status in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(2 ** (attempt + 1))
                    continue
                break
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                last_err = e
                if attempt < retries - 1:
                    time.sleep(2 ** (attempt + 1))
                    continue
                break

            # HTTP 200 里也可能塞错误（DashScope 偶尔这么干）
            err_code = resp.get("code") or (resp.get("output") or {}).get("code")
            if err_code:
                body = json.dumps(resp, ensure_ascii=False)
                last_err = DashScopeError(200, body)
                if shape != shapes[-1]:
                    break
                if attempt < retries - 1:
                    time.sleep(2 ** (attempt + 1))
                    continue
                break
            _shape_cache[model] = shape
            return _extract_text(resp).strip()
    raise Fail(f"ASR 调用失败：{last_err}")


def transcribe_local(media: Path, work: Path, args, hint: str | None) -> tuple[str, str]:
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise Fail(f"无法导入 faster-whisper，请在当前 Python 环境安装：{exc}") from exc

    audio = work / "audio.mp3"
    extract_audio(media, audio, args.max_seconds)
    log(f"· 本地识别 {args.local_model} ({args.device})")
    try:
        model = WhisperModel(args.local_model, device=args.device,
                             compute_type="int8" if args.device == "cpu" else "default",
                             local_files_only=args.offline)
        segments, info = model.transcribe(str(audio), language=hint, vad_filter=True)
        return "\n".join(seg.text.strip() for seg in segments if seg.text.strip()), info.language
    except Exception as exc:
        raise Fail(f"本地识别失败，请检查模型路径、缓存和设备：{exc}") from exc


def transcribe_audio(audio: Path, work: Path, api_key: str, base: str,
                     model: str, chunk_sec: int, language: str | None,
                     max_seconds: int = 0) -> str:
    mp3 = work / "audio.mp3"
    log(f"· 提取音频 → {mp3.name}")
    extract_audio(audio, mp3, max_seconds)
    log(f"· 切分成 {chunk_sec}s 片段")
    chunks = segment_audio(mp3, work / "chunks", chunk_sec)
    log(f"· 共 {len(chunks)} 片，逐片送 {model}")

    texts: list[str] = []
    for i, chunk in enumerate(chunks, 1):
        t = asr_chunk(chunk, api_key, base, model, language).strip()
        if t:
            texts.append(t)
            log(f"  [{i}/{len(chunks)}] {len(t)} 字")
        else:
            log(f"  [{i}/{len(chunks)}] 无语音，跳过")

    return "\n\n".join(texts)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

def _id_from_url(url: str) -> str:
    """抖音 / 小红书的作品 id 藏在路径里，浏览器兜底时用它命名目录。"""
    m = re.search(r"/(?:video|note|explore|item)/([0-9a-zA-Z]{6,})", url)
    return m.group(1) if m else ""


def _browser_resolve(url: str, profile: str, cookie_file: str) -> dict:
    """yt-dlp 拿不到时，用无头 Chrome 取媒体直链（抖音签名、小红书图文都走这里）。"""
    try:
        import browser_fetch
    except Exception as e:
        return {"ok": False, "error": f"browser_fetch 不可用：{e}"}
    # 抖音的音轨要等页面把播放器初始化完才会出现在网络响应里，15 秒经常不够；
    # 先等 20 秒，没抓到再用 30 秒重试一次（实测同一视频两次结果会不同）。
    last = {"ok": False, "error": "未尝试"}
    for wait in (20.0, 30.0):
        try:
            last = browser_fetch.resolve(url, profile, cookie_file, wait)
        except Exception as e:
            last = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if last.get("ok"):
            return last
    return last


def main() -> int:
    ap = argparse.ArgumentParser(
        description="取视频字幕：优先平台原生字幕，失败则下载音轨并调用所选 ASR。")
    ap.add_argument("source", help="视频 URL 或本地音视频文件路径")
    ap.add_argument("--out", default=".", help="输出根目录（默认当前目录）")
    ap.add_argument("--langs", default="", help="给 ASR 的语言提示，如 zh / en；留空自动识别")
    ap.add_argument("--asr", choices=("aliyun", "local"), default="aliyun",
                    help="无可用字幕时使用的引擎（默认 aliyun）")
    ap.add_argument("--local-model", default="base", help="faster-whisper 模型名或模型目录")
    ap.add_argument("--device", choices=("cpu", "cuda", "auto"), default="cpu")
    ap.add_argument("--offline", action="store_true", help="只允许本地文件和已缓存的本地模型")
    ap.add_argument("--model", default="qwen3-asr-flash", help="ASR 模型（默认 qwen3-asr-flash）")
    ap.add_argument("--api-base", default=os.getenv("DASHSCOPE_BASE_URL", DEFAULT_API_BASE),
                    help="DashScope API 基地址（默认 %s）" % DEFAULT_API_BASE)
    ap.add_argument("--api-key", default="", help="DashScope API Key；默认读环境变量或 %s" % KEY_FILE)
    ap.add_argument("--chunk", type=int, default=260, help="ASR 切片秒数（默认 260，需 <300）")
    ap.add_argument("--max-seconds", type=int, default=0,
                    help="只转写前 N 秒（0 = 全部）；长视频只要开头时用")
    ap.add_argument("--cookies-from-browser", default="", help="如 chrome / edge，用于需要登录的视频")
    ap.add_argument("--cookies", default="", help="cookies.txt 路径；浏览器 cookie 读不出来时用它")
    ap.add_argument("--browser-profile", default="Default",
                    help="yt-dlp 失败时用哪个 Chrome 配置跑无头浏览器（默认 Default）")
    ap.add_argument("--no-browser", action="store_true",
                    help="禁用无头浏览器兜底（抖音/小红书默认会启用）")
    ap.add_argument("--force-asr", action="store_true", help="无视原生字幕，强制走 ASR")
    ap.add_argument("--keep-media", action="store_true", help="保留下载的音轨与切片")
    ap.add_argument("--probe", action="store_true", help="只探测字幕/时长，不下载不转写")
    args = ap.parse_args()

    out_root = Path(args.out).expanduser().resolve()
    extra: list[str] = []
    if args.cookies_from_browser:
        extra += ["--cookies-from-browser", args.cookies_from_browser]
    if args.cookies:
        extra += ["--cookies", args.cookies]

    src = args.source
    src_path = Path(src).expanduser()
    is_local = src_path.exists() and src_path.is_file()

    if args.offline and (not is_local or args.asr != "local"):
        ap.error("--offline 需要本地文件和 --asr local")
    if args.max_seconds < 0 or args.chunk <= 0:
        ap.error("--max-seconds 不能为负，--chunk 必须为正")

    info: dict = {}
    media_override = ""
    resolver = "yt-dlp"
    if is_local:
        title = src_path.stem
        duration = ffprobe_duration(src_path)
        video_id = ""
        webpage = ""
    else:
        log("· 解析视频信息")
        try:
            src, podcast = podcast_page(src)
            if podcast.get("public_audio") and podcast.get("title"):
                info = podcast
                resolver = "xiaoyuzhou"
            else:
                info = probe_url(src, extra)
                info.update(podcast)
        except Fail as e:
            if args.no_browser or podcast:
                raise
            fb = _browser_resolve(src, args.browser_profile, args.cookies)
            if not fb.get("ok"):
                raise Fail(f"{e}\n无头浏览器兜底也失败：{fb.get('error')}")
            info = {
                "title": fb.get("title") or "video",
                "id": _id_from_url(src),
                "webpage_url": src,
                "duration": None,
            }
            if fb.get("kind") == "note":
                raise Fail(
                    "这是图文笔记（只有图片、没有音轨），请改用：\n"
                    f'  python scripts/browser_fetch.py note "{src}" --out "<目标目录>"')
            media_override = fb.get("media_url") or ""
            resolver = "browser-cdp"
            log(f"· yt-dlp 解析失败，改用无头浏览器（{fb.get('kind')}）")
        title = info.get("title") or info.get("fulltitle") or "video"
        duration = info.get("duration")
        video_id = info.get("id") or ""
        webpage = info.get("webpage_url") or src

    sub = None if (is_local or args.force_asr) else pick_subtitle(info)
    subs_available = sorted({*(info.get("subtitles") or {}), *(info.get("automatic_captions") or {})})

    if args.probe:
        est_chunks = 0
        if not sub and isinstance(duration, (int, float)) and duration:
            limit = min(duration, args.max_seconds or duration)
            est_chunks = math.ceil(limit / args.chunk)
        print(json.dumps({
            "ok": True, "probe": True, "title": title, "duration": duration,
            "has_subtitles": bool(sub), "chosen": {"lang": sub[0], "auto": sub[1]} if sub else None,
            "available_sub_langs": subs_available,
            "is_local": is_local,
            "asr_plan": None if sub else (
                {"backend": "local", "model": args.local_model} if args.asr == "local"
                else {"backend": "aliyun", "model": args.model,
                      "chunks": est_chunks, "chunk_seconds": args.chunk}),
        }, ensure_ascii=False))
        return 0

    # 目录名用圆括号而不是方括号包 id：方括号在 PowerShell 里是通配符，
    # 会让后续 Get-Content / Get-ChildItem 需要 -LiteralPath 才能访问。
    slug = slugify(f"{title} ({video_id})" if video_id else title)
    dest = out_root / slug
    work = dest / "_work"
    work.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=work))

    method = ""
    language = ""
    transcript = ""

    # 1) 原生字幕
    if sub and not args.force_asr:
        lang, is_auto = sub
        log(f"· 尝试下载原生字幕：{lang}{'（自动生成）' if is_auto else ''}")
        flag = "--write-auto-subs" if is_auto else "--write-subs"
        cmd = yt_dlp_cmd() + [
            "--no-playlist", "--skip-download",
            "--write-subs", "--write-auto-subs",
            "--sub-langs", lang, "--sub-format", "srt/vtt/best",
            "--convert-subs", "srt",
            "-o", str(work / "sub.%(ext)s"), src,
        ] + extra
        r = run(cmd, timeout=600)
        files = sorted(list(work.glob("sub*.srt")) + list(work.glob("sub*.vtt")))
        files = [f for f in files if f.stat().st_size > 0]
        if files:
            cues = dedupe_cues(parse_subtitles(files[0]))
            if cues:
                transcript = build_paragraphs(cues)
                method = f"native-subs:{'auto' if is_auto else 'manual'}"
                language = lang
        if not transcript:
            tail = (r.stderr or "").strip().splitlines()[-4:]
            log("· 原生字幕不可用" + ("：" + " / ".join(tail) if tail else ""))

    # 2) 兜底 ASR
    if not transcript:
        api_key = resolve_api_key(args.api_key) if args.asr == "aliyun" else ""
        media = work / "media.m4a"
        if is_local:
            media = src_path
        elif resolver == "xiaoyuzhou":
            log("· 下载小宇宙公开音频")
            try:
                with urllib.request.urlopen(info["public_audio"], timeout=180) as response:
                    with media.open("wb") as target:
                        shutil.copyfileobj(response, target)
            except OSError as exc:
                raise Fail(f"小宇宙音频下载失败：{exc}") from exc
        elif media_override:
            log("· 下载媒体（浏览器直链）")
            import browser_fetch
            media = work / "media.mp4"
            browser_fetch.download(media_override, media, referer=src, cookie_file=args.cookies)
            if not duration:
                duration = ffprobe_duration(media)
        else:
            log("· 下载音轨（仅音频，最快路径）")
            cmd = yt_dlp_cmd() + [
                "--no-playlist", "-f", "bestaudio/best",
                "--extract-audio", "--audio-format", "m4a",
                "-o", str(work / "media.%(ext)s"), src,
            ] + extra
            r = run(cmd, timeout=3600)
            if r.returncode != 0 or not media.exists():
                found = sorted(work.glob("media.*"))
                if not found:
                    tail = (r.stderr or "").strip().splitlines()[-8:]
                    raise Fail("下载音轨失败：\n" + "\n".join(tail))
                media = found[0]
        hint = args.langs.split(",")[0].strip() if args.langs else None
        if args.asr == "local":
            transcript, language = transcribe_local(media, work, args, hint)
            method = f"asr:local:{Path(args.local_model).name}"
        else:
            transcript = transcribe_audio(media, work, api_key, args.api_base.rstrip("/"),
                                          args.model, args.chunk, hint, args.max_seconds)
            method = f"asr:{args.model}"
            language = hint or "auto"

    if not transcript.strip():
        raise Fail("转写结果为空：可能整段无语音，或视频被静音。")

    transcript = transcript.strip() + "\n"
    (dest / "transcript.txt").write_text(transcript, encoding="utf-8")

    chapters = [
        {"start": c.get("start_time"), "title": c.get("title")}
        for c in (info.get("chapters") or []) if c.get("title")
    ]
    meta = {
        "title": title,
        "source": webpage if not is_local else str(src_path),
        "video_id": video_id,
        "channel": info.get("channel") or info.get("uploader") or "",
        "upload_date": info.get("upload_date") or "",
        "duration_seconds": duration,
        "asr_max_seconds": args.max_seconds if method.startswith("asr:") else None,
        "language": language,
        "method": method,
        "chars": len(transcript),
        "chapters": chapters,
        "available_sub_langs": subs_available,
        "resolver": resolver,
        "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    (dest / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    if not args.keep_media:
        shutil.rmtree(work, ignore_errors=True)

    print(json.dumps({
        "ok": True,
        "slug": slug,
        "dir": str(dest),
        "transcript": str(dest / "transcript.txt"),
        "meta": str(dest / "meta.json"),
        "method": method,
        "language": language,
        "chars": len(transcript),
        "duration": duration,
        "title": title,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Fail as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        print(f"错误：{e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
