#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按标题给收藏的视频分类（纯本地规则，不花 token、不要模型）。

收藏夹内容很杂，蒸馏之前先按标题大致归堆，同类放一起，之后可以整类排队跑。

用法:
    python3 scripts/classify.py            # 给收藏缓存补上分类（已分过的不动）
    python3 scripts/classify.py --force    # 全部重分
    python3 scripts/classify.py --dry      # 只看分布，不写文件
    python3 scripts/classify.py --title "xxx"   # 单条试算

输出: ~/.video-workbench/douyin_favs.json 里每条多一个 "cat" 字段。
"""
import argparse
import json
import os
import re
import sys

WB_DIR = os.path.join(os.path.expanduser("~"), ".video-workbench")
FAVS = os.path.join(WB_DIR, "douyin_favs.json")

# 分类顺序 = 优先级：分数相同时，排前面的赢
# (分类名, [(关键词, 权重), ...])
RULES = [
    ("跨境电商", [
        ("跨境", 4), ("独立站", 4), ("亚马逊", 4), ("amazon", 4), ("shopify", 4),
        ("shopline", 3), ("temu", 3), ("listing", 3), ("选品", 3), ("上架", 3),
        ("外贸", 3), ("电商", 3), ("跨境电商", 5), ("wordpress", 2), ("收款", 2),
        ("支付", 2), ("物流", 2), ("海外仓", 3), ("千亿", 3), ("商机", 3),
        ("市场", 1), ("创业", 2), ("落地", 1),
    ]),
    ("英语学习", [
        ("英语", 4), ("english", 4), ("口语", 3), ("听力", 3), ("单词", 3),
        ("外刊", 3), ("音标", 3), ("发音", 3), ("连读", 3), ("跟读", 3),
        ("中英", 2), ("双语", 2), ("英剧", 3), ("雅思", 3), ("托福", 3),
        ("六级", 3), ("四级", 3), ("翻译", 2), ("语感", 2), ("纯英", 4),
        ("播客", 1), ("shadowing", 3), ("英Talk", 4),
    ]),
    ("健身与体态", [
        ("健身", 4), ("训练", 3), ("肌肉", 3), ("增肌", 4), ("减脂", 4),
        ("练背", 4), ("练腿", 4), ("肩", 2), ("背部", 3), ("腹", 2),
        ("手臂", 3), ("胸肌", 3), ("体态", 3), ("私教", 3), ("哑铃", 3),
        ("徒手", 2), ("居家锻炼", 4), ("拉伸", 3), ("深蹲", 3), ("核心", 2),
        ("身材", 2), ("跟练", 3),
    ]),
    ("求职与升学", [
        ("实习", 4), ("求职", 4), ("简历", 4), ("offer", 3), ("校招", 4),
        ("面试", 3), ("就业", 3), ("大学生", 3), ("应届", 3), ("考研", 4),
        ("保研", 4), ("竞赛", 3), ("论文", 3), ("开题", 3), ("答辩", 3),
        ("留学", 3), ("专业选择", 3), ("规划", 1), ("大二", 3), ("暑期", 2),
    ]),
    ("编程与技术", [
        ("github", 4), ("程序员", 4), ("前端", 4), ("后端", 4), ("代码", 3),
        ("编程", 4), ("开发", 2), ("root", 4), ("刷机", 4), ("插件", 3),
        ("python", 3), ("ui", 1), ("建站", 3), ("网站", 2), ("vibecoding", 3),
        ("个人主页", 3), ("换装插件", 3), ("数字人", 2), ("部署", 2),
    ]),
    ("AI 与工具", [
        ("ai", 3), ("deepseek", 5), ("codex", 4), ("claude", 4), ("gpt", 4),
        ("agent", 3), ("智能体", 4), ("大模型", 4), ("提示词", 4), ("prompt", 3),
        ("skill", 2), ("harness", 4), ("自动化", 2), ("rpa", 3), ("工具箱", 2),
        ("变现", 3), ("工作流", 2), ("工具", 1), ("豆包", 3), ("opus", 2),
    ]),
    ("情感与沟通", [
        ("情感", 4), ("恋爱", 4), ("脱单", 4), ("追女生", 5), ("尬聊", 5),
        ("聊天", 3), ("约会", 4), ("爱情", 3), ("婚姻", 3), ("喜欢", 2),
        ("分手", 3), ("暧昧", 4), ("相处", 2), ("吊桥效应", 4),
    ]),
    ("认知与心理", [
        ("认知", 4), ("思维", 3), ("心理", 3), ("哲学", 4), ("成长", 3),
        ("自我", 2), ("复盘", 3), ("自律", 3), ("执行", 2), ("迷茫", 4),
        ("意义", 2), ("幸福", 3), ("孤独", 3), ("朋友", 2), ("离别", 3),
        ("死亡", 2), ("荣格", 4), ("阶级", 3), ("审美", 3), ("情绪", 2),
        ("人性", 3), ("命运", 2), ("虚无", 4), ("动力", 2), ("差距", 2),
        ("文化冲击", 3), ("社会的阴暗面", 3), ("五件事", 2), ("黄金阶段", 3),
        ("年轻人", 2), ("投资", 2), ("生命", 2), ("布迪厄", 4),
    ]),
    ("表达与写作", [
        ("演讲", 4), ("表达", 4), ("写作", 4), ("随笔", 4), ("作文", 3),
        ("口才", 4), ("讲故事", 3), ("文案", 3), ("沟通", 2), ("下笔", 3),
    ]),
    ("办公与效率", [
        ("ppt", 4), ("excel", 4), ("word", 3), ("办公", 3), ("obsidian", 3),
        ("notion", 3), ("笔记", 2), ("模板", 3), ("汇报", 3), ("知识库", 3),
        ("效率", 2), ("kpi", 2),
    ]),
    ("生活与娱乐", [
        ("电影", 3), ("剧", 2), ("合集", 3), ("娱乐", 3), ("搞笑", 3),
        ("万万没想到", 4), ("飙车", 3), ("动漫", 3), ("vlog", 2), ("旅行", 2),
        ("旅行", 2), ("美食", 3), ("调休", 3), ("放假", 2), ("青春", 2),
        ("回忆", 2), ("人生副本", 3), ("生活", 2), ("片段", 2),
    ]),
]
OTHER = "其他"

_ASCII = re.compile(r"[a-z0-9]")


def _norm(text):
    return (text or "").lower().replace("＋", "+")


def score_title(title):
    """返回 {分类: 分数}。"""
    t = _norm(title)
    scores = {}
    for cat, kws in RULES:
        s = 0
        for kw, w in kws:
            k = kw.lower()
            if not k:
                continue
            if _ASCII.search(k):
                # 英文词按词边界，避免 "ai" 命中 "said"
                if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", t):
                    s += w
            elif k in t:
                s += w
        if s:
            scores[cat] = s
    return scores


def classify(title):
    """返回 (分类, 分数dict)。"""
    scores = score_title(title)
    if not scores:
        return OTHER, scores
    best = max(scores.values())
    # 分数相同按 RULES 顺序
    for cat, _ in RULES:
        if scores.get(cat) == best:
            return cat, scores
    return OTHER, scores


def load(path=FAVS):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"items": {}}


def annotate(force=False, dry=False, path=FAVS):
    data = load(path)
    items = data.get("items") or {}
    changed = 0
    dist = {}
    for k, it in items.items():
        if not isinstance(it, dict):
            continue
        if it.get("cat") and not force:
            cat = it["cat"]
        else:
            cat, scores = classify(it.get("title") or "")
            it["cat"] = cat
            it["cat_scores"] = dict(sorted(scores.items(), key=lambda x: -x[1])[:3])
            changed += 1
        dist[cat] = dist.get(cat, 0) + 1
    if changed and not dry:
        data["cats_updated"] = __import__("time").strftime("%Y-%m-%d %H:%M:%S")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    order = [c for c, _ in RULES] + [OTHER]
    dist = {c: dist[c] for c in order if c in dist}
    return {"ok": True, "total": len(items), "changed": changed,
            "dist": dist, "dry": dry}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="已分过的也重分")
    ap.add_argument("--dry", action="store_true", help="不写文件")
    ap.add_argument("--title", default="", help="只试算这一条")
    ap.add_argument("--path", default=FAVS)
    args = ap.parse_args()
    if args.title:
        cat, scores = classify(args.title)
        print(json.dumps({"title": args.title, "cat": cat,
                          "scores": dict(sorted(scores.items(), key=lambda x: -x[1]))},
                         ensure_ascii=False, indent=2))
        return
    r = annotate(force=args.force, dry=args.dry, path=args.path)
    print(json.dumps(r, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
