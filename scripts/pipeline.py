#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频 → 蒸馏笔记：统一编排器。

所有入口（命令行 summarize.sh、Web 工作台）都调这一个脚本，保证行为一致。
进度以 `@@<json>` 行的形式打到 stdout，Web 端逐行解析后画进度条；人读的行不带前缀。

用法:
    python3 pipeline.py <链接或本地文件> [选项]

选项:
    --asr=auto|siliconflow|local     转写引擎（auto = 云端优先，失败回退本地）
    --distill=on|off                 是否出蒸馏笔记（默认 on）
    --publish=on|off                 是否落进 Obsidian（默认 on）
    --keep-video=on|off              是否保留原片 mp4（默认 on）
    --force                          已有转写也重跑

产出: output/<标题>/ 下 视频.mp4、信息.txt、转写.txt、蒸馏笔记.md
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPT_DIR)
OUT_ROOT = os.path.join(ROOT, "output")
PY = sys.executable or "/usr/local/bin/python3"

STEPS = [
    ("resolve", "解析链接", 8),
    ("download", "下载视频", 22),
    ("transcribe", "转写", 68),
    ("distill", "蒸馏笔记", 92),
    ("publish", "落进 Obsidian", 100),
]


# ---------------------------------------------------------------- 输出协议
def emit(kind, **kw):
    kw["kind"] = kind
    kw["ts"] = time.strftime("%H:%M:%S")
    print("@@" + json.dumps(kw, ensure_ascii=False), flush=True)


def step(key, msg="", pct=None):
    label = dict((k, l) for k, l, _ in STEPS).get(key, key)
    base = dict((k, p) for k, _, p in STEPS).get(key, 0)
    emit("step", step=key, label=label, pct=base if pct is None else pct, msg=msg)


def log(msg):
    print(msg, flush=True)
    emit("log", msg=msg)


def done(**kw):
    emit("done", **kw)


def fail(msg):
    emit("error", msg=msg)
    print("❌ " + msg, file=sys.stderr, flush=True)
    sys.exit(1)


# ---------------------------------------------------------------- 工具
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


def safe_name(title, fallback="未命名"):
    """标题 -> 目录名。

    坑：抖音有一批视频标题**以 # 开头**（纯话题标签打头，正文在后面），
    原来无脑 title.split("#")[0] 会得到空串，于是全都落进 output/未命名/，
    后一条把前一条的 转写.txt / 蒸馏笔记.md 覆盖掉 —— 看起来像「蒸馏失败」，
    实际是互相踩踏。所以：去掉标签后为空就退回整句（但把标签剥掉）。
    """
    raw = (title or "").strip()
    head = re.sub(r"\s+", "", raw.split("#")[0])
    if not head:                                  # 标题以 # 开头
        head = re.sub(r"\s+", "", re.sub(r"#[^\s#]*", "", raw))
    t = re.sub(r"[^\w\u4e00-\u9fff]+", "-", head).strip("-")
    return (t[:40] or fallback)


def run(cmd, cwd=None, capture=True):
    """跑子进程，实时把输出转成 log 事件。返回 (returncode, stdout+stderr)。"""
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, bufsize=1)
    buf = []
    for line in p.stdout:
        line = line.rstrip("\n")
        buf.append(line)
        if line.strip():
            # 只发事件，不再 print：避免 CLI 上重复两遍
            emit("log", msg=line)
    p.wait()
    return p.returncode, "\n".join(buf)


def parse_info(path):
    """从 信息.txt 里抠标题/作者/时长。"""
    info = {"title": "", "author": "", "duration": "", "platform": "",
            "id": "", "video_id": ""}
    if not os.path.exists(path):
        return info
    text = open(path, encoding="utf-8").read()
    for key, pat in (("title", r"标题:\s*(.+)"), ("author", r"作者:\s*(.+)"),
                     ("duration", r"时长:\s*(.+)"), ("platform", r"平台:\s*(.+)"),
                     ("id", r"视频ID:\s*(\d+)")):
        m = re.search(pat, text)
        if m:
            info[key] = m.group(1).strip()
    info["video_id"] = info["id"]
    return info


