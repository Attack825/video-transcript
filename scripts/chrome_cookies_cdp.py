#!/usr/bin/env python3
"""通过 Chrome DevTools Protocol 导出一份 cookies.txt，不需要装扩展。

原理：Chrome 127+ 的 cookie 用 App-Bound Encryption（前缀 v20）加密，只有浏览器进程自己
能解，外部工具（含 yt-dlp）一律失败。但我们可以让 Chrome 自己把 cookie 交出来：
复制一份用户配置 → 用无头模式另起一个 Chrome 实例 → 通过 CDP 的 Storage.getCookies 读。

为什么复制配置：正在运行的 Chrome 会独占 Cookies 文件，且直接读原目录会干扰用户；
用 --user-data-dir 指向副本，就是一个互不影响的独立实例。

用法:
    python chrome_cookies_cdp.py --profile Default --out cookies.txt [--domain bilibili.com]
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def find_chrome() -> Path:
    candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe",
    ]
    for c in candidates:
        if c.is_file():
            return c
    raise SystemExit("找不到 chrome.exe")


def user_data_dir() -> Path:
    return Path.home() / r"AppData\Local\Google\Chrome\User Data"


def copy_profile(src_profile: Path, dst_udd: Path) -> None:
    """只复制启动与解密 cookie 必需的文件，避免几十 GB 的缓存。"""
    dst_udd.mkdir(parents=True, exist_ok=True)
    state = src_profile.parent / "Local State"
    if state.is_file():
        shutil.copy2(state, dst_udd / "Local State")
    dst_profile = dst_udd / src_profile.name
    dst_profile.mkdir(parents=True, exist_ok=True)
    for rel in ("Preferences", "Secure Preferences", "Network/Cookies",
                "Network/Cookies-journal", "Cookies"):
        src = src_profile / rel
        if src.is_file():
            dst = dst_profile / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def wait_port(udd: Path, timeout: float = 40.0) -> int:
    marker = udd / "DevToolsActivePort"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            if text and text[0].strip().isdigit():
                return int(text[0])
        time.sleep(0.3)
    raise SystemExit(f"Chrome 未在 {timeout:.0f}s 内打开调试端口（DevToolsActivePort 未生成）")


def cdp_cookies(port: int, domain: str, wait: float = 6.0) -> list[dict]:
    """先导航到目标域，再读 cookie。

    必须先导航：Chrome 的 cookie 库是惰性加载的，没有对应域的网络上下文时
    Storage.getCookies / Network.getAllCookies 都会返回空数组（实测如此）。
    """
    import websocket  # websocket-client

    base = f"http://127.0.0.1:{port}"
    targets = json.loads(urllib.request.urlopen(f"{base}/json/list", timeout=10).read())
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        req = urllib.request.Request(f"{base}/json/new?about:blank", method="PUT")
        page = json.loads(urllib.request.urlopen(req, timeout=10).read())
    else:
        page = pages[0]

    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=30)

    def call(msg_id: int, method: str, params: dict | None = None) -> dict:
        ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        while True:
            resp = json.loads(ws.recv())
            if resp.get("id") == msg_id:
                return resp

    try:
        call(1, "Network.enable")
        call(2, "Page.enable")
        call(3, "Page.navigate", {"url": f"https://www.{domain.lstrip('.')}/"})
        time.sleep(wait)
        cookies = call(4, "Network.getAllCookies").get("result", {}).get("cookies", [])
        if cookies:
            return cookies
        # 兜底：浏览器级接口
        ver = json.loads(urllib.request.urlopen(f"{base}/json/version", timeout=10).read())
        ws2 = websocket.create_connection(ver["webSocketDebuggerUrl"], timeout=20)
        try:
            ws2.send(json.dumps({"id": 9, "method": "Storage.getCookies"}))
            while True:
                resp = json.loads(ws2.recv())
                if resp.get("id") == 9:
                    return (resp.get("result") or {}).get("cookies", [])
        finally:
            ws2.close()
        return []
    finally:
        try:
            ws.close()
        except Exception:
            pass


def to_netscape(cookies: list[dict], domain_filter: str) -> str:
    lines = ["# Netscape HTTP Cookie File",
             "# 由 chrome_cookies_cdp.py 通过 CDP 导出",
             ""]
    keep = [c for c in cookies if domain_filter in c.get("domain", "")]
    for c in sorted(keep, key=lambda x: (x.get("domain", ""), x.get("name", ""))):
        domain = c.get("domain", "")
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        expires = c.get("expires", -1)
        expires = 0 if not expires or expires < 0 else int(expires)
        secure = "TRUE" if c.get("secure") else "FALSE"
        line = "\t".join([
            domain, include_sub, c.get("path") or "/", secure, str(expires),
            c.get("name", ""), c.get("value", ""),
        ])
        if c.get("httpOnly"):
            line = "#HttpOnly_" + line
        lines.append(line)
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="通过 CDP 导出 Chrome cookies.txt（绕过 ABE）")
    ap.add_argument("--profile", default="Default", help='配置文件目录名，如 "Default" / "Profile 1"')
    ap.add_argument("--domain", default="bilibili.com", help="只导出该域的 cookie")
    ap.add_argument("--out", default="cookies.txt", help="输出路径")
    ap.add_argument("--keep-profile", action="store_true", help="保留临时配置目录便于排查")
    args = ap.parse_args()

    chrome = find_chrome()
    src_profile = user_data_dir() / args.profile
    if not src_profile.is_dir():
        print(json.dumps({"ok": False, "error": f"配置目录不存在：{src_profile}"}, ensure_ascii=False))
        return 2

    tmp = Path(tempfile.mkdtemp(prefix="chrome-cdp-"))
    udd = tmp / "User Data"
    proc = None
    try:
        copy_profile(src_profile, udd)
        proc = subprocess.Popen([
            str(chrome),
            f"--user-data-dir={udd}",
            f"--profile-directory={args.profile}",
            "--remote-debugging-port=0",
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-sync",
            "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        port = wait_port(udd)
        cookies = cdp_cookies(port, args.domain)
        if not cookies:
            print(json.dumps({"ok": False, "error": "CDP 没有返回任何 cookie"}, ensure_ascii=False))
            return 3

        text = to_netscape(cookies, args.domain)
        out = Path(args.out).expanduser()
        out.write_text(text, encoding="utf-8")
        kept = sum(1 for ln in text.splitlines() if ln and not ln.startswith("#"))
        print(json.dumps({
            "ok": True, "profile": args.profile, "out": str(out),
            "total_cookies": len(cookies), "matched": kept, "domain": args.domain,
        }, ensure_ascii=False))
        return 0
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if not args.keep_profile:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
