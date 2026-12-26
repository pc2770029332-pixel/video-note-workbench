#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把蒸馏笔记写进 Obsidian 库，并维护索引和地图清单。

用法:
    python3 publish.py <笔记.md> [--transcript=转写.txt] [--title=视频标题]

环境变量:
    OBSIDIAN_VAULT   库根目录（默认 ~/知识库/AI 知识库）
    OBSIDIAN_SUBDIR  存放目录（默认 "06 文档与内容/视频蒸馏"）

做的事:
  1. 笔记 → <库>/<subdir>/<标题>.md
  2. 转写稿 → <库>/<subdir>/_原文/<标题> 转写.md（笔记里加双链，能回溯原话）
  3. 在 subdir/00 视频笔记索引.md 里补一行
  4. 在 <库>/06 文档与内容/00 地图.md 的笔记清单表格里补一行（已有就跳过）

幂等：重复跑不会产生重复行，只更新文件内容。
"""
import os
import re
import sys
import datetime
import shutil

DEFAULT_VAULT = os.path.join(os.path.expanduser("~"), "知识库/AI 知识库")
DEFAULT_SUBDIR = "06 文档与内容/视频蒸馏"


def load_env():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and v and not os.environ.get(k):
                os.environ[k] = v


def safe_name(title):
    t = re.sub(r"\s+", "", (title or "").split("#")[0])
    t = re.sub(r"[^\w\u4e00-\u9fff]+", "-", t).strip("-")
    return t[:60] or "未命名视频"


def frontmatter_get(text, key):
    m = re.search(r"(?m)^%s:\s*(.+)$" % re.escape(key), text)
    return m.group(1).strip() if m else ""


def ensure_transcript_link(note_text, link_target):
    """在笔记末尾加「完整转写」双链（已经有了就不动）。"""
    if f"[[{link_target}]]" in note_text:
        return note_text
    block = (
        "\n\n---\n\n## 完整转写\n\n"
        f"逐句原文（带时间戳，可回溯核对）：[[{link_target}]]\n"
    )
    return note_text.rstrip() + block


def add_row_once(path, row, header_marker, table_header, table_sep):
    """在 Markdown 表格末尾补一行。同一篇笔记只保留最新的一行（旧行先删）。"""
    text = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    links = re.findall(r"\[\[[^\]]+\]\]", row)
    if links and text:
        lines = text.splitlines(keepends=True)
        kept = [l for l in lines
                if not (l.startswith("|") and any(k in l for k in links))]
        if len(kept) != len(lines):
            text = "".join(kept)
            open(path, "w", encoding="utf-8").write(text)
    if row.strip() in text:
        return False
    if header_marker and header_marker not in text:
        return False
    if table_header in text:
        # 找到表格最后一行，追加在它后面
        idx = text.index(table_header)
        end = text.find("\n\n", idx)
        if end == -1:
            end = len(text)
        text = text[:end].rstrip("\n") + "\n" + row + text[end:]
    else:
        text = text.rstrip() + "\n\n" + table_header + "\n" + table_sep + "\n" + row + "\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return True


def scene_text(note_text):
    """从笔记里抠一句"什么时候该读这篇"，用于地图清单。优先取适用场景第一条。"""
    m = re.search(r"##\s*适用场景\s*\n+([-*]\s*.+)", note_text)
    if m:
        line = re.sub(r"^[-*]\s*", "", m.group(1)).strip()
        line = re.sub(r"[*`\[\]]", "", line)
        if line and "待补" not in line:
            return line[:34] + ("…" if len(line) > 34 else "")
    desc = frontmatter_get(note_text, "description")
    desc = re.sub(r"^【必填】", "", desc).strip()
    if not desc:
        return ""
    cut = re.sub(r"#\S+", "", desc)                 # 去掉 #话题 标签
    cut = re.sub(r"\s+", " ", cut).strip()
    cut = re.split(r"[。；;]", cut)[0]
    if "转写骨架" in cut or "未蒸馏" in cut or not cut:
        return "想快速了解这个视频讲了什么时读（{0}）".format("待蒸馏" if "骨架" in desc else "已在库")
    return cut[:34] + ("…" if len(cut) > 34 else "")


def main():
    load_env()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {}
    for a in sys.argv[1:]:
        if a.startswith("--"):
            k, _, v = a[2:].partition("=")
            flags[k] = v

    if not args:
        print(__doc__)
        sys.exit(1)

    note_src = args[0]
    if not os.path.exists(note_src):
        print(f"笔记不存在: {note_src}", file=sys.stderr)
        sys.exit(1)

    vault = os.environ.get("OBSIDIAN_VAULT", DEFAULT_VAULT)
    subdir = os.environ.get("OBSIDIAN_SUBDIR", DEFAULT_SUBDIR)
    if not os.path.isdir(vault):
        print(f"Obsidian 库不存在: {vault}（去设置里改 OBSIDIAN_VAULT）", file=sys.stderr)
        sys.exit(1)

    note_text = open(note_src, encoding="utf-8").read()
    title = flags.get("title") or frontmatter_get(note_text, "title") or "未命名视频"
    stem = safe_name(title)

    out_dir = os.path.join(vault, subdir)
    raw_dir = os.path.join(out_dir, "_原文")
    os.makedirs(raw_dir, exist_ok=True)

    # 1) 转写稿先落盘，笔记里才能双链
    raw_target = f"_原文/{stem} 转写"
    transcript = flags.get("transcript")
    if transcript and os.path.exists(transcript):
        raw_dst = os.path.join(raw_dir, f"{stem} 转写.md")
        head = (
            "---\n"
            "type: 转写\n"
            f"title: {title} · 完整转写\n"
            f'description: {title} 的逐句原文，带时间戳。要核对笔记里的原话引用时读这篇。\n'
            f"aliases: [{stem} 原文, {stem} 转写]\n"
            "tags: [转写, 视频笔记]\n"
            f"updated: {datetime.date.today().isoformat()}\n"
            "status: 已蒸馏\n"
            f"source: {os.path.basename(transcript)}\n"
            "---\n\n"
            f"# {title} · 完整转写\n\n> 时间戳格式 `[起点 -> 终点]`，用于回到视频核对原话。\n\n"
        )
        body = open(transcript, encoding="utf-8").read()
        with open(raw_dst, "w", encoding="utf-8") as f:
            f.write(head + body + "\n")

    # 2) 笔记正文（补双链 + 更新时间）
    note_text = ensure_transcript_link(note_text, raw_target)
    today = datetime.date.today().isoformat()
    if re.search(r"(?m)^updated:.*$", note_text):
        note_text = re.sub(r"(?m)^updated:.*$", f"updated: {today}", note_text, count=1)
    note_dst = os.path.join(out_dir, f"{stem}.md")
    with open(note_dst, "w", encoding="utf-8") as f:
        f.write(note_text)

    # 3) 子目录索引
    index_path = os.path.join(out_dir, "00 视频笔记索引.md")
    today_cn = today
    idx_head = (
        "---\n"
        "type: 地图\n"
        "title: 视频笔记 · 索引\n"
        "description: 所有视频蒸馏笔记的总目录。想看某个视频学过什么、或找某个主题的视频笔记时读这里。\n"
        "aliases: [视频笔记, 视频蒸馏, 视频索引, 视频总结]\n"
        "tags: [地图, 视频笔记]\n"
        f"updated: {today_cn}\n"
        "status: 已蒸馏\n"
        "---\n\n"
        "# 视频笔记索引\n\n"
        "视频 → 蒸馏笔记的入口。笔记按「结论前置 + 什么时候会失效」写，原文留在 `_原文/`。\n\n"
        "| 视频 | 笔记 | 日期 |\n|---|---|---|\n"
    )
    if not os.path.exists(index_path):
        open(index_path, "w", encoding="utf-8").write(idx_head)
    add_row_once(
        index_path,
        f"| {title} | [[{stem}]] | {today_cn} |",
        "视频笔记索引",
        "| 视频 | 笔记 | 日期 |",
        "|---|---|---|",
    )

    # 4) 06 地图的笔记清单
    map_path = os.path.join(vault, "06 文档与内容", "00 地图.md")
    scen = scene_text(note_text) or "看这个视频学到的东西"
    if os.path.exists(map_path):
        add_row_once(
            map_path,
            f"| [[{stem}]] | {scen} | ✅ |",
            "笔记清单",
            "| 笔记 | 什么时候读 | 状态 |",
            "|---|---|---|",
        )

    print(f"已写入: {note_dst}")
    print(f"原文:   {os.path.join(raw_dir, stem + ' 转写.md')}")
    print(f"@@PUBLISHED {note_dst}")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print(f"❌ {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