def dir_video_id(path):
    p = os.path.join(path, "信息.txt")
    if not os.path.exists(p):
        return ""
    m = re.search(r"视频ID:\s*(\d+)", open(p, encoding="utf-8").read())
    return m.group(1) if m else ""


def unique_work_dir(base, vid=""):
    """同一个标题目录被两条不同视频撞到时，别互相覆盖。

    原实现 `os.makedirs(work, exist_ok=True)` + 后续 move() 会直接覆盖同名文件：
    标题相同的两条视频（或标题解析失败全落进 output/未命名/）后一条会把前一条的
    转写/笔记踩掉，表现就是「明明跑完了却没有笔记」。所以按 视频ID 判重：
      同 ID  -> 复用（重跑同一条视频不产生 -2 目录）
      异 ID  -> 加 -2/-3 后缀
    """
    if vid:
        for cand in [base] + [f"{base}-{i}" for i in range(2, 20)]:
            if not os.path.isdir(cand):
                return cand
            if dir_video_id(cand) == vid:
                return cand
        return f"{base}-{int(time.time())}"
    if not os.path.isdir(base):
        return base
    for i in range(2, 50):
        cand = f"{base}-{i}"
        if not os.path.isdir(cand):
            return cand
    return f"{base}-{int(time.time())}"


