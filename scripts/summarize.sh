#!/bin/bash
# 视频内容蒸馏 —— 命令行入口（和网页工作台走的是同一套 pipeline）
#
# 用法:
#   ./summarize.sh <链接或本地文件>        自动判断平台：下载 → 转写 → 蒸馏 → 落进 Obsidian
#   ./summarize.sh --check                 验证云端转写密钥
#   ./summarize.sh --ui                    直接起网页工作台
#
# 引擎: .env 里的 ASR_PROVIDER（local|siliconflow|groq）
# 产出: output/<标题>/视频.mp4 + 转写.txt + 蒸馏笔记.md

set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$SCRIPT_DIR")"
PY=/usr/local/bin/python3
[ -x "$PY" ] || PY="$(command -v python3)"

if [ -f "$ROOT/.env" ]; then
  set -a; . "$ROOT/.env"; set +a
fi

case "$1" in
  --check|--selftest)
    "$PY" "$SCRIPT_DIR/transcribe_cloud.py" --selftest "${2:-${ASR_PROVIDER:-siliconflow}}"
    exit $?
    ;;
  --ui)
    exec "$PY" "$ROOT/server/app.py"
    ;;
  ""|-h|--help)
    sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
    echo
    echo "当前转写引擎: ${ASR_PROVIDER:-local}"
    exit 0
    ;;
esac

exec "$PY" "$SCRIPT_DIR/pipeline.py" "$@"
