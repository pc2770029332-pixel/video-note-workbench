#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""连接常驻的无界面 Chrome，点开抖音登录框并截图。

前置：先启动 Chrome 并监听 9444
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
      --headless=new --disable-gpu --no-sandbox \
      --remote-debugging-port=9444 \
      --user-data-dir="$HOME/.video-workbench/chrome-profile" \
      --window-size=1280,900 "https://www.douyin.com/"

用法: python3 dy_login.py <输出png>
"""
import asyncio
import base64
import json
import sys
import time

import requests
import websockets

PORT = 9444

# 在页面里找「登录」按钮并点击
CLICK_JS = r"""
(() => {
  const cands = [...document.querySelectorAll('div,button,span,a,p')]
    .filter(e => {
      const t = (e.textContent || '').trim();
      return t === '登录' && e.offsetParent !== null && e.children.length === 0;
    });
  if (cands.length) { cands[0].click(); return 'clicked:' + cands.length; }
  // 退而求其次：找带 login 类名的元素
  const alt = document.querySelector('[class*="login"],[data-e2e*="login"]');
  if (alt) { alt.click(); return 'clicked-alt'; }
  return 'not-found';
})()
"""


async def main(out_png):
    tabs = requests.get(f"http://127.0.0.1:{PORT}/json/list", timeout=3).json()
    pages = [t for t in tabs if t.get("type") == "page"]
    if not pages:
        raise SystemExit("没有可用标签页")
    ws_url = pages[0]["webSocketDebuggerUrl"]

    mid = 0

    async def call(ws, method, params=None, timeout=30):
        nonlocal mid
        mid += 1
        my = mid
        await ws.send(json.dumps({"id": my, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, end - time.time()))
            m = json.loads(raw)
            if m.get("id") == my:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})
        raise TimeoutError(method)

    async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
        await call(ws, "Page.enable")
        await call(ws, "Runtime.enable")

        # 确保在抖音首页
        cur = await call(ws, "Runtime.evaluate", {
            "expression": "location.href", "returnByValue": True})
        href = cur.get("result", {}).get("value", "")
        if "douyin.com" not in href:
            await call(ws, "Page.navigate", {"url": "https://www.douyin.com/"})
            await asyncio.sleep(6)

        r = await call(ws, "Runtime.evaluate", {
            "expression": CLICK_JS, "returnByValue": True})
        print("点击结果:", r.get("result", {}).get("value"))

        await asyncio.sleep(4)

        shot = await call(ws, "Page.captureScreenshot", {"format": "png"})
        with open(out_png, "wb") as f:
            f.write(base64.b64decode(shot["data"]))
        print("截图已保存:", out_png)

        info = await call(ws, "Runtime.evaluate", {
            "expression": "JSON.stringify({u:location.href,t:document.title})",
            "returnByValue": True})
        print("当前页:", info.get("result", {}).get("value"))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/dy_qr.png"))
