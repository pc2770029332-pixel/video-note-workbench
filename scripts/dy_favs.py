#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抖音收藏夹自动化：登录态检查 / 扫码登录 / 收藏列表抓取。

不用装 Selenium、Playwright，也不改你日常用的 Chrome。
只用一个**专用 Chrome 配置档**（~/.video-workbench/chrome-profile），
通过 CDP（Chrome DevTools Protocol）跟它说话。

用法:
    python3 dy_favs.py status            # 检查登录态（读配置档 cookie）
    python3 dy_favs.py login --mode qr   # 无头模式打开抖音，截二维码到 douyin_qr.png，等你扫
    python3 dy_favs.py login --mode window   # 直接弹出可见窗口，你在里面扫码/登录
    python3 dy_favs.py sync --limit 60   # 抓收藏夹，输出 JSON（stdout）

状态文件: ~/.video-workbench/douyin_state.json
收藏缓存: ~/.video-workbench/douyin_favs.json
"""
import argparse
import asyncio
import base64
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import tempfile
import sys
import urllib.parse
import time

import requests
import websockets

HOME = os.path.expanduser("~")
WB_DIR = os.path.join(HOME, ".video-workbench")
PROFILE = os.path.join(WB_DIR, "chrome-profile")
STATE = os.path.join(WB_DIR, "douyin_state.json")
FAVS = os.path.join(WB_DIR, "douyin_favs.json")
QR_PNG = os.path.join(WB_DIR, "douyin_qr.png")
PORT = int(os.environ.get("DY_CDP_PORT", "9444"))

CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
]

FAV_URLS = [
    "https://www.douyin.com/user/self?showTab=collection",
    "https://www.douyin.com/user/self?showTab=favorite_collection",
    "https://www.douyin.com/user/self?showTab=favorite",
]

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36")



# ---------------------------------------------------------------- 继承本机 Chrome 登录态
CHROME_USERS = os.path.expanduser("~/Library/Application Support/Google/Chrome")


def _chrome_profiles():
    out = []
    d = os.path.join(CHROME_USERS, "Default", "Cookies")
    if os.path.exists(d):
        out.append(d)
    for name in sorted(os.listdir(CHROME_USERS)) if os.path.isdir(CHROME_USERS) else []:
        if name.startswith("Profile "):
            p = os.path.join(CHROME_USERS, name, "Cookies")
            if os.path.exists(p):
                out.append(p)
    return out


def _chrome_key():
    """从钥匙串拿 Chrome Safe Storage 密码（第一次会弹系统授权框）。"""
    try:
        pw = subprocess.check_output(
            ["security", "find-generic-password", "-w", "-s", "Chrome Safe Storage",
             "-a", "Chrome"], stderr=subprocess.DEVNULL).strip()
    except Exception:
        return None
    import hashlib
    return hashlib.pbkdf2_hmac("sha1", pw, b"saltysalt", 1003, 16)


def _decrypt_v10(ev, key):
    if not ev:
        return ""
    if ev[:3] not in (b"v10", b"v11"):
        try:
            return ev.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        return ""
    ct = ev[3:]
    dec = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
    pt = dec.update(ct) + dec.finalize()
    if pt:
        pt = pt[:-pt[-1]]
    for cand in (pt[32:], pt):     # Chrome 130+ 会带 32 字节 host hash
        try:
            s = cand.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if s and all(c.isprintable() for c in s):
            return s
    return ""


def _sid_expiry(jar):
    """读 sid_guard 里的过期时间戳（拿不到返回 0）。"""
    sg = (jar.get("sid_guard") or {}).get("value", "")
    try:
        import urllib.parse as _up
        parts = _up.unquote(sg).split("|")
        return int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return 0


def chrome_douyin_cookies():
    """把本机 Chrome 里所有 douyin cookie 解出来。"""
    key = _chrome_key()
    if not key:
        return None, "拿不到 Chrome 钥匙串密码（系统授权框可能被拒了）"
    best, best_n = {}, 0
    for db in _chrome_profiles():
        tmp = os.path.join(tempfile.mkdtemp(), "Cookies")
        try:
            shutil.copy2(db, tmp)
            for ext in ("-journal", "-wal"):
                if os.path.exists(db + ext):
                    shutil.copy2(db + ext, tmp + ext)
        except OSError:
            continue
        try:
            con = sqlite3.connect(tmp)
            rows = con.execute(
                "select host_key,name,encrypted_value,value,path,is_secure,is_httponly"
                " from cookies where host_key like '%douyin%'").fetchall()
            con.close()
        except sqlite3.Error:
            continue
        jar = {}
        for host, name, ev, val, path, secure, http_only in rows:
            v = _decrypt_v10(ev, key) if ev else (val or "")
            if not v:
                continue
            jar[name] = {"name": name, "value": v, "domain": host or ".douyin.com",
                         "path": path or "/", "secure": bool(secure),
                         "httpOnly": bool(http_only)}
        if "sessionid" not in jar and "sid_tt" not in jar:
            continue
        # 有 LOGIN_STATUS 最有说服力，其次 sid_guard 未过期，最后才比数量
        # （同一个人常有好几个 Chrome 配置档，别挑到过期的那份）
        exp = _sid_guard_exp(jar.get("sid_guard", ""))
        score = ((1000 if str(jar.get("LOGIN_STATUS", "")) == "1" else 0)
                 + (500 if exp and exp > time.time() else 0) + len(jar))
        if score > best_n:
            best, best_n = jar, score
    if not best:
        return None, "本机 Chrome 里没有抖音登录 cookie（先在 Chrome 里登录 douyin.com）"
    return best, ""


async def do_import(chrome_path_=None):
    jar, err = chrome_douyin_cookies()
    if not jar:
        print(json.dumps({"ok": False, "error": err}, ensure_ascii=False))
        return 2
    launch(visible=False)
    cdp = await CDP().connect()
    try:
        await cdp.open_tab("https://www.douyin.com/")
        await asyncio.sleep(2)
        ok = 0
        for c in jar.values():
            params = {"name": c["name"], "value": c["value"],
                      "domain": c["domain"], "path": c["path"],
                      "secure": True, "httpOnly": bool(c["httpOnly"]),
                      "url": "https://www.douyin.com/",
                      "expires": time.time() + 60 * 60 * 24 * 180}
            try:
                r = await cdp.call("Network.setCookie", params)
                if r.get("success"):
                    ok += 1
            except Exception:
                pass
        await asyncio.sleep(1)
        await cdp.open_tab("https://www.douyin.com/")
        await asyncio.sleep(4)
        cs = await cdp.cookies()
        flag = str(cs.get("LOGIN_STATUS", {}).get("value", ""))
        logged = flag == "1"
        # 再拿收藏页实测一把，能读到收藏就算登录成功
        items = []
        if logged:
            await cdp.open_tab(FAV_URLS[0])
            await asyncio.sleep(4)
            raw = await cdp.eval(HARVEST_JS) or "{}"
            try:
                items = list((json.loads(raw).get("items") or {}).values())
            except ValueError:
                items = []
        save_state(logged_in=logged,
                   mode="import",
                   note=("已继承本机 Chrome 登录态（写入 %d 个 cookie）" % ok) if logged
                        else "cookie 写进去了但没登录成功（%d 个），可能已过期" % ok)
        note = ""
        if not logged:
            exp = _sid_expiry(jar)
            if exp and exp < time.time():
                note = ("本机 Chrome 的抖音登录已经过期了（%s），去 Chrome 里重新登录一次再点这里"
                        % time.strftime("%m-%d %H:%M", time.localtime(exp)))
            else:
                note = "cookie 写进去了但没登上，可能被风控要求验证，改扫码吧"
        print(json.dumps({"ok": logged, "cookies": ok, "fav_count": len(items),
                          "items": items[:5], "note": note}, ensure_ascii=False))
        return 0 if logged else 3
    finally:
        await cdp.close()


# ---------------------------------------------------------------- 状态文件
def save_state(**kw):
    os.makedirs(WB_DIR, exist_ok=True)
    cur = load_state()
    cur.update(kw)
    cur["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def load_state():
    if os.path.exists(STATE):
        try:
            with open(STATE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


# ---------------------------------------------------------------- Chrome
def chrome_path():
    for p in CHROME_CANDIDATES:
        if os.path.exists(p):
            return p
    raise SystemExit("找不到 Chrome，先装一个")


def alive():
    """CDP 端口是否已经有一个我们的 Chrome 在跑。"""
    try:
        r = requests.get("http://127.0.0.1:%d/json/version" % PORT, timeout=1.5)
        return r.ok
    except Exception:
        return False


def launch(visible=False, start_url="https://www.douyin.com/"):
    """起一个 Chrome。已经有一个就直接复用。

    visible=False 时用的是**离屏可见**窗口（不是 headless）：
    抖音对 headless 会甩"验证码中间页"，而对正常窗口网开一面，
    窗口挪到屏幕外，看起来就跟没开一样。
    """
    if alive():
        return False
    os.makedirs(PROFILE, exist_ok=True)
    cmd = [
        chrome_path(),
        "--remote-debugging-port=%d" % PORT,
        "--user-data-dir=%s" % PROFILE,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate,OptimizationHints",
        "--disable-blink-features=AutomationControlled",
        "--lang=zh-CN",
        "--window-size=1280,900",
    ]
    if not visible:
        cmd += ["--window-position=-2600,-2600", "--mute-audio"]
    cmd.append(start_url)
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    for _ in range(80):
        if alive():
            return True
        time.sleep(0.3)
    raise SystemExit("Chrome 没能启动（调试端口 %d 没起来）" % PORT)


def kill_browser():
    os.system("pkill -f 'user-data-dir=%s'" % PROFILE)
    for _ in range(30):
        if not alive():
            return True
        time.sleep(0.2)
    return False


# ---------------------------------------------------------------- CDP 客户端
class CDP(object):
    def __init__(self):
        self.ws = None
        self.mid = 0
        self.session = None

    async def connect(self):
        info = requests.get("http://127.0.0.1:%d/json/version" % PORT, timeout=3).json()
        self.ws = await websockets.connect(info["webSocketDebuggerUrl"],
                                           max_size=96 * 1024 * 1024)
        return self

    async def close(self):
        if self.ws:
            try:
                await self.ws.close()
            except Exception:
                pass

    async def call(self, method, params=None, session=None, timeout=90):
        self.mid += 1
        mid = self.mid
        msg = {"id": mid, "method": method, "params": params or {}}
        sess = session if session is not None else self.session
        if sess:
            msg["sessionId"] = sess
        await self.ws.send(json.dumps(msg))
        end = time.time() + timeout
        while time.time() < end:
            try:
                raw = await asyncio.wait_for(self.ws.recv(),
                                             timeout=max(0.2, end - time.time()))
            except asyncio.TimeoutError:
                break
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            if m.get("id") != mid:
                continue          # 事件 / 别的响应，丢掉
            if "error" in m:
                raise RuntimeError("%s: %s" % (method, m["error"]))
            return m.get("result", {})
        raise TimeoutError(method)

    async def open_tab(self, url):
        t = await self.call("Target.createTarget", {"url": url})
        att = await self.call("Target.attachToTarget",
                              {"targetId": t["targetId"], "flatten": True})
        self.session = att["sessionId"]
        self.target_id = t["targetId"]
        for m in ("Page.enable", "Runtime.enable", "Network.enable"):
            try:
                await self.call(m)
            except Exception:
                pass
        return t["targetId"]

    async def close_tab(self):
        if getattr(self, "target_id", None):
            try:
                await self.call("Target.closeTarget", {"targetId": self.target_id},
                                session=None)
            except Exception:
                pass
            self.target_id = None

    async def eval(self, expr, await_promise=False):
        r = await self.call("Runtime.evaluate", {
            "expression": expr, "returnByValue": True,
            "awaitPromise": await_promise, "userGesture": True})
        res = r.get("result", {})
        if r.get("exceptionDetails"):
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return res.get("value")

    async def cookies(self, url="https://www.douyin.com"):
        r = await self.call("Network.getCookies", {"urls": [url]})
        return {c["name"]: c for c in r.get("cookies", [])}

    async def shot(self, path):
        r = await self.call("Page.captureScreenshot", {"format": "png",
                                                      "captureBeyondViewport": False})
        with open(path, "wb") as f:
            f.write(base64.b64decode(r["data"]))
        return path


async def logged_in(cdp):
    """抖音匿名访客也会发 sessionid，只有 LOGIN_STATUS=1 才是真登录。"""
    cs = await cdp.cookies()
    flag = cs.get("LOGIN_STATUS", {}).get("value", "")
    if str(flag) == "1":
        return True
    return False


def _sid_guard_exp(val):
    """sid_guard / sid_tt 形如  <hash>|<过期时间戳>|<有效期>|<GMT 日期>（值是 URL 编码的）。

    val 既可能是 cookie 值的字符串，也可能是 chrome_douyin_cookies() 返回的
    {name,value,domain,...} 字典，两种都吃。
    """
    if isinstance(val, dict):
        val = val.get("value", "")
    try:
        s = urllib.parse.unquote(val or "")
    except Exception:
        s = val or ""
    parts = s.split("|")
    if len(parts) >= 2 and parts[1].strip().isdigit():
        return int(parts[1].strip())
    return 0


async def session_info(cdp):
    """体检：登录标记 + 会话到期时间。

    抖音对未登录访客也会伪造一个「我的」页面（随机昵称 + 随机作品），
    看起来像登录了，所以必须同时看 LOGIN_STATUS 和 sid_guard 的过期时间。
    """
    cs = await cdp.cookies()
    flag = str((cs.get("LOGIN_STATUS") or {}).get("value", ""))
    exp = _sid_guard_exp((cs.get("sid_guard") or {}).get("value", ""))
    if not exp:
        exp = _sid_guard_exp((cs.get("sid_tt") or {}).get("value", ""))
    now = int(time.time())
    return {
        "logged_in": flag == "1",
        "has_session": bool((cs.get("sessionid") or {}).get("value")),
        "session_expires_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)) if exp else "",
        "session_expired": bool(exp and exp < now),
        "expired_ago_sec": (now - exp) if (exp and exp < now) else 0,
        "expires_in_sec": (exp - now) if (exp and exp > now) else 0,
    }


# ---------------------------------------------------------------- 登录
CLICK_LOGIN_JS = r"""
(() => {
  const pick = [...document.querySelectorAll('button,div,span,a,p')].filter(e => {
    const t = (e.textContent || '').trim();
    return (t === '登录' || t === '登录/注册') && e.offsetParent !== null
           && e.children.length === 0;
  });
  if (pick.length) { pick[0].click(); return 'clicked'; }
  const alt = document.querySelector('[data-e2e="login-button"],div[class*="login-btn"],[class*="login"]');
  if (alt) { alt.click(); return 'clicked-alt'; }
  return 'not-found';
})()
"""

SWITCH_QR_JS = r"""
(() => {
  const tabs = [...document.querySelectorAll('div,span,li,a,p')].filter(e => {
    const t = (e.textContent || '').trim();
    return /二维码|扫码/.test(t) && t.length <= 8 && e.offsetParent !== null;
  });
  if (tabs.length) { tabs[0].click(); return 'switched'; }
  return 'no-tab';
})()
"""


CLICK_LOGIN_MULTI = r"""
(() => {
  const tries = [];
  const q = (sel) => { const e = document.querySelector(sel); if (e) { e.click(); tries.push(sel); return true; } return false; };
  if (q('[data-e2e="login-button"]')) return tries.join(',');
  // 文本完全等于 登录 的元素
  const exact = [...document.querySelectorAll('button,div,span,a,p')].filter(e => {
    const t = (e.textContent || '').trim();
    return (t === '登录' || t === '登录/注册') && e.offsetParent !== null;
  });
  if (exact.length) { exact[exact.length - 1].click(); return 'text-login'; }
  // 从"保存登录信息"这句反推登录框父节点里的按钮
  const hint = [...document.querySelectorAll('*')].find(e => e.children.length === 0
       && (e.textContent || '').trim() === '保存登录信息');
  if (hint) {
    let p = hint;
    for (let i = 0; i < 6 && p.parentElement; i++) p = p.parentElement;
    const btn = p.querySelector('button');
    if (btn) { btn.click(); return 'modal-button'; }
  }
  return 'not-found';
})()
"""


async def open_login_modal(cdp):
    """把抖音的登录框弄出来（可能已经在了）。"""
    st = await cdp.eval(CLICK_LOGIN_MULTI)
    if st and st != 'not-found':
        return st
    # 有些版本要滚到页面才渲染出登录入口，再从 /user/self 试一次
    try:
        await cdp.call("Page.navigate", {"url": "https://www.douyin.com/user/self"})
        await asyncio.sleep(5)
    except Exception:
        pass
    st = await cdp.eval(CLICK_LOGIN_MULTI)
    return st or 'not-found'


async def page_title(cdp):
    try:
        return await cdp.eval("document.title") or ""
    except Exception:
        return ""


async def do_login(mode, wait_sec):
    visible = (mode == "window")
    launch(visible=visible)
    cdp = await CDP().connect()
    try:
        await cdp.open_tab("https://www.douyin.com/")
        await asyncio.sleep(4)
        if await logged_in(cdp):
            save_state(logged_in=True, mode=mode, note="已经登录过了")
            print(json.dumps({"ok": True, "logged_in": True, "mode": mode,
                              "note": "已登录"}, ensure_ascii=False))
            return
        if not visible:
            clicked = await open_login_modal(cdp)
            await asyncio.sleep(2.0)
            await cdp.shot(QR_PNG)
            save_state(logged_in=False, mode=mode, qr=QR_PNG,
                       qr_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                       note="二维码已截图（%s），等你用抖音 App 扫" % clicked)
        else:
            save_state(logged_in=False, mode=mode,
                       note="已弹出 Chrome 窗口，在里面扫码登录")
        # 轮询等登录完成
        end = time.time() + wait_sec
        while time.time() < end:
            if await logged_in(cdp):
                save_state(logged_in=True, mode=mode, note="扫码成功")
                print(json.dumps({"ok": True, "logged_in": True, "mode": mode,
                                  "note": "扫码成功"}, ensure_ascii=False))
                return
            await asyncio.sleep(2)
        save_state(logged_in=False, mode=mode, note="等待超时，二维码可能过期")
        print(json.dumps({"ok": False, "logged_in": False, "mode": mode,
                          "note": "等待超时"}, ensure_ascii=False))
    finally:
        await cdp.close()


# ---------------------------------------------------------------- 抓收藏
CLICK_FAV_TAB_JS = r"""
(() => {
  const want = ['收藏', '我的收藏'];
  const nodes = [...document.querySelectorAll('div,span,a,li,p')];
  for (const el of nodes) {
    const t = (el.innerText || '').trim();
    if (!want.includes(t)) continue;
    const r = el.getBoundingClientRect();
    if (!el.offsetParent || r.width < 8 || r.width > 220 || r.height > 60) continue;
    try { el.click(); } catch (e) {}
    return 'clicked:' + t;
  }
  return 'not-found';
})()
"""

HARVEST_JS = r"""
(() => {
  const out = {};
  // 现在的抖音卡片是 div[href] 不是 a[href]，所以按属性全量扫
  const nodes = document.querySelectorAll('[href*="/video/"], [href*="/note/"]');
  nodes.forEach(el => {
    const href = el.getAttribute('href') || '';
    const m = href.match(/\/(video|note)\/(\d{10,})/);
    if (!m) return;
    const kind = m[1], id = m[2];
    let card = el;
    for (let i = 0; i < 5 && card.parentElement; i++) {
      card = card.parentElement;
      if (card.querySelector('img')) break;
    }
    const img = card.querySelector('img');
    const cover = img ? (img.currentSrc || img.src || '') : '';
    if (/emblem-new|logo\.png|avatar|\.svg/i.test(cover)) return;
    const alt = img && img.alt ? img.alt.trim() : '';
    const txt = (card.innerText || '').replace(/\s+/g, ' ').trim();
    const stash = out[id] || {};
    out[id] = {
      id: id,
      type: kind,
      url: 'https://www.douyin.com/' + kind + '/' + id,
      title: stash.title || alt || txt.slice(0, 80) || '',
      cover: stash.cover || cover,
    };
  });
  // 往下推：window + 可能的内部滚动容器
  try { window.scrollBy(0, Math.round(window.innerHeight * 0.85)); } catch (e) {}
  const se = document.scrollingElement || document.documentElement;
  if (se) { window.scrollTo(0, se.scrollHeight); }
  let scrolled = 0;
  document.querySelectorAll('div,ul,section').forEach(el => {
    if (scrolled > 3) return;
    if (el.scrollHeight > el.clientHeight + 400 && el.clientHeight > 300) {
      el.scrollTop = el.scrollHeight; scrolled++;
    }
  });
  return JSON.stringify({
    items: out,
    count: Object.keys(out).length,
    height: se ? se.scrollHeight : 0,
    body: (document.body ? (document.body.innerText || '').slice(0, 200) : ''),
  });
})()
"""


def load_favs():
    if os.path.exists(FAVS):
        try:
            with open(FAVS, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"items": {}, "updated": ""}


def save_favs(data):
    os.makedirs(WB_DIR, exist_ok=True)
    with open(FAVS, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ------------------------------------------------------- 官方 CLI 通道（首选）
# 抖音开放平台 2026-12 上线的 douyin-open-cli，一条命令就能拿到收藏全量：
# 标题、封面直链、分享链接、点赞/评论/收藏/分享四个数、作者昵称。
# 比 headless Chrome 滚页面抓 DOM 稳得多（抖音改版不影响），但登录态只有 6 小时，
# 过期就自动退回 Chrome 方案。可用 DOUYIN_SOURCE=official|chrome|auto 强制切换。
CLI_BIN = (os.environ.get("DOUYIN_CLI_BIN")
           or shutil.which("douyin-open-cli")
           or os.path.join(HOME, ".local", "bin", "douyin-open-cli"))
CLI_TIMEOUT = int(os.environ.get("DOUYIN_CLI_TIMEOUT", "40"))
EXTRA_KEYS = ("likes", "comments", "collects", "shares", "author", "share_url",
              "desc", "cat")


def cli_available():
    return bool(CLI_BIN) and os.path.isfile(CLI_BIN) and os.access(CLI_BIN, os.X_OK)


def _cli(*args, **kw):
    """跑一次 douyin-open-cli。所有命令都吐 JSON，返回 (ok, 解析后的 dict)。"""
    try:
        p = subprocess.run([CLI_BIN] + list(args), capture_output=True, text=True,
                           timeout=kw.get("timeout") or CLI_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, {"error": "调用超时"}
    except Exception as exc:
        return False, {"error": str(exc)[:200]}
    raw = (p.stdout or "").strip()
    try:
        return True, json.loads(raw)
    except ValueError:
        return False, {"error": "返回的不是 JSON",
                       "raw": raw[:300], "stderr": (p.stderr or "")[:300]}


def cli_login_state(timeout=None):
    """官方通道登录态。返回 (状态, 说明)，状态为 True/False/None。

    None 表示「没查出来」（典型是 CLI 启动太慢超时了），不等于不能用，
    别把它当成「不可用」去误导用户。
    """
    if not cli_available():
        return False, "没找到 douyin-open-cli（默认在 ~/.local/bin/）"
    ok, d = _cli("auth", "status", timeout=timeout or CLI_TIMEOUT)
    if not ok:
        if "超时" in str(d.get("error", "")):
            return None, "检测超时（CLI 启动较慢），未确认状态；同步时会直接试"
        return None, "官方 CLI 没响应：%s" % d.get("error", "未知")
    sd = d.get("data") or {}
    if not sd.get("logged_in"):
        return False, "官方 CLI 未登录或登录态已过期"
    return True, "已登录，有效期至 %s" % (sd.get("expires_at", "")[:19].replace("T", " "))


def _official_item(it):
    """把官方返回的一条收藏，转成缓存里的条目格式（字段只增不改）。"""
    info = it.get("ItemInfo") or {}
    base = info.get("BaseInfo") or {}
    vid = base.get("Id") or it.get("Id")
    if not vid:
        return None
    vid = str(vid)
    stats = info.get("StatisticsInfo") or {}
    covers = ((info.get("VideoInfo") or {}).get("Cover") or {}).get("UrlList") or []
    share = (info.get("ShareInfo") or {}).get("Url") or ""
    desc = (base.get("Desc") or "").strip()
    title = (base.get("ItemTitle") or "").strip()
    if title:
        # 官方 ItemTitle 会把 hashtag 砍掉，而 classify.py 的分类规则恰恰靠
        # #ai / #gemini / #英语 这类词命中。Chrome 通道抓的是完整卡片文案，
        # 所以这里必须把 Desc 里的 hashtag 补回标题，否则分类会大面积退化成「其他」。
        tags = [t for t in re.findall(r"#[^\s#]+", desc) if t.lower() not in title.lower()]
        if tags:
            title = (title + " " + " ".join(tags)).strip()
    else:
        # 没有 ItemTitle 时用 Desc 首行（本身就带 hashtag），别只留一堆标签
        title = desc.split("\n")[0][:80].strip()
    author = ""
    for v in (it.get("RelatedUserInfo") or {}).values():
        nick = ((v or {}).get("BaseInfo") or {}).get("Nickname")
        if nick:
            author = nick
            break
    rec = {
        # url 保持和 Chrome 通道完全一致，别把 iesdouyin 分享链塞进来，
        # 否则 pipeline 里的下载解析会拿到另一种形态的链接
        "id": vid,
        "url": "https://www.douyin.com/video/" + vid,
        "title": title,
        "cover": covers[0] if covers else "",
        "likes": stats.get("DiggCountI64"),
        "comments": stats.get("CommentCountI64"),
        "collects": stats.get("CollectCount"),
        "shares": stats.get("ShareCountI64"),
        "author": author,
        "share_url": share,
        "desc": desc,
    }
    return rec


def official_favs(limit):
    """用官方 CLI 抓收藏。成功返回 (按 id 索引的条目, 说明)；不可用返回 (None, 原因)。

    这里不先跑 auth status 探登录态——CLI 每次启动的开销不小，
    直接打 favorites，没登录它自己会报错，省一次进程启动。
    """
    if not cli_available():
        return None, "没找到 douyin-open-cli（默认在 ~/.local/bin/）"
    found = {}
    cursor = None
    pages = int(os.environ.get("DOUYIN_CLI_PAGES", "20"))
    for _ in range(pages):
        if len(found) >= limit:
            break
        args = ["user", "favorites", "--count", "30"]
        if cursor:
            args += ["--max-time", str(cursor)]  # 游标是微秒
        ok, resp = _cli(*args)
        if not ok:
            return (found, "官方通道中断，已拿 %d 条：%s" % (len(found), resp.get("error"))) \
                if found else (None, "官方通道失败：%s" % resp.get("error"))
        if not resp.get("ok"):
            err = ((resp.get("data") or {}).get("err_msg")
                   or (resp.get("error") or {}).get("message") or "未知错误")
            return (found, "官方接口报错，已拿 %d 条：%s" % (len(found), err)) \
                if found else (None, "官方接口报错：%s" % err)
        page = ((resp.get("data") or {}).get("data") or {})
        items = page.get("Items") or []
        if not items:
            break
        fresh = 0
        for it in items:
            rec = _official_item(it)
            if rec and rec["id"] not in found:
                found[rec["id"]] = rec
                fresh += 1
        if not fresh or not page.get("HasMore"):
            break
        nxt = page.get("Cursor")
        if not nxt or nxt == cursor:
            break
        cursor = nxt
        time.sleep(0.25)
    if not found:
        return None, "官方通道返回空列表（收藏夹是空的，或者权限不够）"
    return found, "官方 CLI（%d 条）" % len(found)


def store_favs(found, source):
    """把抓到的条目合并进缓存并落盘。两条通道共用，保证产出格式一致。"""
    prev = load_favs()
    prev_items = prev.get("items", {}) or {}
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    items = []
    seen = set()
    for k, v in found.items():
        old = prev_items.get(k, {})
        seen.add(k)
        rec = {
            "id": k, "url": v.get("url") or ("https://www.douyin.com/video/" + k),
            "title": v.get("title") or old.get("title") or "",
            "cover": v.get("cover") or old.get("cover") or "",
            "first_seen": old.get("first_seen") or now,
            "last_seen": now,
        }
        for ek in EXTRA_KEYS:
            val = v.get(ek)
            if val not in (None, "", 0):
                rec[ek] = val
            elif ek in old:
                rec[ek] = old[ek]
        items.append(rec)
    # 这一轮没刷到的旧条目继续留着（限制条数时不会把历史缓存冲掉）
    for k, old in prev_items.items():
        if k in seen or not isinstance(old, dict):
            continue
        items.append(dict(old, last_seen=old.get("last_seen") or now))
    items.sort(key=lambda x: x.get("first_seen", ""), reverse=True)
    data = {"items": {it["id"]: it for it in items}, "updated": now,
            "count": len(items)}
    save_favs(data)
    save_state(logged_in=True, note="收藏夹已同步",
               fav_count=len(items), fav_updated=now)
    return {"ok": True, "count": len(items), "items": items,
            "updated": now, "source": source}


async def do_sync(limit, rounds, visible=False, source="auto"):
    source = (source or "auto").strip().lower()
    if source in ("auto", "official"):
        got, note = official_favs(limit)
        if got:
            payload = store_favs(got, note)
            payload["official"] = True
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        if source == "official":
            save_state(logged_in=False, note=note)
            print(json.dumps({"ok": False, "need_login": True, "note": note},
                             ensure_ascii=False))
            return 2
        # auto 模式：官方通道不通就安静退回 Chrome，只把原因记在输出里
        official_note = note
    else:
        official_note = ""
    payload = await _chrome_sync(limit, rounds, visible)
    if official_note and isinstance(payload, dict):
        payload["official_skipped"] = official_note
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("ok") else (2 if payload.get("need_login") else 3)


async def _chrome_sync(limit, rounds, visible=False):
    launch(visible=visible)
    cdp = await CDP().connect()
    found = {}
    note = ""
    try:
        await cdp.open_tab(FAV_URLS[0])
        await asyncio.sleep(5)
        title = await page_title(cdp)
        if "验证码" in title or "中间页" in title:
            # 被风控拦了：换成可见窗口再来一次
            await cdp.close()
            kill_browser()
            return await _chrome_sync(limit, rounds, visible=True)
        # 注意：抖音对未登录访客也会伪造 /user/self 页面（随机昵称 + 空收藏），
        # 所以不能靠 URL 或页面长相判断登录，只能靠「真的抓到视频」。
        info = await session_info(cdp)
        if info["logged_in"]:
            save_state(logged_in=True, note="登录态有效")

        # 收藏页经常要等一会儿才把列表挂上来（有时先给一个空壳），
        # 所以「抓不到」不等于「没登录」——多重试几轮、必要时整页重载再来。
        async def harvest(n, into):
            for _ in range(n):
                raw = await cdp.eval(HARVEST_JS) or "{}"
                try:
                    d = json.loads(raw)
                except ValueError:
                    d = {}
                got = d.get("items") or {}
                fresh = 0
                for k, v in got.items():
                    if k not in into:
                        into[k] = v
                        fresh += 1
                if len(into) >= limit:
                    break
                if not fresh and got:
                    pass
                await asyncio.sleep(1.1 + random.random() * 0.5)
            return into

        async def open_favs(url):
            if url != FAV_URLS[0]:
                await cdp.call("Page.navigate", {"url": url})
                await asyncio.sleep(4)
            try:
                await cdp.eval(CLICK_FAV_TAB_JS)
            except Exception:
                pass
            await asyncio.sleep(1.5)

        attempts = [(u, rounds) for u in FAV_URLS]
        for url, n in attempts:
            await open_favs(url)
            await harvest(n, found)
            if len(found) >= min(3, limit):
                note = url
                break

        # 还是空，而且浏览器里确实有会话 → 整页强制重载再抓一次
        if not found and (info["logged_in"] or info["has_session"]):
            try:
                await cdp.call("Page.reload", {"ignoreCache": True})
                await asyncio.sleep(6)
                await harvest(max(6, rounds * 2), found)
            except Exception:
                pass
            if len(found) >= min(3, limit):
                note = "reload"

        if not found:
            body = ""
            try:
                body = (await cdp.eval("document.body.innerText.slice(0,300)")) or ""
            except Exception:
                pass
            if info["logged_in"]:
                note = "收藏页里没找到视频（可能页面结构变了，或者收藏夹是空的）"
                need = False
            elif info["session_expired"]:
                note = ("浏览器里的抖音登录态已于 %s 过期（约 %.1f 小时前），"
                        "点「窗口登录」重新扫一次码" % (info["session_expires_at"],
                                                info["expired_ago_sec"] / 3600.0))
                need = True
            elif info["has_session"]:
                note = "还没抓到收藏（会话在但页面没出列表），点「同步收藏」再试一次；连续失败就重新扫码"
                need = True
            else:
                note = "还没登录抖音，点「窗口登录」扫一次码"
                need = True
            save_state(logged_in=False if need else True, note=note)
            return {"ok": False, "need_login": need, "note": note,
                    "session": info, "snippet": body[:160]}

        return store_favs(found, note or "Chrome")
    finally:
        await cdp.close()


# ---------------------------------------------------------------- status
def do_status():
    st = load_state()
    running = alive()
    favs = load_favs()
    result = {
        "browser_running": running,
        "logged_in": bool(st.get("logged_in")),
        "note": st.get("note", ""),
        "checked_at": st.get("updated", ""),
        "qr": QR_PNG if os.path.exists(QR_PNG) else "",
        "fav_count": len(favs.get("items") or {}),
        "fav_updated": favs.get("updated", ""),
        "profile": PROFILE,
    }
    # 官方通道状态：装了没、登录了没、还能用多久。
    # 这个 CLI 是 19MB 的 Go 二进制，冷启动 + 联网查登录态实测要 11~15 秒，
    # 以前给 8 秒必然超时，状态页永远显示「未确认」。
    ok, why = cli_login_state(timeout=25)
    result["official"] = {"available": cli_available(), "usable": ok, "note": why,
                          "bin": CLI_BIN if cli_available() else ""}
    if running:
        async def probe():
            cdp = await CDP().connect()
            try:
                await cdp.open_tab("https://www.douyin.com/")
                await asyncio.sleep(2.5)
                ok = await logged_in(cdp)
                await cdp.close_tab()
                return ok
            finally:
                await cdp.close()
        try:
            ok = asyncio.run(probe())
            # cookie 判定只能当参考（PC 网页版不再写 LOGIN_STATUS，会误判成未登录）
            result["cookie_says_logged_in"] = ok
            if ok and not st.get("logged_in"):
                result["logged_in"] = True
                save_state(logged_in=True, note="登录态已刷新")
            elif not ok and st.get("logged_in"):
                result["note"] = "已登录（cookie 判定不可靠，以能否抓到收藏为准）"
        except Exception as exc:
            result["probe_error"] = str(exc)[:200]
    print(json.dumps(result, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["status", "login", "sync", "stop", "reset", "import"])
    ap.add_argument("--mode", default="qr", choices=["qr", "window"])
    ap.add_argument("--limit", type=int, default=80)
    ap.add_argument("--rounds", type=int, default=40)
    ap.add_argument("--wait", type=int, default=180)
    ap.add_argument("--headful", action="store_true",
                    help="sync 时把 Chrome 窗口摆到屏幕内（默认离屏）")
    ap.add_argument("--source", default=os.environ.get("DOUYIN_SOURCE", "auto"),
                    choices=["auto", "official", "chrome"],
                    help="收藏抓取通道：auto=官方优先失败退回 Chrome（默认）")
    args = ap.parse_args()

    if args.cmd == "status":
        do_status()
    elif args.cmd == "login":
        asyncio.run(do_login(args.mode, args.wait))
    elif args.cmd == "sync":
        code = asyncio.run(do_sync(args.limit, args.rounds,
                                   visible=args.headful, source=args.source))
        sys.exit(code)
    elif args.cmd == "import":
        sys.exit(asyncio.run(do_import()))
    elif args.cmd == "stop":
        os.system("pkill -f 'user-data-dir=%s'" % PROFILE)
        print(json.dumps({"ok": True, "note": "已关闭专用 Chrome"}, ensure_ascii=False))
    elif args.cmd == "reset":
        shutil.rmtree(PROFILE, ignore_errors=True)
        for p in (STATE, FAVS, QR_PNG):
            if os.path.exists(p):
                os.remove(p)
        print(json.dumps({"ok": True, "note": "已清空登录态与收藏缓存"},
                         ensure_ascii=False))


if __name__ == "__main__":
    main()