# ---------------------------------------------------------------- 各阶段
def resolve_and_download(target, opts):
    """返回 (workdir, media_path, info)。支持 抖音 / B站 / YouTube / 本地文件。"""
    if os.path.isfile(target):
        src_abs = os.path.abspath(target)
        parent = os.path.dirname(src_abs)
        inside_out = os.path.commonpath([parent, OUT_ROOT]) == OUT_ROOT
        if inside_out:
            # 已经是某条产出的中间产物（output/xxx/音频.m4a）：就用它自己的目录，
            # 不再另建 output/音频 这种和源目录脱钩的重复目录
            work = parent
            name = safe_name(os.path.basename(parent))
        else:
            name = safe_name(os.path.splitext(os.path.basename(target))[0])
            work = os.path.join(OUT_ROOT, name)
        os.makedirs(work, exist_ok=True)
        stem = os.path.splitext(os.path.basename(target))[0]
        dest = os.path.join(work, "视频" + os.path.splitext(target)[1])
        if inside_out and stem in ("视频", "音频"):
            media = src_abs                      # 原件就用它，不做二次拷贝
        else:
            if not os.path.exists(dest):
                shutil.copy2(target, dest)
            media = dest
        info = {"title": name, "platform": "本地文件", "author": "", "duration": ""}
        info_path = os.path.join(work, "信息.txt")
        if not os.path.exists(info_path):        # 已有信息（标题/平台/分类）不要覆盖
            with open(info_path, "w", encoding="utf-8") as f:
                f.write(f"标题: {name}\n平台: 本地文件\n来源: {target}\n")
        return work, media, info

    low = target.lower()
    if "douyin.com" in low or "iesdouyin" in low:
        step("resolve", "抖音：解析无水印直链")
        # 直链有 TTL、渲染有偶发超时 —— 整段重试一次，别因为一次抖动就把任务判死
        fetch_tries = max(1, int(os.environ.get("DY_FETCH_RETRY", "2")))
        tmp, out = "", ""
        for attempt in range(1, fetch_tries + 1):
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
            tmp = tempfile.mkdtemp(prefix="dy_")
            code, out = run([PY, os.path.join(SCRIPT_DIR, "douyin_fetch.py"), target, tmp])
            if code == 0 and os.path.exists(os.path.join(tmp, "信息.txt")):
                break
            # 真原因在子进程最后一行，别再统一喊「链接可能过期」
            why = ""
            for line in reversed([l.strip() for l in (out or "").splitlines() if l.strip()]):
                if "渲染失败" in line or "直链" in line or "图文" in line or "过期" in line:
                    why = line
                    break
            why = why or (_why_failed(out) if out else "无输出")
            if attempt < fetch_tries:
                log(f"⚠️ 抖音解析第 {attempt}/{fetch_tries} 次失败：{why}")
                log("   3 秒后重试（DY_FETCH_RETRY 可调）")
                time.sleep(3)
            else:
                shutil.rmtree(tmp, ignore_errors=True)
                fail("抖音解析失败：" + why)
        info = parse_info(os.path.join(tmp, "信息.txt"))
        work = os.path.join(OUT_ROOT, safe_name(info.get("title") or "抖音视频"))
        work = unique_work_dir(work, info.get("id") or info.get("video_id") or "")
        os.makedirs(work, exist_ok=True)
        step("download", "下载完成")
        media = None
        for name in os.listdir(tmp):
            src = os.path.join(tmp, name)
            dst = os.path.join(work, name)
            shutil.move(src, dst)
            if name.endswith((".mp4", ".m4a", ".mp3", ".wav", ".flv")):
                media = dst
        shutil.rmtree(tmp, ignore_errors=True)
        if not media:
            fail("没拿到视频文件")
        return work, media, info

    if any(d in low for d in ("bilibili.com", "b23.tv", "youtube.com", "youtu.be")):
        step("resolve", "解析视频信息")
        try:
            title = subprocess.run(["yt-dlp", "--no-playlist", "--print", "%(title)s", target],
                                   capture_output=True, text=True, timeout=120).stdout.strip().splitlines()
        except (OSError, subprocess.SubprocessError):
            title = []
        name = safe_name(title[0]) if title else "视频"
        work = os.path.join(OUT_ROOT, name)
        os.makedirs(work, exist_ok=True)
        step("download", "下载音频")
        # 不要 -x / --audio-format：那一步要调 ffmpeg 转码，本机没装 ffmpeg 就直接报错，
        # 而文件其实已经完整下下来了（B站 38 分钟的片子 27MB 一秒下完，然后栽在转码上）。
        # 转写脚本用的是 PyAV，m4a / webm / opus 都能直接解，保持原扩展名就行。
        code, out = run(["yt-dlp", "-f", "bestaudio[ext=m4a]/bestaudio", "--no-playlist",
                         "-o", os.path.join(work, "音频.%(ext)s"), target])
        if code != 0:
            if "ffmpeg" in (out or "") or "ffprobe" in (out or ""):
                fail("下载失败：这一步需要 ffmpeg，本机没有装。装一个（brew install ffmpeg）再试")
            fail("下载失败。B站/YouTube 可能需要登录，先导 Cookie 或在 .env 里配 YTDLP_COOKIES")
        media = None
        for name2 in os.listdir(work):
            if name2.startswith("音频."):
                media = os.path.join(work, name2)
        if not media:
            fail("下载完了但没找到音频文件")
        info = {"title": title[0] if title else name, "platform": "B站/YouTube",
                "author": "", "duration": ""}
        with open(os.path.join(work, "信息.txt"), "w", encoding="utf-8") as f:
            f.write(f"标题: {info['title']}\n平台: {info['platform']}\n来源: {target}\n")
            if opts.get("cat"):
                f.write(f"分类: {opts['cat']}\n")
        return work, media, info

    fail("不认识的链接。支持抖音、B站、YouTube，或本地文件路径")


def verify_transcript(dest):
    """转写体检：返回 (行数, 正文字符数)。时间码不算内容。"""
    try:
        txt = open(dest, encoding="utf-8", errors="ignore").read()
    except Exception:
        return 0, 0
    lines = [l for l in txt.splitlines() if l.strip()]
    body = re.sub(r"^\[[0-9:]+ -> [0-9:]+\]\s*", "", txt, flags=re.M)
    return len(lines), len(re.sub(r"\s", "", body))


