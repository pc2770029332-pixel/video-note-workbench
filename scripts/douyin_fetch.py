#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抖音视频抓取：给一个抖音链接（短链或长链），拿到标题 + 无水印视频直链并下载。

原理（2026-10 实测有效）：
    抖音网页版是 JS 渲染的，直接 curl 只能拿到空壳。
    但用本机 Chrome 的 headless 模式渲染一次，页面 DOM 里就带着视频直链，
    而且**不需要登录、不需要 Cookie、不需要签名参数**。
    （yt-dlp 的抖音提取器走的是带签名的接口，缺 a_bogus，所以一直报 "Fresh cookies needed"）

用法:
    python3 douyin_fetch.py <抖音链接> <输出目录>

产出:
    <输出目录>/视频.mp4
    <输出目录>/信息.txt   （标题、来源链接、视频ID）
"""
import os
import re
import sys
import html
import json
import time
import shutil
import fcntl
import subprocess
import tempfile

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 渲染锁：服务端 WORKERS=2，两条同时跑会各起一个 headless Chrome，
# 机器被抢到 120s 超时 —— 这才是「链接可能过期」里 6/8 的真因。
# 用跨进程文件锁串行化渲染阶段（只有渲染串行，下载/转写仍然并行）。
RENDER_LOCK = os.environ.get("DY_RENDER_LOCK") or "/tmp/dy-render.lock"
RENDER_TIMEOUT = int(os.environ.get("DY_RENDER_TIMEOUT") or 150)
RENDER_BUDGET = int(os.environ.get("DY_RENDER_BUDGET") or 15000)   # 实测 15s 足够
RENDER_TRIES = int(os.environ.get("DY_RENDER_TRIES") or 2)
# 页面渲染出来、但 <video>/<source> 还没挂上时的第二次预算。
# 实测 15s 偶尔不够（同一个链接 02:42 连续两次拿不到直链，02:57 同样代码就有了），
# 光重试同一个预算没有意义，必须把 virtual-time-budget 拉长再渲染一遍。
RENDER_DEEP_BUDGET = int(os.environ.get("DY_RENDER_DEEP_BUDGET") or 40000)


class RenderError(RuntimeError):
    """渲染阶段失败，但原因具体（超时 / 空 DOM / 找不到 Chrome）。"""


def _render_once(url: str, wait_ms: int) -> str:
    tmpdir = tempfile.mkdtemp(prefix="dy-chrome-")
    try:
        cmd = [
            CHROME,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            f"--user-data-dir={tmpdir}",
            f"--user-agent={UA}",
            f"--virtual-time-budget={wait_ms}",
            "--dump-dom",
            url,
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=RENDER_TIMEOUT)
        return p.stdout or ""
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def render_page(url: str, wait_ms: int = None) -> str:
    """用 headless Chrome 渲染页面，返回 DOM 文本。

    串行化 + 失败重试。三种失败分开报，别再一律喊「链接可能过期」。
    """
    if not os.path.exists(CHROME):
        raise RenderError(f"找不到 Chrome：{CHROME}")

    budget = wait_ms or RENDER_BUDGET
    last = "无输出"
    for attempt in range(1, RENDER_TRIES + 1):
        try:
            with open(RENDER_LOCK, "w") as lk:
                waited = time.time()
                fcntl.flock(lk, fcntl.LOCK_EX)          # 排队等别的渲染结束
                if time.time() - waited > 2:
                    print(f"      渲染排队 {time.time()-waited:.0f}s（另一个任务在渲染）",
                          file=sys.stderr, flush=True)
                try:
                    dom = _render_once(url, budget)
                finally:
                    fcntl.flock(lk, fcntl.LOCK_UN)
            if len(dom) >= 5000:
                if attempt > 1:
                    print(f"      第 {attempt} 次渲染成功", file=sys.stderr, flush=True)
                return dom
            last = f"页面只有 {len(dom)} 字节（渲染没出内容）"
        except subprocess.TimeoutExpired:
            last = f"Chrome 渲染超时（>{RENDER_TIMEOUT}s）"
        except OSError as exc:
            last = f"Chrome 启动失败：{exc}"
        if attempt < RENDER_TRIES:
            print(f"      ⚠️ 第 {attempt} 次渲染失败：{last}，重试 ...",
                  file=sys.stderr, flush=True)
            time.sleep(2)
    raise RenderError(last)


def pick_video_url(dom: str) -> str:
    """从 DOM 里挑出最可能的视频直链。

    抖音现在有两套直链，必须都认：
      A. 老格式 /video/tos/cn/...   （长参数，带 br= 码率）
      B. 新格式 /video/cn/mps/realtime/.../mp4/main.mp4
         —— 只有 "mps" 字样，没有 "video/tos"，之前的实现把它整条过滤掉了，
            这就是「解析失败：链接可能过期」里最大的一类假失败。
    两套都在时优先 A（参数更全、拖动更稳），A 不存在才用 B。
    """
    cands = set()
    for m in re.finditer(r'https?://[^"\'\\ <]*?douyinvod\.com[^"\'\\ <]*', dom):
        u = html.unescape(m.group(0))
        u = u.replace("\\u002F", "/").replace("\\/", "/")
        u = u.rstrip("\\,)")
        if "video/tos" in u or "mps" in u or u.split("?")[0].endswith(".mp4"):
            cands.add(u)
    if not cands:
        # 兜底：<source src="..."> / <video src="..."> 里直接抓
        for m in re.finditer(r'<(?:source|video)[^>]*src="([^"]+)"', dom):
            u = html.unescape(m.group(1)).replace("\\u002F", "/")
            if "douyinvod.com" in u:
                cands.add(u)
    if not cands:
        return ""
    tos = [u for u in cands if "video/tos" in u]
    pool = tos or list(cands)
    # 长 URL 通常参数更全，实测更稳
    return max(pool, key=len)


def pick_title(dom: str) -> str:
    m = re.search(r"<title>(.*?)</title>", dom, re.S)
    if not m:
        return "未命名"
    t = html.unescape(m.group(1)).strip()
    t = re.sub(r"\s*-\s*抖音\s*$", "", t)
    return t or "未命名"


def pick_video_id(dom: str, url: str) -> str:
    # canonical 链接里是最准的（短链重定向后也正确）
    m = re.search(r'<link[^>]*rel="canonical"[^>]*href="[^"]*?/video/(\d+)"', dom)
    if m:
        return m.group(1)
    m = re.search(r'"itemId"\s*:\s*"?(\d+)"?', dom)
    if m:
        return m.group(1)
    m = re.search(r"/video/(\d{15,})", url)
    return m.group(1) if m else ""


def download(url: str, out_path: str) -> int:
    cmd = [
        "curl", "-s", "-L", "--max-time", "300",
        "-H", "Referer: https://www.douyin.com/",
        "-A", UA,
        url, "-o", out_path,
    ]
    subprocess.run(cmd, check=True)
    return os.path.getsize(out_path) if os.path.exists(out_path) else 0


def safe_name(s: str, limit: int = 60) -> str:
    s = re.sub(r'[\\/:*?"<>|\n\r\t]', "_", s).strip()
    s = re.sub(r"_+", "_", s)
    return s[:limit] or "未命名"


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    url = sys.argv[1].strip()
    out_dir = sys.argv[2]

    print(f"[1/4] 渲染页面：{url}", flush=True)
    try:
        dom = render_page(url)
    except RenderError as exc:
        raise SystemExit(f"渲染失败：{exc} —— 不是视频被删，是页面没渲染出来。"
                         f"重跑一次通常就好；连续失败再查网络或 Chrome")

    title = pick_title(dom)
    vid = pick_video_id(dom, url)
    vurl = pick_video_url(dom)
    print(f"      标题：{title}", flush=True)
    print(f"      视频ID：{vid}", flush=True)

    if not vurl:
        # 第一层：页面渲染出来了（>5000 字节、有标题），但正文里没有 mp4。
        # 这不是立刻等于"已删/私密"——更常见的是 <video> 还没挂上去。
        # 用更长的 virtual-time-budget 再渲染一遍，绝大多数这一层就过了。
        print(f"      直链为空，加长预算重渲染（{RENDER_DEEP_BUDGET}ms）...",
              file=sys.stderr, flush=True)
        try:
            dom2 = render_page(url, wait_ms=RENDER_DEEP_BUDGET)
            vurl2 = pick_video_url(dom2)
        except RenderError as exc:
            print(f"      深渲染失败：{exc}", file=sys.stderr, flush=True)
            vurl2, dom2 = "", ""
        if vurl2:
            dom, vurl = dom2, vurl2
            title = pick_title(dom) or title
            vid = pick_video_id(dom, url) or vid
            print(f"      深渲染拿到直链", file=sys.stderr, flush=True)

    if not vurl:
        # 深渲染之后还是没有 —— 这才是真·不可下
        if "图文" in dom or "image_post" in dom:
            raise SystemExit("渲染成功但这是图文作品，没有视频可下载")
        raise SystemExit("渲染成功但页面里没有视频直链 —— 需要登录/私密/已删，"
                         "或者抖音又换了 CDN 格式（把这条报错发我，补匹配规则）")

    os.makedirs(out_dir, exist_ok=True)
    video_path = os.path.join(out_dir, "视频.mp4")

    print(f"[2/4] 下载视频 ...", flush=True)
    size = download(vurl, video_path)
    if size < 100_000:
        raise SystemExit(f"直链拿到了但只下了 {size} 字节 —— 直链已过期（CDN 签名有 TTL），"
                         f"重跑一次即可重新签")
    print(f"      完成：{size/1024/1024:.1f} MB", flush=True)

    print(f"[3/4] 写元信息 ...", flush=True)
    with open(os.path.join(out_dir, "信息.txt"), "w", encoding="utf-8") as f:
        f.write(f"标题: {title}\n视频ID: {vid}\n来源: {url}\n")
        f.write(f"文件: 视频.mp4 ({size/1024/1024:.1f} MB)\n")

    print(f"[4/4] 完成 -> {out_dir}", flush=True)
    print(json.dumps({"title": title, "id": vid, "dir": out_dir,
                      "video": video_path}, ensure_ascii=False))


if __name__ == "__main__":
    main()
