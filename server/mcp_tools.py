#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作台的 MCP 工具定义（纯标准库，不依赖 mcp 包）。

两种接法共用这一份工具表：
    1. `server/mcp_server.py`  —— stdio 版，给 Claude Desktop / Cursor / 其他 harness
    2. 工作台自己的 `POST /mcp`  —— HTTP JSON-RPC 版，给能发 HTTP 的 agent

所有工具都是对本机 127.0.0.1:<port> 的 HTTP 接口做一层包装，
服务没起来会自动帮你拉起来（ensure_server）。
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPTS = os.path.join(ROOT, "scripts")
RUNTIME_DIR = os.path.join(ROOT, ".runtime")
RUNTIME = os.path.join(RUNTIME_DIR, "server.json")
PY = sys.executable or "/usr/local/bin/python3"
SERVER_NAME = "video-workbench"
SERVER_VERSION = "1.1.0"
PROTOCOL_FALLBACK = "2024-11-05"


# ---------------------------------------------------------------- 连接工作台
def read_runtime():
    if os.path.exists(RUNTIME):
        try:
            with open(RUNTIME, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def base_url():
    rt = read_runtime()
    port = rt.get("port") or os.environ.get("WB_PORT") or 8765
    return "http://127.0.0.1:%d" % int(port)


def _http(path, payload=None, timeout=120, method=None):
    url = base_url() + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except ValueError:
        return {"raw": raw}


def _probe(port, timeout=2.0):
    """直连某个端口探活，命中返回 health 字典。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % int(port),
                                    timeout=timeout) as r:
            if r.status == 200:
                return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        pass
    return None


def ensure_server(start=True):
    """服务没在跑就拉起来，返回 (ok, 说明)。"""
    # 先看 runtime 文件记的端口，再看默认 8765——避免明明有服务却另起一个
    for port in (read_runtime().get("port"), os.environ.get("WB_PORT"), 8765):
        if not port:
            continue
        if _probe(port):
            return True, "已在运行"
    if not start:
        return False, "工作台没启动"
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    port = _free_port(int(os.environ.get("WB_PORT") or 8765))
    subprocess.Popen([PY, os.path.join(HERE, "app.py"), "--port=%d" % port,
                      "--no-browser"],
                     cwd=ROOT, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(80):
        time.sleep(0.25)
        if _probe(port, timeout=1.5):
            return True, "已自动启动（端口 %d）" % port
    return False, "自动启动失败"


def _wait_sync(timeout=420):
    """等后台同步跑完，返回最终结果。"""
    end = time.time() + timeout
    while time.time() < end:
        st = _http("/api/douyin/sync/status")
        if not st.get("syncing"):
            return st.get("result") or {"ok": False, "note": "同步没有返回结果"}
        time.sleep(2)
    return {"ok": False, "note": "同步超时（%d 秒）" % timeout}


def _free_port(start):
    for p in range(start, start + 40):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    return start


# ---------------------------------------------------------------- 工具表
def _s(**kw):
    """JSON Schema 快捷写法。"""
    props = {}
    for k, v in kw.items():
        if isinstance(v, tuple):
            props[k] = {"type": v[0], "description": v[1]}
        else:
            props[k] = v
    return {"type": "object", "properties": props}


TOOLS = [
    {
        "name": "wb_health",
        "description": "工作台健康检查：是否在跑、端口、任务数、历史产出数、转写/蒸馏引擎配置。",
        "inputSchema": _s(),
    },
    {
        "name": "wb_queue_videos",
        "description": "把一批视频链接加入处理队列（解析→下载→转写→蒸馏→落 Obsidian）。"
                       "urls 支持抖音/B站/YouTube 链接或本地文件绝对路径，也接受多行文本。",
        "inputSchema": _s(
            urls=("array", "视频链接数组；与 text 二选一"),
            text=("string", "多行文本，一行一个链接"),
            asr=("string", "转写引擎：local | auto | siliconflow | groq，默认 auto"),
            distill=("boolean", "是否出蒸馏笔记，默认 true"),
            publish=("boolean", "是否落进 Obsidian，默认 true"),
            keep_video=("boolean", "是否保留原片，默认 true"),
        ),
    },
    {
        "name": "wb_list_jobs",
        "description": "列出任务（含状态、进度、当前步骤、日志尾部）。",
        "inputSchema": _s(limit=("integer", "最多返回几条，默认 20")),
    },
    {
        "name": "wb_get_job",
        "description": "看单个任务的详情与日志。",
        "inputSchema": _s(id=("string", "任务 id")),
    },
    {
        "name": "wb_cancel_job",
        "description": "取消一个正在跑的任务。",
        "inputSchema": _s(id=("string", "任务 id")),
    },
    {
        "name": "wb_wait_jobs",
        "description": "阻塞等待任务跑完（或超时），返回最终状态。适合让 agent 串行编排。",
        "inputSchema": _s(ids=("array", "任务 id 数组；留空=等全部在跑的任务"),
                          timeout=("integer", "最长等待秒数，默认 900"),),
    },
    {
        "name": "wb_history",
        "description": "列出 output 目录里的历史产出（标题、是否有笔记、时间）。",
        "inputSchema": _s(limit=("integer", "默认 30")),
    },
    {
        "name": "wb_read_note",
        "description": "读某次产出的笔记或转写稿。dir 可传绝对路径或输出目录名/标题关键词。",
        "inputSchema": _s(dir=("string", "产出目录（绝对路径或目录名）"),
                          file=("string", "蒸馏笔记.md | 转写.txt | 信息.txt，默认蒸馏笔记.md")),
    },
    {
        "name": "wb_write_note",
        "description": "覆盖写某个产出目录里的笔记文件（改完自动生效到 Obsidian 的副本需要重新落盘）。",
        "inputSchema": _s(dir=("string", "产出目录"), content=("string", "Markdown 全文"),
                          file=("string", "默认蒸馏笔记.md")),
    },
    {
        "name": "wb_config_get",
        "description": "读配置（密钥只返回是否已填）。",
        "inputSchema": _s(),
    },
    {
        "name": "wb_config_set",
        "description": "改配置（写进 .env，立即生效）。values 是键值对象，例如 "
                       "{\"DISTILL_PROVIDER\":\"zhipu\",\"DISTILL_MODEL\":\"glm-4.7-flash\"}。",
        "inputSchema": _s(values=("object", "要改的键值对")),
    },
    {
        "name": "wb_douyin_status",
        "description": "抖音登录态 + 收藏夹缓存状态（是否登录、已缓存多少条、最近同步时间）。",
        "inputSchema": _s(),
    },
    {
        "name": "wb_douyin_login",
        "description": "打开专用 Chrome 登录抖音。mode=window 弹出可见窗口（推荐，用户扫码/过验证码）；"
                       "mode=qr 无头截图二维码，返回二维码文件路径。登录成功后自动写入登录态。",
        "inputSchema": _s(mode=("string", "window | qr，默认 window"),
                          wait=("integer", "最长等待秒数，默认 600")),
    },
    {
        "name": "wb_douyin_import",
        "description": ("把本机 Chrome 里的抖音登录态搬进工作台专用浏览器（不用扫码）。"
                        "返回 ok / cookies / fav_count / note；note 会说明是不是登录已过期。"),
        "inputSchema": _s(),
    },
    {
        "name": "wb_douyin_favorites",
        "description": "抓取抖音收藏夹里的视频链接（自动滚动加载、去重、缓存）。返回 id/标题/封面/链接。",
        "inputSchema": _s(limit=("integer", "最多抓多少条，默认 80"),
                          only_new=("boolean", "只返回缓存里没有的新视频")),
    },
    {
        "name": "wb_douyin_sync_and_queue",
        "description": "一条龙：抓抖音收藏夹 → 把新视频直接加入处理队列。"
                       "等于 wb_douyin_favorites + wb_queue_videos。",
        "inputSchema": _s(limit=("integer", "最多抓多少条，默认 80"),
                          only_new=("boolean", "只跑新增的，默认 true"),
                          asr=("string", "转写引擎，默认 auto"),
                          publish=("boolean", "是否落 Obsidian，默认 true")),
    },
    {
        "name": "wb_douyin_classify",
        "description": "给收藏视频按标题分类（本地规则，不花 token），返回每个分类的条数。"
                       "force=true 重新分一遍；cat=某类名时同时把这一类排队（配合 queue=true）。",
        "inputSchema": _s(force=("boolean", "重新分类，默认 false（已分过的不动）"),
                          cat=("string", "只返回这一类"),
                          queue=("boolean", "true 时把该类整类加入处理队列，默认 false")),
    },
    {
        "name": "wb_export",
        "description": "导出某次产出：md / txt / srt，返回文本内容。",
        "inputSchema": _s(dir=("string", "产出目录"), fmt=("string", "md | txt | srt，默认 md")),
    },
]


# ---------------------------------------------------------------- 工具实现
def _need(args, key):
    v = args.get(key)
    if v in (None, "", [], {}):
        raise ValueError("缺少参数 %s" % key)
    return v


def _resolve_dir(arg):
    """目录名 → 绝对路径。"""
    if not arg:
        raise ValueError("缺少 dir")
    arg = arg.strip()
    if os.path.isdir(arg):
        return os.path.abspath(arg)
    base = os.path.join(ROOT, "output")
    cand = os.path.join(base, arg)
    if os.path.isdir(cand):
        return cand
    items = _http("/api/history")
    for it in items:
        if arg in it.get("title", "") or arg in it.get("name", ""):
            return it["dir"]
    names = [it.get("name", "") for it in items][:6]
    raise ValueError("找不到产出目录：%s。现有的有：%s" % (arg, " / ".join(names) or "（还没有产出）"))


def _as_urls(args):
    urls = list(args.get("urls") or [])
    text = (args.get("text") or "").strip()
    if text:
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    urls = [u for u in urls if u]
    if not urls:
        raise ValueError("没有链接")
    return urls


def call_tool(name, args):
    args = args or {}

    if name == "wb_health":
        ok, note = ensure_server()
        if not ok:
            return {"ok": False, "error": note}
        h = _http("/api/health")
        h["server"] = note
        return h

    if name == "wb_queue_videos":
        ensure_server()
        urls = _as_urls(args)
        body = {
            "urls": urls,
            "asr": args.get("asr", "auto"),
            "distill": "on" if args.get("distill", True) else "off",
            "publish": "on" if args.get("publish", True) else "off",
            "keep_video": "on" if args.get("keep_video", True) else "off",
        }
        r = _http("/api/run", body)
        r["queued"] = len(r.get("jobs", []))
        return r

    if name == "wb_list_jobs":
        ensure_server()
        jobs = _http("/api/jobs")
        limit = int(args.get("limit") or 20)
        slim = []
        for j in jobs[:limit]:
            slim.append({k: j.get(k) for k in
                         ("id", "title", "status", "pct", "step", "error", "dir",
                          "elapsed", "chars", "duration", "url")})
            slim[-1]["log_tail"] = (j.get("log") or [])[-8:]
        return {"count": len(jobs), "jobs": slim}

    if name == "wb_get_job":
        ensure_server()
        jid = _need(args, "id")
        for j in _http("/api/jobs"):
            if j.get("id") == jid:
                return j
        raise ValueError("没有这个任务：%s" % jid)

    if name == "wb_cancel_job":
        ensure_server()
        return _http("/api/cancel", {"id": _need(args, "id")})

    if name == "wb_wait_jobs":
        ensure_server()
        ids = set(args.get("ids") or [])
        timeout = int(args.get("timeout") or 900)
        end = time.time() + timeout
        last = {}
        first_round = True
        while time.time() < end:
            jobs = _http("/api/jobs")
            sel = [j for j in jobs if (not ids or j.get("id") in ids)]
            last = {j["id"]: {"status": j.get("status"), "pct": j.get("pct"),
                              "step": j.get("step"), "title": j.get("title")}
                    for j in sel}
            busy = [j for j in sel if j.get("status") in ("运行中", "排队中")]
            if not busy and sel:
                return {"ok": True, "done": last, "done_count": len(sel)}
            if first_round and not sel:
                return {"ok": True, "done": {}, "done_count": 0,
                        "note": "队列里没有任务（不用等）"}
            first_round = False
            time.sleep(2)
        return {"ok": False, "timeout": True, "state": last}

    if name == "wb_history":
        ensure_server()
        items = _http("/api/history")
        limit = int(args.get("limit") or 30)
        return {"count": len(items), "items": items[:limit]}

    if name == "wb_read_note":
        ensure_server()
        d = _resolve_dir(args.get("dir"))
        fname = args.get("file") or "蒸馏笔记.md"
        q = urllib.parse.urlencode({"dir": d, "file": fname})
        r = _http("/api/note?" + q)
        return r

    if name == "wb_write_note":
        ensure_server()
        d = _resolve_dir(args.get("dir"))
        return _http("/api/note", {"dir": d,
                                   "file": args.get("file") or "蒸馏笔记.md",
                                   "content": _need(args, "content")})

    if name == "wb_config_get":
        ensure_server()
        return _http("/api/config")

    if name == "wb_config_set":
        ensure_server()
        return _http("/api/config", _need(args, "values"))

    if name == "wb_douyin_status":
        ensure_server()
        return _http("/api/douyin/status")

    if name == "wb_douyin_login":
        ensure_server()
        mode = args.get("mode") or "window"
        wait = int(args.get("wait") or 600)
        kick = _http("/api/douyin/login", {"mode": mode, "wait": wait})
        # 阻塞到「扫码完成」或超时，别让 agent 拿到一个"已拉起"就以为登录好了
        end = time.time() + wait
        while time.time() < end:
            st = _http("/api/douyin/status")
            if st.get("logged_in"):
                return {"ok": True, "logged_in": True, "mode": mode,
                        "fav_count": st.get("fav_count", 0),
                        "note": "扫码成功，已自动抓一次收藏"}
            time.sleep(2)
        st = _http("/api/douyin/status")
        return {"ok": False, "logged_in": bool(st.get("logged_in")), "mode": mode,
                "note": "等太久没扫，二维码可能过期了；再调一次本工具重开窗口"}

    if name == "wb_douyin_import":
        ensure_server()
        return _http("/api/douyin/import", {}, timeout=300)

    if name == "wb_douyin_classify":
        ensure_server()
        r = _http("/api/douyin/classify", {"force": bool(args.get("force", False))})
        cats = r.get("cats") or {}
        want = (args.get("cat") or "").strip()
        out = {"ok": True, "total": r.get("total"), "changed": r.get("changed"),
               "cats": cats}
        if want:
            items = _http("/api/douyin/status").get("items") or []
            out["items"] = [{"id": i["id"], "title": i.get("title", ""),
                             "url": i.get("url", "")}
                            for i in items if (i.get("cat") or "未分类") == want]
        if args.get("queue"):
            if not want:
                raise ValueError("queue=true 时要给 cat（哪一类整类排队）")
            out["queue"] = _http("/api/douyin/queue", {"cat": want})
        return out

    if name == "wb_douyin_favorites":
        ensure_server()
        kick = _http("/api/douyin/sync",
                     {"limit": int(args.get("limit") or 80),
                      "only_new": bool(args.get("only_new", False)),
                      "headful": bool(args.get("headful", False))})
        if not kick.get("ok") and kick.get("error"):
            return kick
        return _wait_sync(int(args.get("timeout") or 420))

    if name == "wb_douyin_sync_and_queue":
        ensure_server()
        kick = _http("/api/douyin/sync",
                     {"limit": int(args.get("limit") or 80),
                      "only_new": bool(args.get("only_new", True)),
                      "headful": bool(args.get("headful", False))})
        if not kick.get("ok") and kick.get("error"):
            return kick
        fav = _wait_sync(int(args.get("timeout") or 420))
        if not fav.get("ok"):
            return fav
        items = fav.get("items", [])
        urls = [it["url"] for it in items]
        ids = [it["id"] for it in items if it.get("id")]
        if not urls:
            return {"ok": True, "queued": 0, "note": "没有新视频", "favorites": fav.get("count")}
        if ids:
            q = _http("/api/douyin/queue", {
                "ids": ids,
                "asr": args.get("asr", "auto"),
                "distill": "on",
                "publish": "on" if args.get("publish", True) else "off",
                "keep_video": "on",
                "force": bool(args.get("force", False)),
            })
            q["favorites"] = fav.get("count")
            q["new_items"] = len(ids)
            return q
        q = _http("/api/run", {
            "urls": urls,
            "asr": args.get("asr", "auto"),
            "distill": "on",
            "publish": "on" if args.get("publish", True) else "off",
            "keep_video": "on",
        })
        return {"ok": True, "queued": len(q.get("jobs", [])),
                "jobs": q.get("jobs", []), "favorites": fav.get("count")}

    if name == "wb_export":
        ensure_server()
        d = _resolve_dir(args.get("dir"))
        q = urllib.parse.urlencode({"dir": d, "fmt": args.get("fmt") or "md"})
        return {"content": _http("/api/export?" + q)}

    raise ValueError("没有这个工具：%s" % name)


# ---------------------------------------------------------------- JSON-RPC
def handle_rpc(msg):
    """处理单条 JSON-RPC（stdio 和 HTTP 共用）。返回响应 dict 或 None（通知）。"""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    mid = msg.get("id")
    method = msg.get("method") or ""
    params = msg.get("params") or {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code, message):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

    if method == "initialize":
        want = (params.get("protocolVersion") or PROTOCOL_FALLBACK)
        return ok({
            "protocolVersion": want,
            "capabilities": {"tools": {"listChanged": False},
                             "resources": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": ("视频转笔记工作台。可用工具：wb_queue_videos 加任务、"
                             "wb_wait_jobs 等结果、wb_read_note 读笔记、"
                             "wb_douyin_sync_and_queue 从抖音收藏夹自动批量处理。"),
        })

    if method in ("notifications/initialized", "initialized", "notifications/cancelled",
                  "notifications/progress", "logging/setLevel"):
        return None

    if method == "ping":
        return ok({})

    if method == "tools/list":
        return ok({"tools": TOOLS})

    if method == "tools/call":
        tool = params.get("name")
        args = params.get("arguments") or {}
        try:
            result = call_tool(tool, args)
            text = json.dumps(result, ensure_ascii=False, indent=2)
            return ok({"content": [{"type": "text", "text": text}],
                       "isError": bool(isinstance(result, dict) and result.get("ok") is False
                                       and result.get("error"))})
        except Exception as exc:
            return ok({"content": [{"type": "text",
                                    "text": "调用失败：%s: %s" % (type(exc).__name__, exc)}],
                       "isError": True})

    if method == "resources/list":
        return ok({"resources": []})

    if method == "prompts/list":
        return ok({"prompts": []})

    return err(-32601, "Method not found: %s" % method)


if __name__ == "__main__":
    # 命令行调试：python3 mcp_tools.py wb_health '{}'
    if len(sys.argv) > 1:
        tool = sys.argv[1]
        a = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
        print(json.dumps(call_tool(tool, a), ensure_ascii=False, indent=2))
    else:
        print(json.dumps([t["name"] for t in TOOLS], ensure_ascii=False))