def require_text(dest, what="转写"):
    """空转写不能伪装成成功：否则会生成一篇空壳笔记。"""
    lines, chars = verify_transcript(dest)
    if chars < 5:
        fail(f"{what}结果为空（{lines} 段 / {chars} 字）—— "
             f"可能是纯音乐、无人声或音轨解码失败。原片已保留，可换引擎/换模型重试。")
    log(f"{what}完成：{lines} 段 / {chars} 字")
    return lines, chars


def transcribe(media, dest, mode):
    step("transcribe", "解码音频并转写")
    model = os.environ.get("WHISPER_MODEL", "small")
    threads = os.environ.get("WHISPER_THREADS", "6")
    engine = (os.environ.get("ASR_ENGINE") or "faster-whisper").strip().lower()
    sherpa_model = os.environ.get("SHERPA_MODEL") or "paraformer-zh-small"

    def local():
        if engine in ("sherpa", "paraformer", "sherpa-onnx"):
            log(f"本地引擎 sherpa-onnx（{sherpa_model}）")
            return run([PY, os.path.join(SCRIPT_DIR, "transcribe_sherpa.py"),
                        media, dest, sherpa_model, str(threads)])
        return run([PY, os.path.join(SCRIPT_DIR, "transcribe_any.py"), media, dest, model, threads])

    def run_local_or_fail():
        code, out = local()
        if code == 2:
            # 引擎自己判定的「无人声/纯音乐」，原因比「失败」准确得多
            last = [l for l in (out or "").splitlines() if l.strip()]
            fail(last[-1].lstrip("⚠️ ").strip() if last else "这条音频没有可用的人声")
        if code != 0:
            fail("本地转写失败")
        require_text(dest)
        return "local"

    if mode == "local":
        return run_local_or_fail()

    # 「云端优先」必须真的去试云端：以前这里直接读 ASR_PROVIDER，读到 local
    # 就静默转成本地，等于选了 auto 也从没试过云端（白等 5 分钟本地转写）。
    if mode not in ("auto", ""):
        provider = mode
    else:
        configured = (os.environ.get("ASR_PROVIDER") or "").strip().lower()
        if configured in ("siliconflow", "groq"):
            provider = configured
        elif (os.environ.get("GROQ_API_KEY") or "").strip():
            provider = "groq"          # auto：有 Groq 先用它，免费额度最大
        elif (os.environ.get("SILICONFLOW_API_KEY") or "").strip():
            provider = "siliconflow"
        else:
            log("没配任何云端密钥，直接用本地引擎")
            return run_local_or_fail()
    if provider == "local":
        return run_local_or_fail()

    log(f"[{provider}] 云端转写 ...")
    code, out = run([PY, os.path.join(SCRIPT_DIR, "transcribe_cloud.py"), media, dest, provider])
    if code == 0:
        require_text(dest)
        return provider
    if "402" in out or "balance is insufficient" in out:
        log("⚠️ 云端账号余额不足（HTTP 402）—— 免费额度已经用完了")
        log("   去 https://cloud.siliconflow.cn 实名/充值，或在「设置」里把引擎切成「本地」")
    else:
        log("⚠️ 云端转写报错，见上面的输出")
    if mode == "auto":
        log(f"→ 自动回退本地 whisper（{model} 模型，会慢一些，但离线也能跑）")
        code, _ = local()
        if code != 0:
            fail("云端和本地转写都失败了")
        return "local"
    fail(f"云端转写失败（引擎 {provider}）。切成本地引擎可以继续：设置 → 转写引擎 → 本地")


