#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无界面 Chrome + CDP：打开页面、执行 JS、截图、抓 XHR。

用途：
    shot   —— 打开页面并截图（用于扫码登录）
    grab   —— 打开页面，滚动加载，抓取指定关键词的 JSON 响应

用法:
    python3 cdp_tool.py shot <url> <输出png> [等待秒数]
    python3 cdp_tool.py grab <url> <关键词> <输出json> [滚动次数]
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import time

import requests
import websockets

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PROFILE = os.path.expanduser("~/.video-workbench/chrome-profile")
PORT = 9444
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class CDP:
    def __init__(self):
        self.proc = None
        self.ws = None
        self.mid = 0
        self.responses = {}

    def launch(self):
        subprocess.run(["pkill", "-f", "video-workbench/chrome-profile"],
                       capture_output=True)
        time.sleep(1)
        self.proc = subprocess.Popen([
            CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
            "--no-first-run", "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            f"--remote-debugging-port={PORT}",
            f"--user-data-dir={PROFILE}",
            "--window-size=1280,900",
            f"--user-agent={UA}",
            "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        for _ in range(60):
            try:
                tabs = requests.get(f"http://127.0.0.1:{PORT}/json/list", timeout=1).json()
                pages = [t for t in tabs if t.get("type") == "page"]
                if pages:
                    return pages[0]["webSocketDebuggerUrl"]
            except Exception:
                pass
            time.sleep(0.3)
        raise SystemExit("Chrome 调试端口没起来")

    async def connect(self):
        url = self.launch()
        self.ws = await websockets.connect(url, max_size=128 * 1024 * 1024)
        await self.call("Network.enable", {"maxTotalBufferSize": 128 * 1024 * 1024})
        await self.call("Page.enable")
        return self

    async def call(self, method, params=None, timeout=30):
        self.mid += 1
        mid = self.mid
        await self.ws.send(json.dumps({"id": mid, "method": method,
                                       "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = await asyncio.wait_for(self.ws.recv(), timeout=max(0.1, deadline - time.time()))
            msg = json.loads(raw)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            # 顺手缓存其它响应体
            if "result" in msg and "body" in msg.get("result", {}):
                self.responses.setdefault("_bodies", []).append(msg["result"]["body"])
        raise TimeoutError(method)

    async def close(self):
        try:
            if self.ws:
                await self.ws.close()
        finally:
            if self.proc:
                self.proc.kill()


async def do_shot(url, out_png, wait):
    c = CDP()
    try:
        await c.connect()
        await c.call("Page.navigate", {"url": url})
        await asyncio.sleep(wait)
        res = await c.call("Page.captureScreenshot", {"format": "png"})
        with open(out_png, "wb") as f:
            f.write(base64.b64decode(res["data"]))
        # 顺便报告当前页面地址与标题
        info = await c.call("Runtime.evaluate", {
            "expression": "JSON.stringify({u:location.href,t:document.title})",
            "returnByValue": True})
        print("页面:", info.get("result", {}).get("value"))
        print("截图:", out_png, os.path.getsize(out_png), "bytes")
    finally:
        await c.close()


async def do_grab(url, keyword, out_json, scrolls):
    c = CDP()
    bodies = []
    try:
        await c.connect()
        await c.call("Page.navigate", {"url": url})
        await asyncio.sleep(6)

        # 监听：边滚动边收包
        async def pump(seconds):
            end = time.time() + seconds
            while time.time() < end:
                try:
                    raw = await asyncio.wait_for(c.ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                msg = json.loads(raw)
                if msg.get("method") == "Network.responseReceived":
                    p = msg["params"]
                    u = p["response"]["url"]
                    if keyword and keyword not in u:
                        continue
                    c.mid += 1
                    await c.ws.send(json.dumps({
                        "id": c.mid, "method": "Network.getResponseBody",
                        "params": {"requestId": p["requestId"]}}))
                if "result" in msg and "body" in msg.get("result", {}):
                    bodies.append(msg["result"]["body"])

        for i in range(scrolls):
            await c.call("Runtime.evaluate", {
                "expression": "window.scrollTo(0, document.body.scrollHeight)"})
            await pump(3)
            print(f"  滚动 {i+1}/{scrolls}，已收 {len(bodies)} 个响应", flush=True)

        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(bodies, f, ensure_ascii=False, indent=1)
        print(f"保存 {len(bodies)} 个响应 -> {out_json}")
    finally:
        await c.close()


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "shot":
        asyncio.run(do_shot(sys.argv[2], sys.argv[3],
                            float(sys.argv[4]) if len(sys.argv) > 4 else 8))
    elif mode == "grab":
        asyncio.run(do_grab(sys.argv[2], sys.argv[3], sys.argv[4],
                            int(sys.argv[5]) if len(sys.argv) > 5 else 3))
    else:
        print(__doc__)
