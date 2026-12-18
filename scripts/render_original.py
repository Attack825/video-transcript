#!/usr/bin/env python3
"""把 transcript.txt 渲染成 Markdown 的「原文」片段，并自检逐字保真。

为什么需要它：ASR 每片通常返回一整段上千字，直接贴进笔记不可读；而人工「整理」
原文时最容易犯的错是顺手改字（补标点、改错别字、合并口癖），那就毁掉了原文的可核查性。
所以切段交给脚本、改动零容忍，并且输出时自检一遍：去掉空白后必须与源文件逐字相同。

用法:
    python render_original.py <transcript.txt> [--meta meta.json] [--chunk 260]
                               [--total-seconds 384.8] [--target 220] [--out 片段.md]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SENT_END = "。！？!?；;"


def split_sentences(text: str) -> list[str]:
    """按中英文句末标点切句，标点留在句子里（不丢字符，也不新增字符）。"""
    out: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        buf.append(ch)
        if ch in SENT_END:
            out.append("".join(buf))
            buf = []
        elif ch == "." and (i + 1 >= n or text[i + 1] in " \n"):
            out.append("".join(buf))
            buf = []
        i += 1
    if buf:
        out.append("".join(buf))
    return [s.strip() for s in out if s.strip()]


def to_paras(text: str, target: int) -> list[str]:
    paras: list[str] = []
    buf: list[str] = []
    size = 0
    for sent in split_sentences(text):
        buf.append(sent)
        size += len(sent)
        if size >= target:
            paras.append("".join(buf))
            buf, size = [], 0
    if buf:
        paras.append("".join(buf))
    return paras


def mmss(sec: float) -> str:
    # 超过 1 小时要进位到 h:mm:ss，否则 4 小时的片子会写成 "234:00" 这种假时间
    total = int(sec)
    h, m, s = total // 3600, (total % 3600) // 60, total % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def extract_original_section(md_text: str, heading: str) -> str | None:
    """从成品 Markdown 里取出原文节的正文（丢掉标题行、引用行与空白）。"""
    lines = md_text.split("\n")
    start = None
    level = heading.split(" ")[0] + " "          # '## '
    for i, ln in enumerate(lines):
        if ln.strip() == heading.strip():
            start = i + 1
            break
    if start is None:
        return None
    body: list[str] = []
    for ln in lines[start:]:
        stripped = ln.strip()
        if stripped.startswith(level):
            break                                # 遇到同级下一个标题就收工
        if not stripped or stripped.startswith(("#", ">")):
            continue
        if stripped in ("---", "***", "___"):
            continue                             # 分隔线不是正文
        body.append(ln)
    return "".join(body)


def _compare(src: str, out: str) -> tuple[bool, str]:
    a = re.sub(r"\s", "", src)
    b = re.sub(r"\s", "", out)
    if a == b:
        return True, ""
    n = min(len(a), len(b))
    pos = next((i for i in range(n) if a[i] != b[i]), n)
    return False, f"第 {pos} 个非空白字符起不一致｜源：{a[pos:pos + 40]!r}｜实际：{b[pos:pos + 40]!r}"


def main() -> int:
    ap = argparse.ArgumentParser(description="把转写文本渲染成 Markdown 原文片段并校验保真")
    ap.add_argument("transcript", help="video_transcript.py 产出的 transcript.txt")
    ap.add_argument("--meta", default="", help="同目录的 meta.json，用来自动取时长")
    ap.add_argument("--chunk", type=int, default=260, help="ASR 切片秒数（默认 260）")
    ap.add_argument("--total-seconds", type=float, default=0.0, help="总时长；给了 meta 就可不填")
    ap.add_argument("--target", type=int, default=220, help="每段目标字数（默认 220）")
    ap.add_argument("--heading", default="## 原文", help="片段一级标题")
    ap.add_argument("--note", default="", help="标题下的说明行，留空则用默认说明")
    ap.add_argument("--out", default="", help="输出路径；留空则打印到 stdout")
    ap.add_argument("--verify", default="",
                    help="只校验：从该成品 Markdown 取出原文节，与 transcript 逐字比对")
    args = ap.parse_args()

    src_path = Path(args.transcript)
    raw = src_path.read_text(encoding="utf-8").strip()
    chunks = [c.strip() for c in raw.split("\n\n") if c.strip()]
    if not chunks:
        print(json.dumps({"ok": False, "error": "transcript 为空"}, ensure_ascii=False))
        return 2

    # 校验模式：检查交付物里的原文有没有被改动
    if args.verify:
        md = Path(args.verify).read_text(encoding="utf-8")
        section = extract_original_section(md, args.heading)
        if section is None:
            print(json.dumps({"ok": False, "error": f"在 {args.verify} 里找不到标题 {args.heading}"},
                             ensure_ascii=False))
            return 2
        ok, detail = _compare(raw, section)
        print(json.dumps({"ok": ok, "verbatim": ok, "mode": "verify",
                          "chars": len(re.sub(r"\s", "", raw)),
                          "detail": detail}, ensure_ascii=False))
        return 0 if ok else 3

    total = args.total_seconds
    if not total and args.meta:
        meta_path = Path(args.meta)
        if meta_path.is_file():
            total = float(json.loads(meta_path.read_text(encoding="utf-8")).get("duration_seconds") or 0)
    if not total:
        total = len(chunks) * args.chunk

    note = args.note or (
        f"以下为 ASR 转写结果，共 {len(chunks)} 片"
        + (f"（分片边界 {mmss(args.chunk)}）" if len(chunks) > 1 else "")
        + "。切段只插入换行，**未改动任何文字**；中英夹杂处的英文术语保持转写原样。"
    )

    lines = [args.heading, "", f"> {note}", ""]
    for i, chunk in enumerate(chunks):
        start = i * args.chunk
        end = min(total, (i + 1) * args.chunk)
        if len(chunks) > 1:
            lines.append(f"### 第{i+1}片 · {mmss(start)}–{mmss(end)}")
            lines.append("")
        for para in to_paras(chunk, args.target):
            lines.append(para)
            lines.append("")
    fragment = "\n".join(lines).rstrip() + "\n"

    # 保真自检：去掉所有空白后逐字比较
    body_lines = [
        ln for ln in fragment.split("\n")
        if ln.strip() and not ln.startswith(("#", ">"))
    ]
    verbatim, detail = _compare(raw, "".join(body_lines))
    if not verbatim:
        print(json.dumps({"ok": False, "verbatim": False, "detail": detail}, ensure_ascii=False))
        return 3

    if args.out:
        Path(args.out).write_text(fragment, encoding="utf-8")
        target = args.out
    else:
        sys.stdout.write(fragment)
        target = "-"

    print(json.dumps({
        "ok": True, "verbatim": True,
        "chunks": len(chunks),
        "paragraphs": sum(1 for ln in fragment.split("\n") if ln.strip() and not ln.startswith(("#", ">"))),
        "chars": len(re.sub(r"\s", "", raw)),
        "out": target,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