def _why_failed(out):
    """从子进程输出里挑一条最能说明问题的行。"""
    lines = [l.strip() for l in (out or "").splitlines() if l.strip()]
    for pat in ("SSLError", "SSLEOFError", "ConnectionError", "Timeout", "HTTP", "❌"):
        for l in reversed(lines):
            if pat in l:
                return l[:160]
    return (lines[-1][:160] if lines else "无输出")


def distill(transcript, note_path, info, source):
    step("distill", "AI 蒸馏中")
    args = [PY, os.path.join(SCRIPT_DIR, "distill.py"), transcript, note_path,
            info.get("title") or "视频笔记",
            "--source=" + source,
            "--duration=" + (info.get("duration") or "")]
    if info.get("cat"):
        args.append("--cat=" + info["cat"])
    # 瞬时故障（TLS EOF / 连接中断）重试就过了，别直接把这条笔记判死
    retry = max(0, int(os.environ.get("DISTILL_RETRY", "2")))
    tries = retry + 1
    for i in range(tries):
        code, out = run(args)
        if code == 0 and os.path.exists(note_path):
            if i:
                log(f"蒸馏第 {i + 1} 次尝试成功")
            return True
        why = _why_failed(out)
        if i < tries - 1:
            wait = 3 * (i + 1)
            log(f"⚠️ 蒸馏第 {i + 1}/{tries} 次失败：{why}")
            log(f"   {wait} 秒后重试（DISTILL_RETRY={retry}，设为 0 可关闭）")
            time.sleep(wait)
        else:
            log(f"⚠️ 蒸馏失败（已试 {tries} 次）：{why}")
            log("   转写稿已保存，笔记未生成——状态会标成「部分完成」，重跑时加 --force 可补")
    return False


def slim(work):
    """原片瘦身：视频.mp4 -> 48kbps 单声道 音频.m4a 后删 mp4。

    为什么放进主链路：一键瘦身是手动的，跑十条新任务就又堆回几百 MB。
    逻辑仍走 archive_audio.py（转码->校验时长->原子替换->确认可读再删原件）。
    AUTO_SLIM=off 可整体关闭；--keep-video=on 表示这条要留原片。
    """
    mode = (os.environ.get("AUTO_SLIM") or "on").strip().lower()
    if mode in ("off", "0", "false", "no", "raw"):
        return None
    src = None
    for n in ("视频.mp4", "视频.mov", "视频.webm"):
        if os.path.exists(os.path.join(work, n)):
            src = os.path.join(work, n)
            break
    if not src:
        return None
    dst = os.path.join(work, "音频.m4a")
    if os.path.exists(dst) and os.path.getsize(dst) > 0:
        return None
    before = os.path.getsize(src) / 1048576
    emit("step", step="slim", label="原片瘦身", pct=96, msg="转 48kbps 音频")
    code, out = run([PY, os.path.join(SCRIPT_DIR, "archive_audio.py"), "--apply",
                     "--only=" + os.path.basename(work)])
    after = os.path.getsize(dst) / 1048576 if os.path.exists(dst) else before
    if code != 0 or not os.path.exists(dst) or os.path.exists(src):
        log("⚠️ 瘦身没成功，原片保留（可稍后在「一键瘦身」里重试）")
        return None
    log(f"瘦身完成：{before:.1f} MB -> {after:.1f} MB（原片已删，音轨完整）")
    return round(before - after, 1)


def publish(note_path, transcript, info, work):
    if os.environ.get("OBSIDIAN_PUBLISH", "on").lower() in ("off", "0", "false", "no"):
        log("已跳过 Obsidian 落盘（OBSIDIAN_PUBLISH=off）")
        return None
    step("publish", "写入 Obsidian 库")
    args = [PY, os.path.join(SCRIPT_DIR, "publish.py"), note_path,
            "--transcript=" + transcript, "--title=" + (info.get("title") or "")]
    code, out = run(args)
    if code != 0:
        log("⚠️ 落盘失败，笔记仍在 output 目录里")
        return None
    m = re.search(r"@@PUBLISHED (.+)$", out, re.M)
    return m.group(1).strip() if m else None


