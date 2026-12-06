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
  # 不能直接 source：.env 里有带空格的值（SHERPA_TERMS=Codex RPA SKU ...），
  # 被 shell 当成命令执行，会报 "RPA: command not found" 并让 --check 整个跑不起来。
  # 交给 python 解析后逐条 export，带空格/引号的值也能安全传下去。
  eval "$("$PY" - "$ROOT/.env" <<'PYEOF'
import shlex, sys
for line in open(sys.argv[1], encoding="utf-8"):
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    k, v = k.strip(), v.strip().strip('"').strip("'")
    if k:
        print("export %s=%s" % (k, shlex.quote(v)))
PYEOF
)"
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
    sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
    echo
    echo "当前转写引擎: ${ASR_PROVIDER:-local}"
    exit 0
    ;;
esac

exec "$PY" "$SCRIPT_DIR/pipeline.py" "$@"
