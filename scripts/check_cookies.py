#!/usr/bin/env python3
"""检查 cookies.txt 是否可用：格式、域名覆盖、关键 cookie 是否在、是否过期。

为什么要单独检查：浏览器导出的 cookies.txt 常常"看起来有"，但缺 SESSDATA（导出时没登录、
或只导了当前子域），于是 yt-dlp 拿到一个空登录态，报错却是"视频不存在"，很误导。
所以先自检，再跑转写。

用法:
    python check_cookies.py <cookies.txt> [--domain bilibili.com] [--require SESSDATA,bili_jct]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

REQUIRED_DEFAULTS = {
    "bilibili.com": ["SESSDATA", "bili_jct", "DedeUserID"],
    "youtube.com": ["SID", "HSID", "SSID"],
    "douyin.com": ["sessionid"],
}


def parse(path: Path) -> tuple[list[dict], list[str]]:
    """解析 Netscape cookies.txt；返回 (条目, 告警)。"""
    entries: list[dict] = []
    warns: list[str] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip("\n")
        if not line.strip():
            continue
        http_only = line.startswith("#HttpOnly_")
        if http_only:
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) < 7:
            # 常见错误：从 DevTools 手抄时用空格分隔，或复制时把 Tab 变成了空格
            warns.append(f"第 {lineno} 行不是 7 个 Tab 分隔字段（实际 {len(fields)} 个），已跳过")
            continue
        domain, flag, path_, secure, expires, name, value = fields[:7]
        try:
            exp = int(float(expires))
        except ValueError:
            exp = 0
        entries.append({
            "domain": domain,
            "include_sub": flag.upper() == "TRUE",
            "path": path_,
            "secure": secure.upper() == "TRUE",
            "expires": exp,
            "name": name,
            "value_len": len(value),
            "http_only": http_only,
        })
    return entries, warns


def main() -> int:
    ap = argparse.ArgumentParser(description="检查 cookies.txt 是否可用于 yt-dlp")
    ap.add_argument("cookies", help="Netscape 格式 cookies.txt")
    ap.add_argument("--domain", default="bilibili.com", help="目标站点域名（默认 bilibili.com）")
    ap.add_argument("--require", default="", help="必须存在的 cookie 名，逗号分隔；留空用内置默认值")
    args = ap.parse_args()

    path = Path(args.cookies).expanduser()
    if not path.is_file():
        print(json.dumps({"ok": False, "error": f"文件不存在：{path}"}, ensure_ascii=False))
        return 2

    entries, warns = parse(path)
    if not entries:
        print(json.dumps({
            "ok": False, "error": "没有解析到任何 cookie 条目",
            "hints": [
                "确认文件是 Netscape 格式（首行通常是 # Netscape HTTP Cookie File）",
                "用扩展导出时选 Export / Netscape 格式，不要手抄",
            ],
            "warnings": warns,
        }, ensure_ascii=False))
        return 2

    root = args.domain.lstrip(".")
    related = [e for e in entries if e["domain"].lstrip(".").endswith(root)]

    required = [r.strip() for r in args.require.split(",") if r.strip()]
    if not required:
        for key, names in REQUIRED_DEFAULTS.items():
            if root.endswith(key):
                required = names
                break

    now = int(time.time())
    present = {e["name"] for e in related}
    missing = [r for r in required if r not in present]
    expired = [e["name"] for e in related if 0 < e["expires"] <= now]
    session = [e["name"] for e in related if e["expires"] == 0]

    # SESSDATA 这类登录凭证的有效期决定这份文件能用多久
    lifetimes = [e["expires"] - now for e in related if e["expires"] > now]
    expires_in_days = round(min(lifetimes) / 86400, 1) if lifetimes else None

    ok = not missing and bool(related)
    result = {
        "ok": ok,
        "file": str(path),
        "total_entries": len(entries),
        "domain_entries": len(related),
        "domains": sorted({e["domain"] for e in related})[:12],
        "required": required,
        "missing": missing,
        "expired": expired[:10],
        "session_cookies": session[:10],
        "earliest_expiry_days": expires_in_days,
        "warnings": warns[:10],
    }
    if not ok:
        result["hints"] = [
            "缺关键 cookie 通常意味着导出时没登录，或只导了当前页面子域",
            "在 bilibili.com 首页登录后重新导出，并确认包含 .bilibili.com 整个域",
        ]
    if expires_in_days is not None and expires_in_days < 1:
        result["hints"] = result.get("hints", []) + ["有 cookie 在 24 小时内过期，重新导出再用"]

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if ok else 3


if __name__ == "__main__":
    sys.exit(main())
