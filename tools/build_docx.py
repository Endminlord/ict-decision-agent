#!/usr/bin/env python3
"""从当前公开 Markdown 生成阅读版 Word；比赛提交件应使用经核验的正式 ZIP。"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {
    "design": ("开发设计文档", "01-开发设计文档.md", "docs/architecture.md", "docs/december-validation.md"),
    "nexent": ("Nexent 平台智能体设计说明", "02-Nexent平台智能体设计说明.md", "docs/architecture.md"),
}


def plain(text: str) -> str:
    """保留链接的名称和目标；去掉段内 Markdown 排版标记。"""
    return re.sub(r"!?(\[([^\]]+)\])\(([^)]+)\)", r"\2（\3）", text).replace("**", "").replace(chr(96), "")


def append_md(document, source: Path) -> None:
    lines = source.read_text(encoding="utf-8").splitlines()
    i = 0
    code = False
    while i < len(lines):
        raw = lines[i]
        i += 1
        if raw.lstrip().startswith(chr(96) * 3):
            code = not code
            continue
        if code:
            document.add_paragraph(raw)
            continue
        s = raw.strip()
        if not s or s in ("---", "***"):
            continue
        if s.startswith("|") and i < len(lines) and re.fullmatch(r"[\s:|\-]+", lines[i]):
            rows = [[plain(c.strip()) for c in s.strip("|").split("|")]]
            i += 1
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([plain(c.strip()) for c in lines[i].strip().strip("|").split("|")])
                i += 1
            table = document.add_table(rows=len(rows), cols=max(map(len, rows)))
            table.style = "Light Grid Accent 1"
            for r, values in enumerate(rows):
                for c, value in enumerate(values):
                    table.cell(r, c).text = value
            continue
        heading = re.match(r"^(#{1,5})\s+(.+)$", s)
        if heading:
            document.add_heading(plain(heading[2]), level=len(heading[1]))
        elif s.startswith(("- ", "* ")):
            document.add_paragraph(plain(s[2:]), style="List Bullet")
        elif re.match(r"^\d+\.\s+", s):
            document.add_paragraph(plain(re.sub(r"^\d+\.\s+", "", s)), style="List Number")
        else:
            document.add_paragraph(plain(s.lstrip("> ")))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kind", choices=tuple(SOURCES), default="design")
    ap.add_argument("--out", type=Path, metavar="新文件.docx", help="新建输出文件；不会覆盖已有文件。")
    args = ap.parse_args()
    if args.out is None:
        print("当前公开 Word：01-开发设计文档.docx、02-Nexent平台智能体设计说明.docx。")
        print("需要从最新 Markdown 生成阅读副本时，指定 --kind design|nexent --out 新文件.docx。默认不写文件。")
        return 0
    out = args.out.expanduser()
    if out.suffix.lower() != ".docx":
        ap.error("--out 须为 .docx 文件")
    if out.exists() or out.is_symlink():
        ap.error("目标已存在，请指定新的文件名")
    try:
        from docx import Document
    except ImportError:
        ap.error("生成阅读副本需要 python-docx；也可直接使用仓库已核验的 Word。")
    title, *paths = SOURCES[args.kind]
    doc = Document()
    doc.core_properties.title = title
    doc.core_properties.author = "ICT Project"
    doc.core_properties.last_modified_by = "ICT Project"
    doc.add_paragraph("华为 ICT 大赛 · 赛题 3 · 公开仓库阅读版")
    for idx, rel in enumerate(paths):
        if idx:
            doc.add_page_break()
        append_md(doc, ROOT / rel)
    out.parent.mkdir(parents=True, exist_ok=True)
    # x 模式保证目标同时被另一个进程创建时也不覆盖它。
    try:
        with out.open("xb") as handle:
            doc.save(handle)
    except FileExistsError:
        ap.error("目标已存在，请指定新的文件名")
    print(f"已从当前仓库生成阅读版：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
