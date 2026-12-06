#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""蒸馏：把带时间戳的转写稿变成一篇能直接用的 Obsidian 笔记。

用法:
    python3 distill.py <转写.txt> <输出.md> [标题] [--source 来源] [--duration 时长]

产出结构照库内《视频转笔记：蒸馏而不是摘要》的规定：
    结论前置 → 适用场景 → 方法论（每条必须带"什么时候会失效"）→ 术语表 → 原文

模型配置（写在 .env）:
    DISTILL_PROVIDER   auto | siliconflow | openai | rules
                       auto = 先试模型，不通就 rules 降级，不中断流程
    DISTILL_MODEL      默认 deepseek-ai/DeepSeek-V4.1-Flash
    DISTILL_BASE_URL   走别的 OpenAI 兼容服务时填
    DISTILL_API_KEY    该服务的 key；留空则用 SILICONFLOW_API_KEY

rules 降级：不调模型，按信息密度抽关键句 + 术语统计，出骨架笔记（status: 待蒸馏）。
"""
import os
import re
import sys
import time
import json
import datetime
import collections
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHUNK_CHARS = 6000

STOPWORDS = set("""
的 了 是 在 和 就 都 也 还 有 我 你 他 她 它 们 这 那 个 上 下 里 中 说 会 要 能 可能 可以 一个 什么 怎么
因为 所以 但是 如果 就是 不是 没有 这个 那个 我们 你们 他们 自己 时候 现在 其实 然后 这样 那样
非常 特别 一定 应该 已经 一样 知道 觉得 认为 东西 事情 问题 地方 感觉 起来 出来 过来 真实
""".split())


def load_env():
    path = os.path.join(ROOT, ".env")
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


# 预设：DISTILL_PROVIDER 填这些名字，就不用自己记地址和模型名
PRESETS = {
    "siliconflow": ("https://api.siliconflow.cn/v1", "deepseek-ai/DeepSeek-V4.1-Flash"),
    "zhipu":       ("https://open.bigmodel.cn/api/paas/v4", "glm-4.7-flash"),
    "deepseek":    ("https://api.deepseek.com/v1", "deepseek-chat"),
    "ollama":      ("http://localhost:11434/v1", "qwen2.5:7b"),
}


def provider_config():
    load_env()
    provider = (os.environ.get("DISTILL_PROVIDER") or "auto").strip().lower()
    preset = PRESETS.get(provider)
    model = os.environ.get("DISTILL_MODEL") or (preset[1] if preset else "deepseek-ai/DeepSeek-V4.1-Flash")
    base = (os.environ.get("DISTILL_BASE_URL") or "").strip()
    key = (os.environ.get("DISTILL_API_KEY") or os.environ.get("SILICONFLOW_API_KEY") or "").strip()
    if not base:
        base = preset[0] if preset else "https://api.siliconflow.cn/v1"
    if provider == "ollama" and not os.environ.get("DISTILL_API_KEY"):
        key = "ollama"          # 本地 ollama 不校验 key，给个占位
    return provider, base.rstrip("/"), key, model


def _max_tokens(default=4096):
    """推理型模型会先吃一堆 reasoning token，可用 DISTILL_MAX_TOKENS 调大。"""
    try:
        return max(64, int(os.environ.get("DISTILL_MAX_TOKENS") or default))
    except Exception:
        return default


def chat(base, key, model, messages, max_tokens=None, temperature=0.3, retries=3):
    max_tokens = max_tokens or _max_tokens()
    url = base + "/chat/completions"
    payload = {"model": model, "messages": messages,
               "max_tokens": max_tokens, "temperature": temperature}
    last = ""
    for attempt in range(1, retries + 1):
        try:
            r = requests.post(url, headers={"Authorization": "Bearer " + key,
                                            "Content-Type": "application/json"},
                              json=payload, timeout=300)
            if r.status_code == 200:
                data = r.json()
                ch = (data.get("choices") or [{}])[0]
                content = ((ch.get("message") or {}).get("content") or "").strip()
                if content:
                    return content
                # 推理型模型会把预算烧在 reasoning 上，正文被截成空
                finish = ch.get("finish_reason") or "?"
                last = "返回空内容（finish_reason=%s，已用 %s token）" % (
                    finish, (data.get("usage") or {}).get("completion_tokens"))
                if finish == "length" and payload["max_tokens"] < 32768:
                    payload["max_tokens"] = min(payload["max_tokens"] * 2, 32768)
                    last += " → 提高上限到 %d 重试" % payload["max_tokens"]
            body = r.text[:300]
            if r.status_code in (401, 402, 403):
                raise PermissionError("HTTP %d: %s" % (r.status_code, body))
            last = "HTTP %d: %s" % (r.status_code, body)
        except requests.RequestException as exc:
            last = "%s: %s" % (type(exc).__name__, exc)
        if attempt < retries:
            time.sleep(2 * attempt)
    raise RuntimeError(last or "未知错误")


def probe(base, key, model):
    """只看端点是否通、key 是否有效；不判断正文内容——
    推理型模型在极小 max_tokens 下正文会是空的，不代表不可用。"""
    if not key:
        return False, "没有配置 API Key"
    try:
        r = requests.post(base + "/chat/completions",
                          headers={"Authorization": "Bearer " + key,
                                   "Content-Type": "application/json"},
                          json={"model": model,
                                "messages": [{"role": "user", "content": "hi"}],
                                "max_tokens": 16},
                          timeout=120)
    except requests.RequestException as exc:
        return False, "%s: %s" % (type(exc).__name__, exc)
    if r.status_code == 200:
        return True, "可用"
    return False, "HTTP %d: %s" % (r.status_code, r.text[:200])


# ---------------------------------------------------------------- 转写稿
def parse_transcript(path):
    segs = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            m = re.match(r"^\[(\d+:\d+(?::\d+)?)\s*->\s*(\d+:\d+(?::\d+)?)\]\s*(.*)$", line)
            if m:
                if m.group(3).strip():
                    segs.append((m.group(1), m.group(2), m.group(3).strip()))
            elif line.strip() and segs:
                segs[-1] = (segs[-1][0], segs[-1][1], segs[-1][2] + line.strip())
    if not segs:
        raise SystemExit("转写稿里没解析到时间戳段落: " + path)

    def to_sec(t):
        parts = [int(x) for x in t.split(":")]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        return parts[0] * 3600 + parts[1] * 60 + parts[2]

    return segs, to_sec(segs[-1][1])


def transcript_for_prompt(segs):
    lines = []
    for i, (start, _, text) in enumerate(segs):
        lines.append("[%s] %s" % (start, text) if i % 3 == 0 else text)
    return "\n".join(lines)


def split_for_prompt(text, limit=CHUNK_CHARS):
    if len(text) <= limit:
        return [text]
    out, buf = [], ""
    for line in text.split("\n"):
        if buf and len(buf) + len(line) + 1 > limit:
            out.append(buf)
            buf = line
        else:
            buf += ("\n" if buf else "") + line
    if buf:
        out.append(buf)
    return out


# ---------------------------------------------------------------- 提示词
SYSTEM = """你是一名「内容蒸馏师」。用户给你一份视频转写稿，你要把它蒸馏成一篇能直接拿去用的笔记。

