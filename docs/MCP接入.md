# MCP 接入说明

工作台本身就是一个 MCP Server，别的 harness（Cursor / Claude Desktop / Zed / 自己写的 agent）可以直接接管它，
**不需要在工作台里再内置一个 AI**。

工具清单 17 个，全部走 HTTP 转发到本地 8765 的服务，所以「agent 侧接 MCP」和「网页界面」看到的是同一份状态、同一个队列。

---

## 一、stdio 方式（给支持 stdio 的 harness，最通用）

```json
{
  "mcpServers": {
    "video-workbench": {
      "command": "/usr/local/bin/python3",
      "args": ["/Users/pengzhi/Desktop/工作台搭建/server/mcp_server.py"],
      "env": { "PYTHONIOENCODING": "utf-8" }
    }
  }
}
```

- **Claude Desktop**：写进 `~/Library/Application Support/Claude/claude_desktop_config.json`，重启 App。
- **Cursor**：`~/.cursor/mcp.json`（或项目里 `.cursor/mcp.json`），Settings → MCP 里能看到 18 个工具。
- **Zed**：`~/.config/zed/settings.json` 的 `context_servers` 段，同样的 command/args。
- 其它 harness 照抄这段 `mcpServers` 结构即可。

`mcp_server.py` 只依赖标准库，**不需要 pip 装任何 MCP SDK**。
它启动时会先探测 `http://127.0.0.1:8765/api/health`，服务没起就自己把 `server/app.py` 拉起来（后台、无窗口），
所以你甚至可以不双击启动脚本，直接在 harness 里调工具。

---

## 二、HTTP 方式（给能发请求的 agent / 脚本 / 远程编排）

服务已经在跑的时候（`python3 server/app.py` 或双击启动脚本），直接：

```
POST http://127.0.0.1:8765/mcp
Content-Type: application/json
```

单条 JSON-RPC：

```bash
curl -s -X POST http://127.0.0.1:8765/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'

curl -s -X POST http://127.0.0.1:8765/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{
        "name":"wb_douyin_sync_and_queue","arguments":{"limit":20,"asr":"auto"}}}'
```

批量也支持：body 传数组 `[{"jsonrpc":...},{...}]`，一次拿回一组结果。

- `GET /mcp` 返回服务器自述（能力、工具名、stdio 路径）。
- 只有 `127.0.0.1` 能访问；不监听外网。

---

## 三、工具清单

| 工具 | 干什么 |
|---|---|
| `wb_health` | 健康检查：端口、任务数、历史数、引擎配置、收藏缓存 |
| `wb_queue_videos` | 一批链接入队（抖音/B站/YouTube/本地路径） |
| `wb_list_jobs` | 任务列表（状态、进度、当前步骤、日志尾） |
| `wb_get_job` | 单任务详情 + 完整日志 |
| `wb_cancel_job` | 取消任务 |
| `wb_wait_jobs` | 阻塞等结果（agent 串行编排用） |
| `wb_history` | 历史产出列表 |
| `wb_read_note` | 读笔记 / 转写稿（可传目录名、关键词或绝对路径） |
| `wb_write_note` | 覆盖写笔记 |
| `wb_config_get` / `wb_config_set` | 读写配置（密钥只回「是否已填」） |
| `wb_douyin_status` | 抖音登录态 + 收藏缓存状态 |
| `wb_douyin_login` | 打开专用 Chrome 登录（`window` 推荐 / `qr` 无头截图），登录成功后自动抓一次收藏 |
| `wb_douyin_import` | 把本机 Chrome 的抖音登录态搬进专用浏览器（能省掉扫码；Chrome 里登录过期会明确告诉你） |
| `wb_douyin_favorites` | 抓收藏夹（自动滚动、去重、缓存） |
| `wb_douyin_sync_and_queue` | 一条龙：抓收藏 → 新的自动排队 |
| `wb_douyin_classify` | 按标题给收藏分类（本地规则，不花 token）；给 `cat` 可只列这一类，`queue=true` 整类排队 |
| `wb_export` | 导出 md / txt / srt 文本 |

几个约定：

- **重复排队会被拦**：`~/.video-workbench/queued_ids.json` 记住跑过的收藏 id，`wb_douyin_sync_and_queue`
  只处理真正的「新收藏」；要重跑传 `force: true`。
