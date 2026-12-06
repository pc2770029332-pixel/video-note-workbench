#!/bin/bash
# 双击这个文件就能启动工作台。
# 关掉弹出的终端窗口 = 停止工作台。
# 已经在跑的时候再双击 = 只把浏览器叫到前面，不会重复起实例。

cd "$(dirname "$0")" || exit 1

PY=/usr/local/bin/python3
if [ ! -x "$PY" ]; then
  PY="$(command -v python3)"
fi
if [ -z "$PY" ]; then
  echo "没找到 python3，装一个再来（brew install python）"
  read -r -p "按回车关闭..." _
  exit 1
fi

BASE_PORT=8765
SCAN_TO=$((BASE_PORT + 9))

# 健康检查：真接口，不是只看端口有没有人听
is_up() {
  curl -s -m 1 "http://127.0.0.1:$1/api/health" 2>/dev/null | grep -q '"ok"'
}

# 已经在跑？直接开浏览器，窗口留 3 秒给用户看清
for p in $(seq "$BASE_PORT" "$SCAN_TO"); do
  if is_up "$p"; then
    clear
    echo "================================================"
    echo "   视频转笔记 · 工作台   （已经在运行）"
    echo "================================================"
    echo
    echo "   地址 : http://127.0.0.1:$p"
    echo
    echo "   正在打开浏览器…"
    echo "   这个窗口 3 秒后自动关闭，工作台继续在后台跑，"
    echo "   不影响正在转的任务。"
    echo
    echo "================================================"
    open "http://127.0.0.1:$p" 2>/dev/null || echo "   （自动打开失败，请手动复制上面的地址）"
    sleep 3
    exit 0
  fi
done

# 端口被别的程序占了就往后顺延
PORT=$BASE_PORT
while lsof -i :"$PORT" >/dev/null 2>&1; do
  PORT=$((PORT + 1))
  if [ "$PORT" -gt "$SCAN_TO" ]; then
    echo "端口 $BASE_PORT-$SCAN_TO 全被占用，先关掉占用的程序再试。"
    read -r -p "按回车关闭..." _
    exit 1
  fi
done

clear
echo "================================================"
echo "   视频转笔记 · 工作台   启动中…"
echo "================================================"
echo
echo "   地址      : http://127.0.0.1:$PORT"
echo "   MCP(HTTP) : http://127.0.0.1:$PORT/mcp"
echo "   MCP(stdio): $(pwd)/server/mcp_server.py"
echo "   关掉这个窗口就停"
echo
echo "================================================"
echo
echo "   等服务起来会自动打开浏览器，别急。"
echo

# 起一个后台小工：一旦健康检查通过就打开浏览器
(
  for _ in $(seq 1 240); do
    if is_up "$PORT"; then
      open "http://127.0.0.1:$PORT" 2>/dev/null
      exit 0
    fi
    sleep 0.25
  done
  echo
  echo "!! 等了 60 秒服务还没起来，把上面报的错贴出来。"
) &

# 前台跑，关窗口＝发 SIGHUP＝停服务
"$PY" server/app.py --port="$PORT"
RC=$?

echo
if [ "$RC" -ne 0 ]; then
  echo "!! 工作台异常退出，返回码 $RC。上面几行就是原因。"
fi
read -r -p "工作台已停止，按回车关闭这个窗口..." _