**蒸馏不是摘要**。摘要只是把 30 分钟压成 500 字；蒸馏是筛掉废话和铺垫，留下能复用的判断标准和做法。
判断标准只有一个：读完这篇，读者能不能照着做。

硬性要求：
1. 每条方法论必须写「什么时候会失效」——这是蒸馏和摘要最大的区别。摘要只说好话，蒸馏说边界。
2. 关键结论后面挂时间戳，格式 [mm:ss]，取转写稿里的时间标记，不要编造。
3. 结论放最前面。读者只读第一屏。
4. 不写"本视频介绍了…""讲师认为…"这类转述腔，直接写做法本身。
5. 转写稿有同音错字（例如"勾脸"应为"勾连"、"去火后"应为"是火候"），按上下文修正，别照抄。
6. 只用稿子里出现过的信息，不补充稿子外的东西。
7. description 必须替换成一句真实的话，不许保留括号里的说明文字，不许出现【必填】之类的标记。"""

NOTE_SPEC = """---
type: 视频笔记
title: {TITLE}
description: （这里换成一句真实的触发场景，例如"要在豆包装 GitHub skill、或判断某个 AI PPT 工具能不能改字时读这篇"）
aliases: [真实的同义叫法/关键词/俗称，3-6 个]
tags: [视频笔记, 领域标签]
updated: {DATE}
status: 已蒸馏
source: {SOURCE}
---