# ---------------------------------------------------------------- 主流程
def main():
    load_env()
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    target = sys.argv[1]
    flags = dict()
    for a in sys.argv[2:]:
        if a.startswith("--"):
            k, _, v = a[2:].partition("=")
            flags[k] = v or "on"

    os.makedirs(OUT_ROOT, exist_ok=True)
    t0 = time.time()
    emit("start", target=target)

    work, media, info = resolve_and_download(target, flags)
    info["cat"] = flags.get("cat", "").strip()
    step("download", f"目录 {os.path.basename(work)}")
    log(f"目录: {work}")

    audio = media
    transcript = os.path.join(work, "转写.txt")
    force = flags.get("force") == "on"
    if os.path.exists(transcript) and not force and os.path.getsize(transcript) > 100:
        log("已有转写稿，跳过转写（加 --force 可重跑）")
        engine = "cached"
    else:
        engine = transcribe(audio, transcript, flags.get("asr", "auto"))

    # 空转写 = 这条视频没人声（纯音乐/画面），早点停，别留个空笔记假装成功
    ts_lines = 0
    try:
        with open(transcript, encoding="utf-8") as f:
            for line in f:
                if line.startswith("[") and "->" in line:
                    ts_lines += 1
    except Exception:
        pass
    if ts_lines == 0:
        log("⚠️ 没有语音内容（转写 0 段）：这条可能是纯音乐/纯画面，跳过蒸馏")
        emit("step", step="done", label="完成", pct=100,
             message="无人声，未生成笔记")
        log("已跳过：转写为空，未生成笔记")
        sys.exit(2)

    note_path = os.path.join(work, "蒸馏笔记.md")
    want_distill = flags.get("distill", "on").lower() not in ("off", "0", "false", "no")
    has_note = False
    if want_distill:
        has_note = distill(transcript, note_path, info, target)
    published = None
    want_publish = flags.get("publish", "on").lower() not in ("off", "0", "false", "no")
    if has_note and want_publish:
        published = publish(note_path, transcript, info, work)
    elif has_note:
        log("已按设置跳过落盘（笔记还在 output 目录里）")

    # 转写成功后顺手瘦身：不依赖手动点「一键瘦身」，否则每跑十条就堆回几百 MB
    slim(work)

    if flags.get("keep-video", "on").lower() in ("off", "0", "false", "no"):
        for f in os.listdir(work):
            if f.startswith("视频") or f.startswith("音频"):
                os.remove(os.path.join(work, f))
                log(f"已删除原片 {f}")

    elapsed = time.time() - t0
    # 转写有内容但笔记没出来 = 「部分完成」，不能算 100%：笔记才是这条任务的交付物
    partial = want_distill and not has_note
    if partial:
        if os.path.exists(note_path):
            log("   目录里还留着上一次的笔记，本次没有刷新它")
        emit("step", step="publish", label="转写完成 · 笔记未生成",
             pct=92, msg=f"总耗时 {elapsed:.0f} 秒")
        log("⚠️ 本条只有转写稿，没有蒸馏笔记（状态：部分完成）")
    else:
        emit("step", step="publish", label="完成", pct=100,
             msg=f"总耗时 {elapsed:.0f} 秒")
    done(
        dir=work,
        title=info.get("title") or os.path.basename(work),
        note=note_path if has_note else "",
        transcript=transcript,
        published=published or "",
        engine=engine,
        elapsed=round(elapsed, 1),
        duration=info.get("duration") or "",
        chars=os.path.getsize(transcript) if os.path.exists(transcript) else 0,
        partial=partial,
        pct=92 if partial else 100,
    )
    print(f"\n{'部分完成' if partial else '完成'}: {work}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        fail(f"{type(exc).__name__}: {exc}")
