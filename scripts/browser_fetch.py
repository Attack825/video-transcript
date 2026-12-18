#!/usr/bin/env python3
"""用无头 Chrome（CDP）取抖音 / 小红书的媒体直链与笔记数据。

为什么需要它：yt-dlp 对这两个平台的提取器依赖签名或服务端渲染，实测会 403
（抖音 /aweme/v1/web/aweme/detail 需要 a_bogus）或拿不到格式（小红书图文）。
这里改成「让浏览器自己跑一遍 JS」——复制一份用户配置、以隐身参数启动无头
Chrome、注入可选 cookie，然后：
  * 抖音：监听网络响应，捞出 media-audio / media-video 的 mp4 直链；
  * 小红书：直接读 window.__INITIAL_STATE__，拿标题、正文、话题、图片或视频流。

用法:
    python browser_fetch.py resolve "<url>" [--cookies FILE] [--profile Default]
    python browser_fetch.py note    "<url>" --out "<dir>" [--cookies FILE]

输出一行 JSON（ok / title / kind / media_url / note_dir ...）。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chrome_cookies_cdp import copy_profile, find_chrome, user_data_dir, wait_port

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36")
STEALTH_JS = ("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
              "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh','en']});")

MEDIA_KEYS = ("douyinvod", "/video/tos/", "media-audio", "media-video", ".mp4")


def parse_netscape(path: str) -> list[dict]:
    cookies = []
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _sub, p, secure, exp, name, value = parts[:7]
        try:
            expires = float(exp) if exp not in ("", "0") else -1.0
        except ValueError:
            expires = -1.0
        cookies.append({"name": name, "value": value, "domain": domain, "path": p,
                        "secure": secure.upper() == "TRUE", "expires": expires,
                        "httpOnly": False})
    return cookies


class Browser:
    """一次性的无头 Chrome 会话：复制配置 → 启动 → 连 CDP → 用完即删。"""

    def __init__(self, profile: str = "Default", cookies: str = "", keep: bool = False):
        self.profile = profile
        self.cookie_file = cookies
        self.keep = keep
        self.tmp: Path | None = None
        self.proc: subprocess.Popen | None = None
        self.ws = None
        self._id = 0

    def __enter__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="browser-fetch-"))
        udd = self.tmp / "User Data"
        src = user_data_dir() / self.profile
        if not src.is_dir():
            raise RuntimeError(f"Chrome 配置目录不存在：{src}")
        copy_profile(src, udd)
        args = [
            str(find_chrome()), f"--user-data-dir={udd}", f"--profile-directory={self.profile}",
            "--remote-debugging-port=0", "--headless=new", "--no-first-run",
            "--no-default-browser-check", "--disable-gpu", "--disable-extensions",
            "--disable-sync", "--mute-audio", "--window-size=1400,900",
            "--disable-blink-features=AutomationControlled", "about:blank",
        ]
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port = wait_port(udd)
        base = f"http://127.0.0.1:{port}"
        targets = json.loads(urllib.request.urlopen(f"{base}/json/list", timeout=10).read())
        pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if not pages:
            req = urllib.request.Request(f"{base}/json/new?about:blank", method="PUT")
            page = json.loads(urllib.request.urlopen(req, timeout=10).read())
        else:
            page = pages[0]
        import websocket  # websocket-client
        self.ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=60)
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("Network.enable")
        self.call("Network.setUserAgentOverride", {
            "userAgent": UA, "platform": "Win32", "acceptLanguage": "zh-CN,zh;q=0.9",
            "userAgentMetadata": {
                "brands": [{"brand": "Chromium", "version": "155"},
                           {"brand": "Google Chrome", "version": "155"}],
                "fullVersion": "155.0.0.0", "platform": "Windows",
                "platformVersion": "10.0.0", "architecture": "x86",
                "model": "", "mobile": False,
            },
        })
        self.call("Page.addScriptToEvaluateOnNewDocument", {"source": STEALTH_JS})
        if self.cookie_file and Path(self.cookie_file).is_file():
            self.call("Network.setCookies", {"cookies": parse_netscape(self.cookie_file)})
        return self

    def call(self, method: str, params: dict | None = None, timeout: float = 40.0) -> dict:
        self._id += 1
        msg_id = self._id
        self.ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            self.ws.settimeout(max(1.0, end - time.time()))
            msg = json.loads(self.ws.recv())
            if msg.get("id") == msg_id:
                return msg
        return {}

    def navigate_and_watch(self, url: str, wait: float = 12.0) -> set[str]:
        """导航并监听网络响应，返回命中的媒体直链。"""
        self.call("Page.navigate", {"url": url})
        hits: set[str] = set()
        end = time.time() + wait
        self.ws.settimeout(2)
        while time.time() < end:
            try:
                msg = json.loads(self.ws.recv())
            except Exception:
                continue
            if msg.get("method") != "Network.responseReceived":
                continue
            u = ((msg.get("params") or {}).get("response") or {}).get("url", "")
            if u and any(k in u for k in MEDIA_KEYS):
                hits.add(u)
        return hits

    def eval_json(self, expr: str) -> dict | None:
        r = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                           "awaitPromise": True})
        val = ((r.get("result") or {}).get("result") or {}).get("value")
        if not val:
            return None
        try:
            return json.loads(val)
        except Exception:
            return None

    def __exit__(self, *exc):
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.tmp and not self.keep:
            shutil.rmtree(self.tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 平台识别
# --------------------------------------------------------------------------- #

def host_kind(url: str) -> str:
    u = url.lower()
    if "douyin.com" in u:
        return "douyin"
    if "xiaohongshu.com" in u or "xhslink.com" in u:
        return "xhs"
    return ""


XHS_JS = r"""(() => {
  const st = window.__INITIAL_STATE__;
  let note = null, id = null;
  try {
    const m = (st && st.note && st.note.noteDetailMap) || {};
    id = Object.keys(m)[0];
    note = id ? m[id].note : null;
  } catch (e) {}
  const streams = [];
  try {
    const media = note && note.video && note.video.media;
    for (const s of Object.values((media && media.stream) || {})) {
      for (const one of (s || [])) {
        if (one && one.masterUrl) streams.push({url: one.masterUrl, backup: one.backupUrls || []});
      }
    }
  } catch (e) {}
  return JSON.stringify({
    title: (note && note.title) || document.title,
    docTitle: document.title,
    noteId: id,
    type: note && note.type,
    desc: note && note.desc,
    tags: note ? (note.tagList || []).map(t => t.name) : [],
    author: note && note.user ? note.user.nickname : null,
    time: note && note.time,
    ipLocation: note && note.ipLocation,
    images: note && note.imageList ? note.imageList.map(i => (i.urlDefault || i.urlPre || '')) : [],
    streams: streams,
    blocked: /安全限制|captcha/.test(document.body.innerText || '')
  });
})()"""

DOUYIN_NOTE_JS = r"""(() => {
  const imgs = [...document.querySelectorAll('img')]
    .map(i => i.currentSrc || i.src)
    .filter(u => u && u.includes('aweme_images'));
  const meta = document.querySelector('meta[name="description"]');
  const body = document.body.innerText || '';
  return JSON.stringify({
    path: location.pathname,
    title: (document.title || '').replace(/ - 抖音$/, '').trim(),
    metaDesc: meta ? meta.content : '',
    images: [...new Set(imgs)],
    author: (body.match(/([^\s\n]+)于\d{8}发布在抖音/) || [])[1] || '',
    blocked: /验证|captcha/.test(body)
  });
})()"""


def _dashscope_key() -> str:
    """与 video_transcript 同一套取值顺序：环境变量 → 密钥文件。"""
    key = (os.getenv("DASHSCOPE_API_KEY") or "").strip()
    if key:
        return key
    for path in (Path.home() / ".dashscope" / "api_key.txt",):
        try:
            if path.is_file():
                first = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                if first and first[0].strip():
                    return first[0].strip()
        except OSError:
            continue
    return ""


def ocr_image(path: Path, api_key: str = "", model: str = "qwen-vl-ocr") -> str:
    """把图片交给百炼 qwen-vl-ocr，拿回图中的文字（保持原有顺序）。"""
    key = api_key or _dashscope_key()
    if not key:
        return ""
    suffix = path.suffix.lower()
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".gif": "image/gif"}.get(suffix, "image/jpeg")
    b64 = base64.b64encode(path.read_bytes()).decode()
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            # qwen-vl-ocr 对中文指令会退回「坐标 + 置信度」的输出格式，
            # 官方内置英文 prompt 才会只给文字，实测差别很大。
            {"type": "text", "text": "Read all the text in the image."},
        ]}],
    }
    req = urllib.request.Request(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.loads(r.read().decode("utf-8", errors="replace"))
    content = data["choices"][0]["message"]["content"]
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                parts.append(c.get("text") or "")
            elif isinstance(c, str):
                parts.append(c)
        content = "\n".join(p for p in parts if p)
    return _clean_ocr(content or "")


BBOX_LINE = re.compile(r"^\d+,\d+,\d+,\d+,\d+(?:,(.*))?$")


def _clean_ocr(text: str) -> str:
    """把 OCR 的 bbox 行清洗成纯文本：能取出文字的保留文字，取不出的丢掉。"""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = BBOX_LINE.match(s)
        if m:
            tail = (m.group(1) or "").strip()
            if tail:
                out.append(tail)
            continue
        out.append(s)
    return "\n".join(out).strip()


DOUYIN_JS = r"""(() => {
  const t = document.title || '';
  const m = document.querySelector('meta[name="description"]');
  return JSON.stringify({title: t, desc: m ? m.content : '', blocked: /验证|captcha/.test(document.body.innerText||'')});
})()"""


def pick_media(hits: set[str]) -> str:
    audio = sorted(u for u in hits if "media-audio" in u)
    if audio:
        return audio[0]
    video = sorted(u for u in hits if "media-video" in u or "douyinvod" in u)
    return video[0] if video else ""


def resolve(url: str, profile: str, cookie_file: str, wait: float) -> dict:
    kind = host_kind(url)
    if not kind:
        return {"ok": False, "error": "只支持 douyin.com / xiaohongshu.com 链接"}
    with Browser(profile, cookie_file) as b:
        hits = b.navigate_and_watch(url, wait=wait)
        if kind == "douyin":
            note = b.eval_json(DOUYIN_NOTE_JS) or {}
            if note.get("path", "").startswith("/note/") or (note.get("images") and not pick_media(hits)):
                desc = (note.get("metaDesc") or "").split(" - ")[0].strip()
                m = re.search(r"于(\d{8})发布在抖音", note.get("metaDesc") or "")
                return {
                    "ok": True, "platform": "douyin", "kind": "note",
                    "title": note.get("title") or desc or "抖音图文",
                    "desc": desc,
                    "author": note.get("author") or "",
                    "date": m.group(1) if m else "",
                    "images": note.get("images") or [],
                    "tags": re.findall(r"#([^\s#]+)", desc),
                }
            info = b.eval_json(DOUYIN_JS) or {}
            media = pick_media(hits)
            if not media:
                return {"ok": False, "error": "没有捕获到媒体直链（可能需要 cookie 或该视频受限）",
                        "title": info.get("title", "")}
            return {"ok": True, "platform": "douyin", "kind": "video",
                    "title": (info.get("title") or "").replace(" - 抖音", "").strip(),
                    "desc": info.get("desc") or "", "media_url": media}
        info = b.eval_json(XHS_JS) or {}
        if info.get("blocked"):
            return {"ok": False, "error": "小红书返回了安全限制页（换个网络或稍后重试）"}
        streams = info.get("streams") or []
        images = [u for u in (info.get("images") or []) if u]
        return {
            "ok": True, "platform": "xhs",
            "kind": "video" if streams else "note",
            "title": info.get("title") or "",
            "desc": info.get("desc") or "",
            "tags": info.get("tags") or [],
            "author": info.get("author"),
            "time": info.get("time"),
            "ip_location": info.get("ipLocation"),
            "images": images,
            "media_url": (streams[0].get("url") if streams else ""),
            "streams": streams,
        }


def download(url: str, dest: Path, referer: str = "", cookie_file: str = "") -> Path:
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    if cookie_file and Path(cookie_file).is_file():
        pairs = []
        for c in parse_netscape(cookie_file):
            if c["domain"].lstrip(".") in referer:
                pairs.append(f"{c['name']}={c['value']}")
        if pairs:
            headers["Cookie"] = "; ".join(pairs)
    req = urllib.request.Request(url, headers=headers)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)
    return dest


def _fmt_time(ms) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.localtime(int(ms) / 1000))
    except Exception:
        return ""


def save_note(info: dict, out_dir: Path, url: str, cookie_file: str = "",
              ocr: bool = True, platform: str = "") -> dict:
    """把笔记落盘：原图 + 正文 + （可选）OCR 出来的图中文字。

    图片顺序就是笔记里的滑动顺序；OCR 逐张调用 qwen-vl-ocr，失败只标记该张。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    referer = f"https://www.{platform}.com/" if platform in ("xiaohongshu", "douyin") else ""
    imgs = []
    for i, u in enumerate(info.get("images") or [], 1):
        if not u:
            continue
        u = u.replace("http://", "https://", 1)
        ext = ".webp" if "webp" in u else ".jpg"
        try:
            p = download(u, out_dir / "images" / f"{i:02d}{ext}",
                         referer=referer, cookie_file=cookie_file)
            imgs.append({"index": i, "path": str(p.name), "bytes": p.stat().st_size})
        except Exception as e:  # 单张失败不影响整体
            imgs.append({"index": i, "path": "", "error": str(e)[:120]})

    if ocr:
        for im in imgs:
            if not im.get("path"):
                continue
            try:
                text = ocr_image(out_dir / "images" / im["path"])
                im["ocr"] = text
            except Exception as e:
                im["ocr_error"] = f"{type(e).__name__}: {e}"[:160]

    lines = [f"# {info.get('title') or '未命名笔记'}", ""]
    meta = []
    if info.get("author"):
        meta.append(f"作者 {info['author']}")
    if info.get("ip_location"):
        meta.append(str(info["ip_location"]))
    if info.get("date"):
        meta.append(str(info["date"]))
    elif info.get("time"):
        meta.append(_fmt_time(info["time"]))
    meta.append(f"源 {url.split('?')[0]}")
    lines.append("> " + " ｜ ".join(meta))
    lines.append("")
    if info.get("desc"):
        # 抖音/小红书的正文常常整行都是 #话题，不转义会被 Markdown 当成标题
        lines.append(re.sub(r"(?m)^#", r"\\#", info["desc"].strip()))
        lines.append("")
    if info.get("tags"):
        lines.append("标签：" + "、".join(f"#{t}" for t in info["tags"]))
        lines.append("")
    for im in imgs:
        if im.get("path"):
            lines.append(f"![](images/{im['path']})")
            lines.append("")
    ocr_imgs = [im for im in imgs if im.get("ocr")]
    if ocr_imgs:
        lines.append("---")
        lines.append("")
        lines.append("## 图片文字（OCR）")
        lines.append("")
        lines.append("> 由 qwen-vl-ocr 从原图识别，仅作为检索与引用辅助；原图见上。")
        lines.append("")
        for im in ocr_imgs:
            lines.append(f"### 图 {im['index']}")
            lines.append("")
            lines.append(im["ocr"])
            lines.append("")
    with open(out_dir / "note.md", "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines))
    payload = {"title": info.get("title"), "url": url, "platform": info.get("platform"),
               "author": info.get("author"), "tags": info.get("tags") or [],
               "images": imgs, "chars": len(info.get("desc") or ""),
               "ocr_chars": sum(len(im.get("ocr") or "") for im in imgs)}
    with open(out_dir / "note.json", "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
    return {"ok": True, "note_dir": str(out_dir), "note_md": str(out_dir / "note.md"),
            "images": len([x for x in imgs if x.get("path")]),
            "ocr_images": len(ocr_imgs), "ocr_chars": payload["ocr_chars"],
            "chars": payload["chars"]}


def main() -> int:
    ap = argparse.ArgumentParser(description="用无头 Chrome 取抖音/小红书内容")
    ap.add_argument("action", choices=["resolve", "note"])
    ap.add_argument("url")
    ap.add_argument("--out", default="", help="note 模式：输出目录")
    ap.add_argument("--profile", default="Default", help="Chrome 配置目录名")
    ap.add_argument("--cookies", default="", help="cookies.txt（Netscape 格式）")
    ap.add_argument("--wait", type=float, default=12.0, help="导航后等待秒数")
    ap.add_argument("--keep-profile", action="store_true")
    ap.add_argument("--no-ocr", action="store_true", help="图文模式跳过 OCR，只存原图与正文")
    args = ap.parse_args()

    try:
        info = resolve(args.url, args.profile, args.cookies, args.wait)
        if not info.get("ok"):
            print(json.dumps(info, ensure_ascii=False))
            return 2
        if args.action == "resolve":
            print(json.dumps(info, ensure_ascii=False))
            return 0
        if info["kind"] == "video":
            out = Path(args.out or ".").expanduser() / "media.mp4"
            download(info["media_url"], out, referer=args.url, cookie_file=args.cookies)
            print(json.dumps({"ok": True, "kind": "video", "title": info.get("title"),
                              "media": str(out), "bytes": out.stat().st_size},
                             ensure_ascii=False))
            return 0
        if not args.out:
            print(json.dumps({"ok": False, "error": "图文需要 --out 指定输出目录"}, ensure_ascii=False))
            return 2
        res = save_note(info, Path(args.out).expanduser(), args.url, args.cookies,
                        ocr=not args.no_ocr, platform=info.get("platform", ""))
        res["title"] = info.get("title")
        res["platform"] = info.get("platform")
        res["kind"] = info.get("kind")
        print(json.dumps(res, ensure_ascii=False))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
