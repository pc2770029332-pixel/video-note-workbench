#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作台 MCP 服务（stdio 传输，纯标准库，零依赖）。

给 Claude Desktop / Cursor / Codex / 其他 harness 直接用：

    {
      "mcpServers": {
        "video-workbench": {
          "command": "/usr/local/bin/python3",
          "args": ["/Users/pengzhi/Desktop/工作台搭建/server/mcp_server.py"],
          "env": {"PYTHONIOENCODING": "utf-8"}
        }
      }
    }

协议：MCP over stdio，一行一条 JSON-RPC（换行分隔，不是 LSP 的 Content-Length）。
工作台没启动时会自动帮你拉起来。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcp_tools  # noqa: E402


def write(obj):
    if obj is None:
        return
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    # 兜底：任何工具里的 print 都不许污染 stdout
    real_stdout = sys.stdout
    sys.stdout = sys.stderr

    def emit(obj):
        if obj is None:
            return
        real_stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        real_stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            emit({"jsonrpc": "2.0", "id": None,
                  "error": {"code": -32700, "message": "Parse error"}})
            continue
        batch = msg if isinstance(msg, list) else [msg]
        for one in batch:
            try:
                emit(mcp_tools.handle_rpc(one))
            except Exception as exc:  # 任何异常都不许把进程带走
                emit({"jsonrpc": "2.0", "id": one.get("id") if isinstance(one, dict) else None,
                      "error": {"code": -32603,
                                "message": "%s: %s" % (type(exc).__name__, exc)}})
    sys.stdout = real_stdout


if __name__ == "__main__":
    main()
