#!/usr/bin/env python3
"""重建 Obsidian 视频笔记索引：按分类分组，同类放一起。

用法: python3 scripts/rebuild_index.py
读 .env 里的 OBSIDIAN_VAULT / OBSIDIAN_SUBDIR，扫该目录下的笔记，重写 00 视频笔记索引.md。
"""
import io
import os
import re
import sys
import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_env():
    p = os.path.join(ROOT, ".env")
    if os.path.exists(p):
        for line in io.open(p, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())


def field(md, name):
    m = re.search(r"^%s:\s*(.*)$" % name, md, re.M)
    return (m.group(1).strip() if m else "")


def main():
    load_env()
    vault = os.environ.get("OBSIDIAN_VAULT", "")
    sub = os.environ.get("OBSIDIAN_SUBDIR", "")
    out_dir = os.path.join(vault, sub)
    if not os.path.isdir(out_dir):
        sys.exit("找不到笔记目录: " + out_dir)

    notes, skipped = [], []
    for fn in sorted(os.listdir(out_dir)):
        if not fn.endswith(".md") or fn.startswith("00 ") or fn.startswith("_"):
            continue
        path = os.path.join(out_dir, fn)
        md = io.open(path, encoding="utf-8").read()
        stem = fn[:-3]
        cat = field(md, "分类") or "未分类"
        status = field(md, "status") or ""
        title = field(md, "title") or stem
        if status == "无语音":
            skipped.append((cat, stem, title))
        else:
            notes.append((cat, stem, title, status))

    groups = {}
    for cat, stem, title, status in notes:
        groups.setdefault(cat, []).append((stem, title, status))
    order = sorted(groups, key=lambda c: (-len(groups[c]), c))

    today = datetime.date.today().isoformat()
    lines = [
        "---",
        "type: 地图",
        "title: 视频笔记 · 索引",
        "description: 所有视频蒸馏笔记的总目录，按分类归堆。想看某个视频学过什么、或找某个主题的视频笔记时读这里。",
        "aliases: [视频笔记, 视频蒸馏, 视频索引, 视频总结]",
        "tags: [地图, 视频笔记]",
        "updated: " + today,
        "status: 已蒸馏",
        "---",
        "",
        "# 视频笔记索引",
        "",
        "视频 → 蒸馏笔记的入口，**同类放在一起**。笔记按「结论前置 + 什么时候会失效」写，原文留在 `_原文/`。",
        "",
        "共 %d 篇笔记，%d 个分类%s。" % (
            len(notes), len(order),
            ("；另有 %d 条无人声（只有画面/音乐）单独列出" % len(skipped)) if skipped else ""),
        "",
    ]
    for cat in order:
        rows = groups[cat]
        lines.append("## %s（%d）" % (cat, len(rows)))
        lines.append("")
        lines.append("| 笔记 | 状态 |")
        lines.append("|---|---|")
        for stem, title, status in sorted(rows, key=lambda r: r[0]):
            lines.append("| [[%s]] | %s |" % (stem, status or "已蒸馏"))
        lines.append("")

    if skipped:
        lines.append("## 无人声（只有画面/音乐，未蒸馏）")
        lines.append("")
        lines.append("| 视频 | 分类 |")
        lines.append("|---|---|")
        for cat, stem, title in sorted(skipped, key=lambda r: r[0]):
            lines.append("| [[%s]] | %s |" % (stem, cat))
        lines.append("")

    path = os.path.join(out_dir, "00 视频笔记索引.md")
    io.open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("已重建: %s（%d 篇 / %d 类 / 无人声 %d）" % (path, len(notes), len(order), len(skipped)))


if __name__ == "__main__":
    main()