- **`wb_read_note` 的 `dir`** 支持三种写法：绝对路径、`output/` 下的目录名、标题关键词模糊匹配。
- **`wb_wait_jobs`** 默认 900 秒超时，超时返回当前状态，不会卡死；队列空则立刻返回，不会空等。
- **收藏是持久化的**：抓到的视频存在 `~/.video-workbench/douyin_favs.json`，
  跑过的 id 存在 `~/.video-workbench/queued_ids.json`，所以反复同步不会重复处理。

---

## 四、典型编排

```
agent 侧（Claude Desktop / Cursor）
 ├─ wb_health                     看看在不在跑
 ├─ wb_douyin_status              登录过没有
 │    └─ 没登录 → wb_douyin_login{window} 让用户扫一次码
 ├─ wb_douyin_sync_and_queue      抓收藏 → 新的自动排队（force 可选）
 ├─ wb_wait_jobs                  等它们跑完
 ├─ wb_history                    列出新产出
 └─ wb_read_note                  把笔记读出来，直接进对话
```

也可以完全手动：`wb_queue_videos{urls:[...]}` → `wb_wait_jobs` → `wb_read_note`。

**完全不用管链接的写法**（推荐给「定时自动跑」的 agent）：

```
wb_douyin_status                 # 没登录 → wb_douyin_import，再不行 wb_douyin_login{window}
wb_douyin_sync_and_queue{limit:30}
wb_wait_jobs{timeout:1800}
```

界面里把「自动同步」打开（写 `DOUYIN_AUTOSYNC=on`）后，工作台自己每隔 N 分钟
抓一次收藏、把新视频排队，agent 只需要定时 `wb_list_jobs` / `wb_read_note` 收结果。

---

## 五、排错

| 现象 | 原因 / 处理 |
|---|---|
| harness 里看不到工具 | `command` 路径不对。`which python3` 确认，一般是 `/usr/local/bin/python3` |
| 工具报 8000/8765 拒绝连接 | 服务没起且自动拉起失败：手动 `python3 server/app.py`，看终端报错 |
| `Address already in use` | 旧进程占着 8765：`lsof -ti :8765 \| xargs kill` 再启动 |
| 抖音工具返回 `need_login` | 先 `wb_douyin_import`（借本机 Chrome 登录态），不行再 `wb_douyin_login{window}` 扫一次码；登录态存在专用 Chrome 配置档里，长期有效 |
| `wb_douyin_import` 说「Chrome 登录已过期」 | 本机 Chrome 里的抖音会话到期了：在 Chrome 里重新登录 douyin.com，或直接用窗口扫码 |
| 抖音返回「验证码中间页」 | 无头被风控，用 `mode=window`（默认推荐），或者界面里 `--headful` 同步 |
| 想换端口 | `WB_PORT=8770 python3 server/app.py`，MCP 侧会自己按 `.runtime/server.json` 找端口 |

---

## 已接入本机 DSH（DeepSeek Harness）桌面版

已经写进桌面版 profile 的补丁层，**live 生效，不用重启 App**：

```
~/Library/Application Support/dsh-desktop/harness/profiles/web/cordis.patch.yml
```

对应的补丁条目（`insert` 列表里，id 是 `mcp-workbench`）：

```yaml
    - id: mcp-workbench
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: workbench
        transport: stdio
        command: /usr/local/bin/python3
        args: ['/Users/pengzhi/Desktop/工作台搭建/server/mcp_server.py']
        cwd: /Users/pengzhi/Desktop/工作台搭建
        env:
          PYTHONIOENCODING: utf-8
          HOME: !!js process.env.HOME ?? ''
          WB_PORT: '8765'
        toolCallTimeoutMs: 600000      # 抓收藏/等任务要几分钟，默认 60s 会掐断
        failOnStartupError: false
```

所以在这个 DSH 会话里，工具已经直接可用，名字是 `mcp__workbench__<tool>`，
例如 `mcp__workbench__wb_sync_and_queue`。

- 改完 `cordis.patch.yml` 后 DSH 会热加载，工作台的 MCP 子进程会被自动拉起（`ps | grep mcp_server.py` 能看到）
- 想关掉：删掉 `mcp-workbench` 这一段
- 改完不生效：退出 DSH Desktop 重开（`patchReload: live` 正常是即时生效的）