# {TITLE}

> **结论**：一句话说清全片最重要的那个判断。

## 适用场景

- 什么情况下用得上
- 什么情况下**不**适用

## 方法论

### 1. 方法名

**解决什么问题**：一句话

**核心逻辑**：具体怎么做，2-4 句

**具体例子**：视频里给的例子或话术

> "原话引用" [mm:ss]

**什么时候会失效**：边界条件、适用范围

（按这个结构继续 2、3、4……几条真货写几条，不要凑数）

## 术语表

| 术语 | 解释 |
|---|---|
| …… | …… |

## 可以直接上手的三件事

1. ……
2. ……
3. ……
"""


def build_msgs(flat, title, source, date):
    user = ("把下面这份转写稿蒸馏成一篇笔记。\n\n"
            "===== 转写稿开始 =====\n" + flat + "\n===== 转写稿结束 =====\n\n"
            "输出骨架（严格遵守，frontmatter 必须在最前面）：\n"
            + NOTE_SPEC.format(TITLE=title, DATE=date, SOURCE=source))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def build_part_msgs(part, title, i, n):
    user = ("下面是一份较长转写稿的第 %d/%d 部分。只提炼这一部分里的方法论，"
            "输出若干 `### N. 方法名` 小节（每节含 解决什么问题 / 核心逻辑 / 具体例子 / "
            "原话引用+[mm:ss] / 什么时候会失效），不要 frontmatter，不要其他章节。\n\n"
            "===== 转写稿开始 =====\n%s\n===== 转写稿结束 =====\n" % (i, n, part))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def build_merge_msgs(merged, title, source, date):
    user = ("下面是同一份视频转写稿分段提炼出的方法论。请合并去重（同一方法只留一条，"
            "保留最完整的时间戳），输出完整笔记。\n\n===== 分段结果 =====\n" + merged
            + "\n===== 结束 =====\n\n输出骨架：\n"
            + NOTE_SPEC.format(TITLE=title, DATE=date, SOURCE=source))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


# ---------------------------------------------------------------- 校验
def ensure_terms(md):
    """模型常省略术语表，缺就补一节，别为了个空章节把整篇笔记打成待验证。"""
    if "## 术语表" in md:
        return md
    stub = ("## 术语表\n\n"
            "本片没有出现需要单独解释的术语，按原话即可理解。\n\n")
    m = re.search(r"^## (完整转写|原文)", md, re.M)
    if m:
        return md[:m.start()] + stub + md[m.start():]
    return md.rstrip() + "\n\n" + stub


def validate(md):
    problems = []
    if not md.lstrip().startswith("---"):
        problems.append("缺少 frontmatter")
    for field in ("description:", "aliases:", "status:"):
        if field not in md:
            problems.append("frontmatter 缺 " + field)
    if "什么时候会失效" not in md:
        problems.append("没有任何一条方法论写了「什么时候会失效」")
    if not re.search(r"\[\d{1,2}:\d{2}", md):
        problems.append("没有任何时间戳引用")
    if "## 术语表" not in md:
        problems.append("缺术语表")
    return problems


def normalize(md):
    md = md.strip()
    md = re.sub(r"^```(?:markdown|md)?\s*\n", "", md)
    md = re.sub(r"\n```\s*$", "", md)
    idx = md.find("---")
    if idx > 0:
        md = md[idx:]
    return md.strip() + "\n"


# ---------------------------------------------------------------- 规则降级
def keywords(segs, topn=12):
    counter = collections.Counter()
    for _, _, text in segs:
        for w in re.findall(r"[\u4e00-\u9fff]{2,4}", text):
            if w in STOPWORDS:
                continue
            counter[w] += 1
    return [w for w, c in counter.most_common(topn) if c >= 2]


def parse_sec(t):
    parts = [int(x) for x in t.split(":")]
    return parts[0] * 60 + parts[1] if len(parts) == 2 else parts[0] * 3600 + parts[1] * 60 + parts[2]


PLACEHOLDER_RE = re.compile(r"^(?:【必填】|【[^】]{0,20}】|<[^>]{0,40}>|（[^）]{0,60}）|\([^)]{0,60}\))\s*")


def strip_placeholders(md):
    """模型偶尔会照抄提示词里的占位说明，这里兜底清掉。"""
    lines = []
    for line in md.split("\n"):
        m = re.match(r"^(description|title|title_en|summary):\s*(.+)$", line)
        if m:
            val = m.group(2).strip()
            for _ in range(3):
                nv = PLACEHOLDER_RE.sub("", val).strip()
                if nv == val:
                    break
                val = nv
            line = "%s: %s" % (m.group(1), val)
        lines.append(line)
    return "\n".join(lines)


def apply_cat(md, cat):
    """把分类写进 frontmatter（分类: X）并塞进 tags。"""
    if not cat:
        return md
    if "\n分类: " not in md:
        md = re.sub(r"(^---\n(?:.*\n)*?title: [^\n]*\n)",
                    lambda m: m.group(1) + "分类: " + cat + "\n", md, count=1)
    def _tags(m):
        inner = m.group(1)
        if cat in inner:
            return m.group(0)
        return "tags: [" + (inner + ", " + cat if inner.strip() else cat) + "]"
    md = re.sub(r"tags: \[([^\]]*)\]", _tags, md, count=1)
    return md


def rules_note(segs, title, source, date, total_sec):
    """没有 LLM 时的降级产出：不给空壳章节，只给看得懂的时间轴大纲。"""
    kws = keywords(segs)
    kw_set = set(kws)

    def score(text):
        return sum(2 for w in kw_set if w in text) + min(len(text), 60) / 60.0

    def fmt(sec):
        m, s = divmod(int(sec), 60)
        h, m = divmod(m, 60)
        return ("%d:%02d:%02d" % (h, m, s)) if h else ("%02d:%02d" % (m, s))

    # 按 90 秒切段，每段留信息量最高的 2 句
    buckets = {}
    for start, end, text in segs:
        k = parse_sec(start) // 90
        buckets.setdefault(k, []).append((start, text))
    outline = []
    for k in sorted(buckets):
        items = buckets[k]
        best = sorted(items, key=lambda it: score(it[1]), reverse=True)[:2]
        best.sort(key=lambda it: parse_sec(it[0]))
        outline.append(("%s – %s" % (fmt(k * 90), fmt(min((k + 1) * 90, total_sec))), best))

    dur = "%d分%02d秒" % (total_sec // 60, total_sec % 60)
    lines = [
        "---",
        "type: 视频笔记",
        "title: " + title,
        "description: %s 的转写大纲（未蒸馏）。想知道这个视频讲了什么时读这篇，关键词：%s。"
        % (title, "、".join(kws[:5]) or "无"),
        "aliases: [%s]" % (", ".join(kws[:5]) or title),
        "tags: [视频笔记, 待蒸馏]",
        "updated: " + date,
        "status: 待蒸馏",
        "source: " + source,
        "---",
        "",
        "# " + title,
        "",
        "> **这份是转写大纲，不是蒸馏笔记。** 蒸馏引擎当前不可用（模型没配好或额度不足），"
        "所以只按时间轴抽了每段最关键的句子。配好模型重跑一次，这里会变成"
        "「结论 → 方法论（每条带\"什么时候会失效\"）→ 术语表」的正经笔记。",
        "",
        "时长 %s，共 %d 段转写。" % (dur, len(segs)),
        "",
        "## 时间轴大纲",
        "",
    ]
    for span, items in outline:
        lines.append("**%s**" % span)
        lines.append("")
        for start, text in items:
            lines.append("- [%s] %s" % (start, text))
        lines.append("")

    lines += ["## 高频关键词", "", "、".join(kws) if kws else "（未提取到）", "",
              "## 想让它变成正经笔记", "",
              "1. 「设置 → 蒸馏服务」选一个预设（智谱 GLM-4.7-Flash 免费）",
              "2. 把 Key 填进去，点「测试模型」确认可用",
              "3. 重新跑这个视频（或只重跑蒸馏）", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程
def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {}
    for a in sys.argv[1:]:
        if a.startswith("--"):
            k, _, v = a[2:].partition("=")
            flags[k] = v

    if len(args) < 2:
        print(__doc__)
        sys.exit(1)

    src, out = args[0], args[1]
    title = args[2] if len(args) > 2 else os.path.splitext(os.path.basename(src))[0]
    source = flags.get("source", "本地文件")
    duration = flags.get("duration", "")
    cat = flags.get("cat", "").strip()
    date = datetime.date.today().isoformat()

    segs, total_sec = parse_transcript(src)
    dur_txt = duration or ("%d分%02d秒" % (total_sec // 60, total_sec % 60))
    print("[%s] 转写稿 %d 字 / %d 段 / %s" % (
        time.strftime("%H:%M:%S"), sum(len(t) for _, _, t in segs), len(segs), dur_txt), flush=True)

    provider, base, key, model = provider_config()
    if provider not in ("auto", "rules") and provider not in PRESETS:
        pass  # 自定义 base_url，照常走
    used = provider

    if provider == "rules":
        print("  使用 rules 降级模式（不调模型）", flush=True)
        md = rules_note(segs, title, source, date, total_sec)
    else:
        ok, why = probe(base, key, model)
        if not ok:
            print("  ⚠️ 蒸馏模型不可用：" + why, flush=True)
            if provider != "auto":
                raise SystemExit("蒸馏模型不可用：" + why)
            print("  → 走 rules 降级（笔记为骨架，配好模型后重跑即可）", flush=True)
            used = "rules"
            md = rules_note(segs, title, source, date, total_sec)
        else:
            t0 = time.time()
            flat = transcript_for_prompt(segs)
            parts = split_for_prompt(flat)
            print("  模型 %s，%d 个分块" % (model, len(parts)), flush=True)
            if len(parts) == 1:
                md = normalize(chat(base, key, model, build_msgs(flat, title, source, date)))
                problems = validate(md)
                if problems:
                    print("  ⚠️ 首轮不合格：%s，带问题重试" % problems, flush=True)
                    msgs = build_msgs(flat, title, source, date)
                    msgs[-1]["content"] += ("\n\n上一轮输出有这些问题，这次必须修正：\n- "
                                            + "\n- ".join(problems))
                    md = normalize(chat(base, key, model, msgs, temperature=0.2))
                    problems = validate(md)
                    if problems:
                        print("  ⚠️ 仍有问题：%s（照样落盘，标 status: 待验证）" % problems, flush=True)
                        md = md.replace("status: 已蒸馏", "status: 待验证")
            else:
                secs = [chat(base, key, model, build_part_msgs(p, title, i, len(parts)))
                        for i, p in enumerate(parts, 1)]
                md = normalize(chat(base, key, model,
                                    build_merge_msgs("\n\n".join(secs), title, source, date)))
                problems = validate(md)
                if problems:
                    print("  ⚠️ 合并结果有问题：%s" % problems, flush=True)
                    md = md.replace("status: 已蒸馏", "status: 待验证")
            print("  模型用时 %.0fs" % (time.time() - t0), flush=True)

    md = strip_placeholders(md)
    md = ensure_terms(md)
    md = apply_cat(md, cat)
    with open(out, "w", encoding="utf-8") as f:
        f.write(md)
    print("[%s] 完成 -> %s（%d 字，引擎 %s）" % (
        time.strftime("%H:%M:%S"), out, len(md), used), flush=True)
    print("@@ENGINE " + used, flush=True)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print("❌ %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        sys.exit(1)
