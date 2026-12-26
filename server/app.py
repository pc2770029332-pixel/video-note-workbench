#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频转笔记工作台 —— 本地 Web 服务。

只用标准库，不装任何依赖。绑定 127.0.0.1，不对外网开放。

启动:
    python3 server/app.py            # 默认 http://127.0.0.1:8765
    python3 server/app.py --port 9000

接口:
    GET  /                      首页
    GET  /api/config            读配置（密钥只回是否已填）
    POST /api/config            存配置到 .env
    POST /api/run               新建任务 {urls:[], asr, distill, publish}
    GET  /api/jobs              全部任务状态
    POST /api/cancel            取消任务 {id}
    GET  /api/history           output 目录里的历史产出
    GET  /api/note?dir=        读某次产出里的 蒸馏笔记.md / 转写.txt
    POST /api/test              测试依赖 {what: model|asr}
"""
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import queue
import shutil
import uuid
import glob
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.request
from urllib.parse import urlparse, parse_qs, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPTS = os.path.join(ROOT, "scripts")
try:
    sys.path.insert(0, SCRIPTS)
    import classify as _classify   # 本地规则分类，不花 token
except Exception:
    _classify = None
OUT_ROOT = os.path.join(ROOT, "output")
ENV_PATH = os.path.join(ROOT, ".env")
RUNTIME_DIR = os.path.join(ROOT, ".runtime")
WB_HOME = os.path.join(os.path.expanduser("~"), ".video-workbench")
DOUYIN_STATE = os.path.join(WB_HOME, "douyin_state.json")
DOUYIN_FAVS = os.path.join(WB_HOME, "douyin_favs.json")
DOUYIN_QR = os.path.join(WB_HOME, "douyin_qr.png")
COVER_DIR = os.path.join(WB_HOME, "covers")
PY = sys.executable or "/usr/local/bin/python3"
SERVER_VERSION = "1.1.0"

sys.path.insert(0, HERE)
try:
    import mcp_tools
except Exception:                      # MCP 挂掉也不影响工作台本体
    mcp_tools = None

CONFIG_KEYS = [
    ("ASR_PROVIDER", "local"),
    ("ASR_ENGINE", "faster-whisper"),
    ("SHERPA_MODEL", "paraformer-zh-small"),
    ("SHERPA_CHUNK_SEC", "25"),
    ("SHERPA_PUNCT", ""),
    ("SHERPA_TERMS", "Codex RPA SKU Shopify DeepSeek Obsidian Agent API AI GPT Claude PayPal Mastercard Klarna Airwallex Stripe Visa"),
    ("SHERPA_MIN_SPEECH", "0.35"),
    ("SHERPA_MIN_DENSITY", "4.0"),
    ("SHERPA_MIN_TOTAL_DENSITY", "2.6"),
    ("SILICONFLOW_API_KEY", ""),
    ("GROQ_API_KEY", ""),
    ("DISTILL_PROVIDER", "auto"),
    ("DISTILL_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash"),
    ("DISTILL_BASE_URL", ""),
    ("DISTILL_API_KEY", ""),
    ("DISTILL_MAX_TOKENS", "8192"),
    ("OBSIDIAN_VAULT", os.path.join(os.path.expanduser("~"), "知识库/AI 知识库")),
    ("OBSIDIAN_SUBDIR", "06 文档与内容/视频蒸馏"),
    ("OBSIDIAN_PUBLISH", "on"),
    ("KEEP_VIDEO", "on"),
    ("AUTO_SLIM", "on"),
    ("DISTILL_RETRY", "2"),
    ("SHERPA_VAD_THREADS", "2"),
    ("WHISPER_MODEL", "small"),
    ("WHISPER_THREADS", "6"),
    ("WHISPER_BEAM", "1"),
    ("WHISPER_BATCH", "off"),
    ("WHISPER_BATCH_SIZE", "8"),
    ("WHISPER_HOTWORDS", "Codex Obsidian DeepSeek Agent RPA 跨境电商 亚马逊 独立站"),
    ("ASR_CHUNK_SEC", "90"),
    ("DOUYIN_AUTOSYNC", "off"),
    ("DOUYIN_AUTOSYNC_MIN", "30"),
    ("DOUYIN_AUTOSYNC_LIMIT", "60"),
    ("DOUYIN_AUTOSYNC_ASR", "auto"),
    ("DOUYIN_AUTOSYNC_PUBLISH", "on"),
]
SECRET_KEYS = {"SILICONFLOW_API_KEY", "GROQ_API_KEY", "DISTILL_API_KEY"}

JOBS = {}
LOCK = threading.Lock()
QUEUE = queue.Queue()
WORKERS = 2


# ---------------------------------------------------------------- .env 读写
def read_env():
    data = {}
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip()
    for k, default in CONFIG_KEYS:
        data.setdefault(k, default)
    return data


def write_env(updates):
    current = read_env()
    current.update({k: v for k, v in updates.items() if k in dict(CONFIG_KEYS)})
    lines = ["# 视频转笔记工作台 · 配置（自动生成，改这个文件等价于改界面里的设置）", ""]
    for k, _ in CONFIG_KEYS:
        lines.append("%s=%s" % (k, current.get(k, "")))
    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(ENV_PATH, 0o600)
    return current


def env_for_child():
    env = os.environ.copy()
    env.update({k: v for k, v in read_env().items()})
    return env


# ---------------------------------------------------------------- 导出工具
def to_srt(transcript_text):
    """把 [mm:ss -> mm:ss] 正文 转成 SRT 字幕。"""
    def stamp(t):
        parts = [int(x) for x in t.split(":")]
        if len(parts) == 2:
            h, m, s = 0, parts[0], parts[1]
        else:
            h, m, s = parts
        ms = 0
        return "%02d:%02d:%02d,%03d" % (h, m, s, ms)

    blocks, idx = [], 1
    for line in transcript_text.splitlines():
        m = re.match(r"^\[(\d+:\d+(?::\d+)?)\s*->\s*(\d+:\d+(?::\d+)?)\]\s*(.+)$", line)
        if not m:
            continue
        blocks.append("%d\n%s --> %s\n%s\n" % (idx, stamp(m.group(1)), stamp(m.group(2)),
                                               m.group(3).strip()))
        idx += 1
    return "\n".join(blocks)


# ---------------------------------------------------------------- 任务
def new_job(url, cat=""):
    jid = uuid.uuid4().hex[:8]
    job = {
        "id": jid, "url": url, "title": url, "cat": cat, "status": "排队中", "pct": 0,
        "step": "等待", "log": [], "started": time.time(), "elapsed": 0,
        "dir": "", "note": "", "published": "", "engine": "", "error": "",
    }
    with LOCK:
        JOBS[jid] = job
    return job


def append_log(job, msg):
    if job["log"] and job["log"][-1] == msg:
        return
    job["log"].append(msg)
    if len(job["log"]) > 400:
        job["log"] = job["log"][-400:]


def run_job(job, opts):
    cmd = [PY, os.path.join(SCRIPTS, "pipeline.py"), job["url"],
           "--asr=" + opts.get("asr", "auto"),
           "--distill=" + opts.get("distill", "on"),
           "--publish=" + opts.get("publish", "on"),
           "--keep-video=" + opts.get("keep_video", "on")]
    if job.get("cat"):
        cmd.append("--cat=" + job["cat"])
    if opts.get("force"):
        cmd.append("--force")

    job["status"] = "运行中"
    proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1,
                            env=env_for_child())
    job["_proc"] = proc
    for line in proc.stdout:
        line = line.rstrip("\n")
        if line.startswith("@@"):
            try:
                ev = json.loads(line[2:])
            except ValueError:
                continue
            kind = ev.get("kind")
            if kind == "step":
                job["step"] = ev.get("label", "")
                job["pct"] = ev.get("pct", job["pct"])
                if ev.get("msg"):
                    append_log(job, "· %s" % ev["msg"])
            elif kind == "log":
                append_log(job, ev.get("msg", ""))
            elif kind == "start":
                job["status"] = "运行中"
            elif kind == "done":
                # 转写有内容、笔记没出来 = 部分完成：笔记才是交付物，不能显示 100%
                partial = bool(ev.get("partial"))
                job["status"] = "部分完成" if partial else "完成"
                job["pct"] = ev.get("pct", 92 if partial else 100)
                if partial:
                    job["error"] = "转写完成，蒸馏笔记未生成（模型接口失败或未配置）"
                job["dir"] = ev.get("dir", "")
                job["note"] = ev.get("note", "")
                job["published"] = ev.get("published", "")
                job["engine"] = ev.get("engine", "")
                job["title"] = ev.get("title") or job["title"]
                job["elapsed"] = ev.get("elapsed", 0)
                job["chars"] = ev.get("chars", 0)
                job["duration"] = ev.get("duration", "")
            elif kind == "error":
                job["status"] = "失败"
                job["error"] = ev.get("msg", "")
                append_log(job, "错误: " + job["error"])
        elif line.strip():
            append_log(job, line)
    proc.wait()
    if job["status"] == "运行中":
        job["status"] = "完成" if proc.returncode == 0 else "失败"
        if proc.returncode != 0 and not job["error"]:
            job["error"] = "流程退出码 %d" % proc.returncode
    job.pop("_proc", None)


def worker():
    while True:
        item = QUEUE.get()
        if item is None:
            continue
        job, opts = item
        try:
            run_job(job, opts)
        except Exception as exc:
            job["status"] = "失败"
            job["error"] = "%s: %s" % (type(exc).__name__, exc)
        finally:
            QUEUE.task_done()


for _ in range(WORKERS):
    threading.Thread(target=worker, daemon=True).start()


# ---------------------------------------------------------------- 历史
def history():
    items = []
    if not os.path.isdir(OUT_ROOT):
        return items
    for name in sorted(os.listdir(OUT_ROOT), reverse=True):
        d = os.path.join(OUT_ROOT, name)
        if not os.path.isdir(d) or name.startswith("_"):
            continue
        note = os.path.join(d, "蒸馏笔记.md")
        tr = os.path.join(d, "转写.txt")
        info = os.path.join(d, "信息.txt")
        title, source = name, ""
        if os.path.exists(info):
            text = open(info, encoding="utf-8").read()
            m = re.search(r"标题:\s*(.+)", text)
            if m:
                title = re.sub(r"#\S+", "", m.group(1))       # 去掉 #话题 标签
                title = re.sub(r"\s+", " ", title).strip(" -—｜|") or name
            m = re.search(r"来源:\s*(.+)", text)
            if m:
                source = m.group(1).strip()
        cat = ""
        if os.path.exists(info):
            m = re.search(r"分类:\s*(.+)", open(info, encoding="utf-8").read())
            if m:
                cat = m.group(1).strip()
        if not cat and _classify:
            try:
                cat = _classify.classify(title)[0]
            except Exception:
                cat = ""
        items.append({
            "dir": d, "name": name, "title": title, "source": source, "cat": cat,
            "has_note": os.path.exists(note), "has_transcript": os.path.exists(tr),
            "mtime": os.path.getmtime(d),
            "size": (os.path.getsize(note) if os.path.exists(note) else 0),
        })
    items.sort(key=lambda x: -x["mtime"])
    return items



# ---------------------------------------------------------------- 抖音收藏
STARTED_AT = time.time()
# ---------------------------------------------------------------- 一键瘦身
# 把 output/<标题>/视频.mp4 转成 48kbps 单声道 音频.m4a 后删原片。
# 逻辑全在 scripts/archive_audio.py，这里只做「算账 / 启动 / 报进度」三件事。
SLIM = {"running": False, "log": [], "started": 0.0, "done": 0, "total": 0,
        "saved_mb": 0.0, "error": ""}


def _media_of(d):
    for n in ("视频.mp4", "视频.mov", "视频.webm"):
        p = os.path.join(d, n)
        if os.path.exists(p):
            return p, n
    return None, None


def slim_scan():
    """扫一遍 output，返回 [{dir,title,file,mb,has_audio}]，只列还有原片的。"""
    import av
    rows = []
    for d in sorted(glob.glob(os.path.join(OUT_ROOT, "*"))):
        if not os.path.isdir(d) or os.path.basename(d).startswith("_"):
            continue
        src, name = _media_of(d)
        if not src:
            continue
        mb = os.path.getsize(src) / 1024 / 1024
        try:
            with av.open(src) as c:
                has = any(st.type == "audio" for st in c.streams)
                dur = float(c.duration) / 1e6 if c.duration else 0
        except Exception:
            has, dur = False, 0
        rows.append(dict(dir=d, title=os.path.basename(d), file=name,
                         mb=round(mb, 1), dur=round(dur, 1), has_audio=has))
    return rows


def slim_plan():
    rows = slim_scan()
    keep = [r for r in rows if r["has_audio"]]
    # 48kbps 单声道 ≈ 每分钟 0.35MB
    est = sum(r["dur"] / 60 * 0.36 for r in keep)
    cur = sum(r["mb"] for r in keep)
    return dict(ok=True, count=len(keep), skipped=len(rows) - len(keep),
                current_mb=round(cur, 1), after_mb=round(est, 1),
                save_mb=round(cur - est, 1), items=keep[:200])


def slim_start():
    rows = [r for r in slim_scan() if r["has_audio"]]
    if not rows:
        return dict(ok=True, note="没有需要瘦身的原片")
    SLIM.update(running=True, log=[], started=time.time(), done=0,
                total=len(rows), saved_mb=0.0, error="")

    def worker():
        bef = sum(r["mb"] for r in rows)
        try:
            p = subprocess.Popen([PY, os.path.join(SCRIPTS, "archive_audio.py"), "--apply"],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, bufsize=1)
            for line in p.stdout:
                line = line.rstrip()
                if not line:
                    continue
                SLIM["log"].append(line)
                del SLIM["log"][:-400]
                if line.startswith("✅"):
                    SLIM["done"] += 1
            p.wait()
        except Exception as e:
            SLIM["error"] = str(e)
        after = sum(r["mb"] for r in slim_scan())
        SLIM.update(running=False, saved_mb=round(max(0.0, bef - after), 1))
        SLIM["log"].append(f"—— 完成：{bef:.1f}MB → {after:.1f}MB，省 {bef - after:.1f}MB")

    threading.Thread(target=worker, daemon=True).start()
    return dict(ok=True, started=True, total=len(rows))


def slim_status():
    d = dict(SLIM)
    d["elapsed"] = round(time.time() - SLIM["started"], 1) if SLIM["started"] else 0
    d["log"] = SLIM["log"][-60:]
    return d


DOUYIN = {"login_proc": None, "sync_proc": None, "syncing": False,
          "result": None, "error": "", "login_log": [], "sync_log": [],
          "importing": False, "import_log": []}
DOUYIN_LOCK = threading.Lock()


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _chrome_alive(port=9444):
    try:
        import urllib.request as _u
        with _u.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=1.2) as r:
            return r.status == 200
    except Exception:
        return False


def douyin_fav_items():
    favs = _read_json(DOUYIN_FAVS, {}) or {}
    items = list((favs.get("items") or {}).values())
    # 新抓到的还没分类 → 就地补一遍（纯规则，很快）
    if _classify and items and any(not it.get("cat") for it in items):
        try:
            _classify.annotate()
            favs = _read_json(DOUYIN_FAVS, {}) or {}
            items = list((favs.get("items") or {}).values())
        except Exception:
            pass
    items.sort(key=lambda x: x.get("first_seen", ""), reverse=True)
    return items, favs.get("updated", "")


def fav_cats(items):
    """{分类: 条数}，按缓存里出现的顺序排。"""
    out = {}
    for it in items:
        c = it.get("cat") or "未分类"
        out[c] = out.get(c, 0) + 1
    return out


def douyin_status():
    st = _read_json(DOUYIN_STATE, {}) or {}
    items, updated = douyin_fav_items()
    return {
        "ok": True,
        "logged_in": bool(st.get("logged_in")),
        "browser_running": _chrome_alive(),
        "note": st.get("note", ""),
        "checked_at": st.get("updated", ""),
        "qr": os.path.exists(DOUYIN_QR),
        "qr_mtime": os.path.getmtime(DOUYIN_QR) if os.path.exists(DOUYIN_QR) else 0,
        "fav_count": len(items),
        "fav_updated": updated,
        "syncing": DOUYIN["syncing"],
        "importing": bool(DOUYIN.get("importing")),
        "syncing_since": DOUYIN.get("started", 0),
        "last_sync": DOUYIN.get("result") or {},
        "error": DOUYIN.get("error", ""),
        "profile": os.path.join(WB_HOME, "chrome-profile"),
        "items": items[:300],
    }


def _tail_log(bucket, line):
    bucket.append(line)
    if len(bucket) > 300:
        del bucket[:-300]


def _run_douyin(args, bucket, on_line=None):
    """跑一个 dy_favs.py 子命令，逐行收日志。"""
    proc = subprocess.Popen([PY, os.path.join(SCRIPTS, "dy_favs.py")] + args,
                            cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1,
                            env=env_for_child())
    out = []
    for line in proc.stdout:
        line = line.rstrip("\n")
        if not line:
            continue
        if "DeprecationWarning" in line or line.startswith("  from ") \
                or line.startswith("  warnings."):
            continue
        _tail_log(bucket, line)
        out.append(line)
        if on_line:
            on_line(line)
    proc.wait()
    return proc.returncode, out


def douyin_import_chrome():
    """把本机 Chrome 的抖音登录态搬到专用 profile（同步执行）。"""
    DOUYIN["importing"] = True
    DOUYIN["import_log"] = []
    try:
        code, out = _run_douyin(["import"], DOUYIN["import_log"])
        data = {}
        for line in reversed(out):
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    break
                except ValueError:
                    continue
        data.setdefault("ok", code == 0)
        data["log"] = DOUYIN["import_log"][-25:]
        if not data.get("ok") and not data.get("note"):
            data["note"] = "导入没成功，改扫码吧（%s）" % ("/".join(data["log"][-2:]) or "无输出")
        douyin_status()
        return data
    finally:
        DOUYIN["importing"] = False


def douyin_login_bg(mode, wait):
    def run():
        code, out = _run_douyin(["login", "--mode", mode, "--wait", str(wait)],
                                DOUYIN["login_log"])
        DOUYIN["login_exit"] = code
        # 登录一成功就顺手抓一次收藏，省得用户再点一下
        st = _read_json(DOUYIN_STATE, {}) or {}
        if st.get("logged_in"):
            DOUYIN["login_note"] = "登录成功，正在抓收藏夹…"
            douyin_sync_bg(80, False)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def douyin_sync_bg(limit, only_new, headful=False):
    if DOUYIN["syncing"]:
        return False
    DOUYIN["syncing"] = True
    DOUYIN["started"] = time.time()
    DOUYIN["error"] = ""
    DOUYIN["result"] = None

    def run():
        args = ["sync", "--limit", str(limit)]
        if headful:
            args.append("--headful")
        try:
            code, out = _run_douyin(args, DOUYIN["sync_log"])
            data = {}
            for line in reversed(out):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        data = json.loads(line)
                        break
                    except ValueError:
                        continue
            if not data:
                data = {"ok": False, "note": "同步没有返回数据（退出码 %d）" % code}
            if data.get("ok") and only_new:
                data["items"] = [it for it in data.get("items", [])
                                 if it.get("first_seen") == data.get("updated")]
            DOUYIN["result"] = data
            if not data.get("ok"):
                DOUYIN["error"] = data.get("note", "同步失败")
        except Exception as exc:
            DOUYIN["error"] = "%s: %s" % (type(exc).__name__, exc)
        finally:
            DOUYIN["syncing"] = False

    threading.Thread(target=run, daemon=True).start()
    return True


QUEUED_PATH = os.path.join(WB_HOME, "queued_ids.json")


def queued_ids():
    return _read_json(QUEUED_PATH, {}) or {}


def mark_queued(ids, jobs=None):
    data = queued_ids()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for i, jid in zip(ids, (jobs or [None] * len(ids))):
        data[i] = {"at": now, "job": jid}
    try:
        os.makedirs(WB_HOME, exist_ok=True)
        with open(QUEUED_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


def douyin_queue(ids, opts):
    items, _ = douyin_fav_items()
    by_id = {it["id"]: it for it in items}
    want_cat = (opts or {}).get("cat") or ""
    if want_cat:
        # 整类排队：把这一类里没跑过的都收进来
        ids = [it["id"] for it in items if (it.get("cat") or "未分类") == want_cat]
    done = queued_ids()
    force = bool((opts or {}).get("force"))
    picked, skipped = [], []
    for i in ids:
        it = by_id.get(i)
        if not it:
            continue
        if not force and i in done:
            skipped.append(i)
            continue
        picked.append((i, it.get("url") or ("https://www.douyin.com/video/" + i),
                      it.get("cat") or ""))
    if not picked:
        msg = ("「%s」这一类没有可跑的了（都跑过或没有视频）" % want_cat) if want_cat \
              else "这些都已经跑过了（勾 force 可重跑）"
        return {"ok": True, "jobs": [], "queued": 0, "skipped": len(skipped),
                "cat": want_cat, "note": msg}
    jobs, ids2 = [], []
    for vid, u, cat in picked:
        job = new_job(u, cat)
        QUEUE.put((job, opts))
        jobs.append(job["id"])
        ids2.append(vid)
    mark_queued(ids2, jobs)
    return {"ok": True, "jobs": jobs, "queued": len(jobs), "skipped": len(skipped)}


AUTOSYNC = {"last": 0, "running": False, "queued": 0, "at": "", "note": ""}


def autosync_loop():
    """DOUYIN_AUTOSYNC=on 时，每 N 分钟自动抓一次收藏夹，把新视频排队。"""
    while True:
        time.sleep(20)
        env = read_env()
        if str(env.get("DOUYIN_AUTOSYNC", "off")).strip().lower() not in ("on", "1", "yes", "true"):
            continue
        try:
            every = max(5, int(env.get("DOUYIN_AUTOSYNC_MIN", "30"))) * 60
        except ValueError:
            every = 1800
        if AUTOSYNC["running"] or DOUYIN["syncing"]:
            continue
        if time.time() - AUTOSYNC["last"] < every:
            continue
        AUTOSYNC["running"] = True
        AUTOSYNC["last"] = time.time()
        try:
            if not douyin_sync_bg(int(env.get("DOUYIN_AUTOSYNC_LIMIT", "60")), True):
                continue
            for _ in range(240):
                if not DOUYIN["syncing"]:
                    break
                time.sleep(2)
            r = DOUYIN.get("result") or {}
            if not r.get("ok"):
                AUTOSYNC["note"] = r.get("note") or "同步失败"
                continue
            ids = [it["id"] for it in (r.get("items") or [])]
            AUTOSYNC["note"] = "同步 %d 条 / 新 %d 条" % (r.get("count", 0), len(ids))
            if ids:
                q = douyin_queue(ids, {"asr": env.get("DOUYIN_AUTOSYNC_ASR", "auto"),
                                       "distill": env.get("DOUYIN_AUTOSYNC_DISTILL", "on"),
                                       "publish": env.get("DOUYIN_AUTOSYNC_PUBLISH", "on")})
                AUTOSYNC["queued"] = q.get("queued", 0)
                AUTOSYNC["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        except Exception as exc:
            AUTOSYNC["note"] = "%s: %s" % (type(exc).__name__, exc)
        finally:
            AUTOSYNC["running"] = False


def health(port):
    env = read_env()
    items, _ = douyin_fav_items()
    return {
        "ok": True, "server": "video-workbench", "version": SERVER_VERSION,
        "port": port, "pid": os.getpid(),
        "url": "http://127.0.0.1:%d" % port,
        "uptime_sec": int(time.time() - STARTED_AT),
        "jobs_total": len(JOBS),
        "jobs_running": len([j for j in JOBS.values()
                             if j.get("status") in ("运行中", "排队中")]),
        "history_count": len(history()),
        "asr_provider": env.get("ASR_PROVIDER", ""),
        "distill_provider": env.get("DISTILL_PROVIDER", ""),
        "distill_model": env.get("DISTILL_MODEL", ""),
        "obsidian_vault": env.get("OBSIDIAN_VAULT", ""),
        "douyin_logged_in": bool((_read_json(DOUYIN_STATE, {}) or {}).get("logged_in")),
        "douyin_fav_count": len(items),
        "douyin_autosync": str(env.get("DOUYIN_AUTOSYNC", "off")).lower() == "on",
        "douyin_autosync_min": env.get("DOUYIN_AUTOSYNC_MIN", "30"),
        "autosync": AUTOSYNC,
        "python": PY,
        "root": ROOT,
        "mcp_http": "/mcp",
        "mcp_stdio": os.path.join(HERE, "mcp_server.py"),
        "output_dir": OUT_ROOT,
    }


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "Workbench/1.0"

    def log_message(self, fmt, *args):
        if "api/jobs" in (args[0] if args else ""):
            return
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")

        if path in ("/api/health", "/health"):
            return self._send(200, health(self.server.server_address[1]))

        if path == "/api/slim/status":
            return self._send(200, slim_status())

        if path == "/api/slim":
            return self._send(200, slim_plan())

        if path == "/api/douyin/status":
            return self._send(200, douyin_status())

        if path == "/api/douyin/favs":
            items, updated = douyin_fav_items()
            return self._send(200, {"ok": True, "updated": updated,
                                    "count": len(items), "items": items,
                                    "cats": fav_cats(items)})

        if path == "/api/douyin/sync/status":
            return self._send(200, {"ok": True, "syncing": DOUYIN["syncing"],
                                    "result": DOUYIN.get("result"),
                                    "error": DOUYIN.get("error", ""),
                                    "log": DOUYIN["sync_log"][-40:],
                                    "login_log": DOUYIN["login_log"][-40:]})

        if path == "/api/cover":
            # 封面本地缓存代理：抖音 CDN 要 Referer，直接从页面加载容易被拒
            cid = (qs.get("id") or [""])[0].strip()
            if not re.match(r"^[0-9A-Za-z_\-]{6,40}$", cid or ""):
                return self._send(400, {"error": "id 不对"})
            fp = os.path.join(COVER_DIR, cid + ".jpg")
            if not os.path.exists(fp):
                url = ""
                try:
                    with open(DOUYIN_FAVS, encoding="utf-8") as f:
                        url = ((json.load(f).get("items") or {}).get(cid) or {}).get("cover") or ""
                except Exception:
                    url = ""
                if not url:
                    return self._send(404, {"error": "没有这张封面"})
                try:
                    os.makedirs(COVER_DIR, exist_ok=True)
                    req = urllib.request.Request(url, headers={
                        "Referer": "https://www.douyin.com/",
                        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36",
                    })
                    # 本机可能挂着代理（自签根证书），封面只是公开缩略图，跳过校验
                    ctx = ssl._create_unverified_context()
                    with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
                        data = r.read()
                    if len(data) > 200:
                        with open(fp + ".tmp", "wb") as f:
                            f.write(data)
                        os.replace(fp + ".tmp", fp)
                except Exception:
                    if not os.path.exists(fp):
                        return self._send(404, {"error": "封面下载失败"})
            try:
                with open(fp, "rb") as f:
                    data = f.read()
            except Exception:
                return self._send(404, {"error": "封面读不到"})
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/douyin/qr":
            if not os.path.exists(DOUYIN_QR):
                return self._send(404, {"error": "还没有二维码，先点扫码登录"})
            with open(DOUYIN_QR, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/mcp":
            return self._send(200, {
                "ok": True,
                "transport": "streamable-http (JSON-RPC 2.0, POST /mcp)",
                "stdio": os.path.join(HERE, "mcp_server.py"),
                "tools": [t["name"] for t in mcp_tools.TOOLS] if mcp_tools else [],
            })

        if path == "/api/config":
            env = read_env()
            out = {}
            for k, _ in CONFIG_KEYS:
                if k in SECRET_KEYS:
                    out[k] = ""
                    out[k + "_set"] = bool(env.get(k))
                else:
                    out[k] = env.get(k, "")
            out["vault_exists"] = os.path.isdir(env.get("OBSIDIAN_VAULT", ""))
            out["python"] = PY
            out["mcp_stdio"] = os.path.join(HERE, "mcp_server.py")
            out["root"] = ROOT
            return self._send(200, out)

        if path == "/api/jobs":
            with LOCK:
                jobs = [dict(j) for j in JOBS.values() if "_proc" not in j or True]
            for j in jobs:
                j.pop("_proc", None)
            jobs.sort(key=lambda x: -x["started"])
            return self._send(200, jobs)

        if path == "/api/history":
            return self._send(200, history())

        if path == "/api/note":
            d = qs.get("dir", [""])[0]
            fname = qs.get("file", ["蒸馏笔记.md"])[0]
            safe = os.path.realpath(os.path.join(d, fname))
            if not safe.startswith(os.path.realpath(OUT_ROOT)):
                return self._send(403, {"error": "只能读 output 目录里的文件"})
            if not os.path.exists(safe):
                return self._send(404, {"error": "文件不存在: " + fname})
            return self._send(200, {"content": open(safe, encoding="utf-8").read(),
                                    "path": safe, "name": fname})

        if path == "/api/media":
            d = qs.get("dir", [""])[0]
            name = qs.get("file", ["视频.mp4"])[0]
            safe = os.path.realpath(os.path.join(d, name))
            if not safe.startswith(os.path.realpath(OUT_ROOT)) or not os.path.exists(safe):
                return self._send(404, {"error": "媒体不存在"})
            return self._send_media(safe)

        if path == "/api/export":
            d = qs.get("dir", [""])[0]
            fmt = qs.get("fmt", ["md"])[0]
            return self._export(d, fmt)

        if path == "/api/vault":
            env = read_env()
            return self._send(200, {"vault": env.get("OBSIDIAN_VAULT", ""),
                                    "subdir": env.get("OBSIDIAN_SUBDIR", "")})

        return self._send(404, {"error": "not found"})

    # ---------------- 媒体流（支持 Range，播放器才能拖动）
    def _send_media(self, filepath):
        size = os.path.getsize(filepath)
        ctype = "video/mp4" if filepath.endswith(".mp4") else \
            "audio/mp4" if filepath.endswith(".m4a") else "application/octet-stream"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng and rng.startswith("bytes="):
            part = rng[6:].split("-")
            try:
                start = int(part[0]) if part[0] else 0
                end = int(part[1]) if len(part) > 1 and part[1] else size - 1
                end = min(end, size - 1)
                code = 206
            except ValueError:
                start, end = 0, size - 1
        length = max(0, end - start + 1)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        with open(filepath, "rb") as f:
            f.seek(start)
            remain = length
            while remain > 0:
                chunk = f.read(min(65536, remain))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remain -= len(chunk)

    # ---------------- 导出
    def _export(self, d, fmt):
        safe_dir = os.path.realpath(d)
        if not safe_dir.startswith(os.path.realpath(OUT_ROOT)):
            return self._send(403, {"error": "只能导出 output 目录"})
        note = os.path.join(safe_dir, "蒸馏笔记.md")
        tr = os.path.join(safe_dir, "转写.txt")
        name = os.path.basename(safe_dir)
        if fmt == "md":
            if not os.path.exists(note):
                return self._send(404, {"error": "还没有笔记"})
            return self._send(200, open(note, encoding="utf-8").read(),
                              "text/markdown; charset=utf-8")
        if fmt == "txt":
            if not os.path.exists(tr):
                return self._send(404, {"error": "还没有转写稿"})
            return self._send(200, open(tr, encoding="utf-8").read(),
                              "text/plain; charset=utf-8")
        if fmt == "srt":
            if not os.path.exists(tr):
                return self._send(404, {"error": "还没有转写稿"})
            return self._send(200, to_srt(open(tr, encoding="utf-8").read()),
                              "application/x-subrip; charset=utf-8")
        return self._send(400, {"error": "不支持的格式"})

    def do_HEAD(self):
        """前端用它探测某个产出目录里到底有没有视频文件。"""
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/media":
            d = qs.get("dir", [""])[0]
            name = qs.get("file", ["视频.mp4"])[0]
            safe = os.path.realpath(os.path.join(d, name))
            if not safe.startswith(os.path.realpath(OUT_ROOT)) or not os.path.exists(safe):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            size = os.path.getsize(safe)
            ctype = "video/mp4" if safe.endswith(".mp4") else "audio/mp4"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path

        if path == "/api/config":
            updates = self._json_body()
            # 密钥留空表示"不改"
            for k in list(updates):
                if k in SECRET_KEYS and not updates[k]:
                    updates.pop(k)
            env = write_env(updates)
            return self._send(200, {"ok": True, "config": {k: env.get(k, "") for k, _ in CONFIG_KEYS
                                                          if k not in SECRET_KEYS}})

        if path == "/api/run":
            body = self._json_body()
            urls = [u.strip() for u in (body.get("urls") or []) if u.strip()]
            if not urls:
                return self._send(400, {"error": "没有链接"})
            opts = {
                "asr": body.get("asr", "auto"),
                "distill": body.get("distill", "on"),
                "publish": body.get("publish", "on"),
                "keep_video": body.get("keep_video", "on"),
                "force": bool(body.get("force")),
            }
            jobs = []
            for u in urls:
                job = new_job(u)
                QUEUE.put((job, opts))
                jobs.append(job["id"])
            return self._send(200, {"ok": True, "jobs": jobs})

        if path == "/api/cancel":
            jid = self._json_body().get("id")
            with LOCK:
                job = JOBS.get(jid)
            if job and job.get("_proc"):
                try:
                    job["_proc"].terminate()
                    job["status"] = "已取消"
                except OSError:
                    pass
            return self._send(200, {"ok": True})

        if path == "/api/note":
            body = self._json_body()
            d = body.get("dir", "")
            fname = body.get("file", "蒸馏笔记.md")
            safe = os.path.realpath(os.path.join(d, fname))
            if not safe.startswith(os.path.realpath(OUT_ROOT)):
                return self._send(403, {"error": "只能改 output 目录里的文件"})
            with open(safe, "w", encoding="utf-8") as f:
                f.write(body.get("content", ""))
            return self._send(200, {"ok": True, "path": safe})

        if path == "/api/reveal":
            target = self._json_body().get("path", "")
            safe = os.path.realpath(target)
            root = os.path.realpath(OUT_ROOT)
            vault = os.path.realpath(read_env().get("OBSIDIAN_VAULT", "/nonexistent"))
            if not (safe.startswith(root) or safe.startswith(vault)):
                return self._send(403, {"error": "只能打开工作区内的路径"})
            if not os.path.exists(safe):
                return self._send(404, {"error": "路径不存在"})
            subprocess.Popen(["open", "-R", safe] if os.path.isfile(safe) else ["open", safe])
            return self._send(200, {"ok": True})

        if path == "/api/openfile":
            target = self._json_body().get("path", "")
            safe = os.path.realpath(target)
            if not (safe.startswith(os.path.realpath(OUT_ROOT))
                    or safe.startswith(os.path.realpath(read_env().get("OBSIDIAN_VAULT", "/x")))):
                return self._send(403, {"error": "只能打开工作区内的路径"})
            if os.path.exists(safe):
                subprocess.Popen(["open", safe])
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "路径不存在"})

        if path == "/api/douyin/login":
            body = self._json_body()
            mode = body.get("mode") or "window"
            wait = int(body.get("wait") or 600)
            douyin_login_bg(mode, wait)
            return self._send(200, {"ok": True, "mode": mode,
                                    "note": "已拉起专用 Chrome，登录完成后自动记录"})

        if path == "/api/douyin/import":
            return self._send(200, douyin_import_chrome())

        if path == "/api/slim":
            body = self._json_body()
            if body.get("apply"):
                if SLIM["running"]:
                    return self._send(409, {"ok": False, "error": "瘦身已经在跑了"})
                return self._send(200, slim_start())
            return self._send(200, slim_plan())

        if path == "/api/douyin/sync":
            body = self._json_body()
            limit = int(body.get("limit") or 80)
            only_new = bool(body.get("only_new", False))
            if not douyin_sync_bg(limit, only_new, bool(body.get("headful"))):
                return self._send(409, {"ok": False, "error": "已经有一个同步在跑了"})
            return self._send(200, {"ok": True, "started": True, "limit": limit})

        if path == "/api/douyin/classify":
            body = self._json_body()
            if not _classify:
                return self._send(500, {"ok": False, "error": "分类器没加载起来"})
            r = _classify.annotate(force=bool(body.get("force")))
            items, _u = douyin_fav_items()
            r["cats"] = fav_cats(items)
            return self._send(200, r)

        if path == "/api/douyin/queue":
            body = self._json_body()
            ids = [str(i) for i in (body.get("ids") or [])]
            opts = {"asr": body.get("asr", "auto"),
                    "distill": body.get("distill", "on"),
                    "publish": body.get("publish", "on"),
                    "keep_video": body.get("keep_video", "on"),
                    "force": bool(body.get("force")),
                    "cat": body.get("cat", "")}
            return self._send(200, douyin_queue(ids, opts))

        if path == "/api/douyin/verify":
            def run():
                _run_douyin(["status"], DOUYIN["login_log"])
            threading.Thread(target=run, daemon=True).start()
            return self._send(200, {"ok": True, "note": "已刷新登录态"})

        if path == "/api/douyin/stop":
            os.system("pkill -f 'user-data-dir=%s'" % os.path.join(WB_HOME, "chrome-profile"))
            return self._send(200, {"ok": True, "note": "已关闭专用 Chrome"})

        if path == "/mcp":
            msg = self._json_body()
            if not mcp_tools:
                return self._send(503, {"error": "MCP 模块没加载起来"})
            if isinstance(msg, list):
                resp = [mcp_tools.handle_rpc(m) for m in msg]
                resp = [r for r in resp if r is not None]
            else:
                resp = mcp_tools.handle_rpc(msg)
            if resp is None:
                return self._send(202, {"ok": True})
            return self._send(200, resp)

        if path == "/api/test":
            what = self._json_body().get("what", "model")
            if what == "asr":
                # 只有 siliconflow / groq 才是云端引擎。local 表示离线跑，
                # 以前这里会把 "local" 直接丢给转写脚本，结果报一句莫名其妙的
                # 「未知 provider: local」——用户以为云端坏了，其实压根没开云端。
                cfg = read_env()
                provider = (cfg.get("ASR_PROVIDER") or "").strip().lower()
                if provider == "auto":
                    provider = "siliconflow"   # auto 的先试目标就是它
                if provider not in ("siliconflow", "groq"):
                    return self._send(200, {"ok": False, "output": (
                        "当前转写引擎是「本地离线」（%s），没有启用云端，所以没有云端可测。\n"
                        "本地转写不受影响，只是慢一些。\n"
                        "要测云端：设置 → 转写引擎 → 改成 siliconflow 或 groq，填好密钥再点一次。"
                        % (provider or "未设置"))})
                key_name = "SILICONFLOW_API_KEY" if provider == "siliconflow" else "GROQ_API_KEY"
                if not (cfg.get(key_name) or "").strip():
                    return self._send(200, {"ok": False, "output": (
                        "转写引擎选了 %s，但 %s 是空的，跑不了。\n"
                        "去对应平台注册拿一个 Key 填进设置里。" % (provider, key_name))})
                cmd = [PY, os.path.join(SCRIPTS, "transcribe_cloud.py"), "--selftest", provider]
            else:
                cmd = [PY, "-c",
                       "import sys; sys.path.insert(0, %r);"
                       "import distill; p,b,k,m = distill.provider_config();"
                       "ok,why = distill.probe(b,k,m);"
                       "print(('可用' if ok else '不可用') + ' | ' + why + ' | 模型 ' + m)"
                       % SCRIPTS]
            r = subprocess.run(cmd, capture_output=True, text=True, env=env_for_child(), timeout=180)
            return self._send(200, {"ok": r.returncode == 0,
                                    "output": (r.stdout + r.stderr)[-1500:]})

        return self._send(404, {"error": "not found"})


def main():
    port = int(os.environ.get("WB_PORT", "8765") or 8765)
    open_browser = True
    for a in sys.argv[1:]:
        if a.startswith("--port"):
            port = int(a.split("=")[1]) if "=" in a else int(sys.argv[sys.argv.index(a) + 1])
        if a == "--no-browser":
            open_browser = False

    os.makedirs(OUT_ROOT, exist_ok=True)
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d" % port
    try:
        with open(os.path.join(RUNTIME_DIR, "server.json"), "w", encoding="utf-8") as f:
            json.dump({"port": port, "pid": os.getpid(), "url": url,
                       "started": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
    except OSError:
        pass
    threading.Thread(target=autosync_loop, daemon=True).start()
    print("=" * 56)
    print("  视频转笔记工作台  v%s" % SERVER_VERSION)
    print("  " + url)
    print("  MCP(HTTP) : %s/mcp" % url)
    print("  MCP(stdio): %s" % os.path.join(HERE, "mcp_server.py"))
    print("  关掉这个窗口即停止。" + ("（已自动打开浏览器）" if open_browser else ""))
    print("=" * 56)
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
