# 视频转笔记 · 工作台

把抖音 / B站 / YouTube 的视频，变成放进 Obsidian 的蒸馏笔记。
双击 `启动工作台.command` 就能用，在浏览器里操作。

---

## 一、怎么用

1. 双击 **`启动工作台.command`** —— 弹出终端窗口，自动打开 `http://127.0.0.1:8765`
2. 把视频链接粘进中间的大框，**一行一个**（可以一次粘一堆，排队跑）
3. 点「开始」
4. 跑完右栏出笔记，左边「历史产出」里随时能翻回来看

> 关掉终端窗口 = 停掉工作台。数据都在本地，不会丢。

**懒得粘链接？** 切到左边的「抖音收藏」页，登录一次（或勾上自动同步），
之后它会自己把收藏夹里的视频拉下来跑 —— 见 [第八节](#八抖音收藏夹自动取链接不用粘)。

---

## 二、它到底做了什么

```
链接
 └→ 解析真实地址（抖音要过 a_bogus 签名 + headless Chrome 抠无水印直链）
 └→ 下载视频到 output/<标题>/视频.mp4
 └→ 转写（本地 faster-whisper 或云端，带时间戳）
 └→ 蒸馏成笔记（LLM；没有模型时降级成骨架）
 └→ 落进 Obsidian：笔记 + 原文 + 索引 + 地图清单
```

界面上那五根进度条就是这五步：**解析 → 下载 → 转写 → 蒸馏 → 落盘**。

---

## 三、产出长什么样

`output/<标题>/` 里：

| 文件 | 说明 |
|---|---|
| `视频.mp4` | 原片（设置里可改成用完就删） |
| `转写.txt` | `[mm:ss -> mm:ss] 正文`，带时间戳 |
| `蒸馏笔记.md` | Obsidian 笔记，frontmatter 齐全 |
| `信息.txt` | 标题、来源、时长、抓取时间 |

Obsidian 那边（默认 `/Users/pengzhi/知识库/AI 知识库`）：

```
06 文档与内容/
├── 视频蒸馏/
│   ├── <标题>.md              ← 蒸馏笔记
│   ├── 00 视频笔记索引.md      ← 自动维护
│   └── _原文/<标题> 转写.md    ← 转写留底，笔记末尾有双链
└── 00 地图.md                  ← 「笔记清单」表格自动加一行
```

---

## 四、转写引擎：默认 Groq，三条线都能用

2026-12-06 实测（同一条 **33 分 34 秒** 视频）：

| 引擎 | 状态 | 速度（33 分钟视频） | 时间戳 | 花钱 |
|---|---|---|---|---|
| **groq**（whisper-large-v3-turbo） | ✅ **默认** | **1.4 分钟**，1004 段 | **真时间戳** | **免费**，每天约 2000 次 / 8 小时音频 |
| siliconflow（SenseVoiceSmall） | ✅ 能用 | 4 分钟，464 段 | 按字数估算 | 按量计费 |
| **local**（sherpa-onnx Paraformer，纯 CPU） | ✅ 能用，离线 | 几分钟 | 真时间戳 | 0 |

**Groq 没标点**（分段本身充当句读，一行一句），硅基流动有标点。
想读起来顺、又不在乎慢一倍，就用硅基流动；想快就用 Groq。

> 硅基流动的老 Key 曾余额为 0（所有语音模型返 402），换新 Key 后实测连通。
> 它只回纯文本、不返回分段，所以时间戳只能按字数估算。

### 接 Groq（3 分钟，不用信用卡）

1. 打开 <https://console.groq.com/keys>，用 Google / GitHub 账号登录
2. 点 **Create API Key**，名字随便写（比如 `video-workbench`），复制出来的 `gsk_...`
   —— **只显示一次**，先粘到记事本里
3. 工作台 → 左下「⚙︎ 设置」→ 找到 **「Groq API Key（云端转写用，免费）」** → 粘贴 → 保存
4. 点右上角的 **「测试云端转写」** —— 显示「✅ 连通」就成了
5. 主界面「转写」下拉选 **「云端 · Groq（免费）」**，或者留在「云端优先 → 本地兜底」
   （auto 会自己挑有 Key 的那个，Groq 优先）

**不想花这 3 分钟也行**：本地引擎照样跑，只是慢。选「云端优先 → 本地兜底」时，
云端挂了会自动退回本地，不会中断。

---

## 五、蒸馏：现在用 DeepSeek，出的是正经笔记

蒸馏要的就是一个能跑 `POST {base_url}/chat/completions` 的模型，任何 OpenAI 兼容的都能用
（Anthropic `/v1/messages`、Gemini 原生协议不行，得有兼容层）。

现在配的是：

| 项 | 值 |
|---|---|
| `DISTILL_PROVIDER` | `deepseek` |
| `DISTILL_BASE_URL` | `https://freesharenow.com/v1` |
| `DISTILL_MODEL` | `deepseek-v4.1-flash` |
| `DISTILL_MAX_TOKENS` | `8192` |

实测：一条 32 秒短视频，取到正文约 12–26 秒，出 2000 字左右的结构化笔记
（frontmatter 齐全、结论在首屏、方法论带 `[mm:ss]` 时间戳、分类写进属性与 tags）。
没配模型时仍会 **rules 降级**（按关键词抽句子，`status: 待蒸馏`），链路不会断。

要点：

- `deepseek-v4.1-flash` 是**推理型**模型，会先吃一段 reasoning token。若笔记被截断，把
  `DISTILL_MAX_TOKENS` 调更大；纯文本模型（`deepseek-chat`）不需要这么大
- 不建议用带思维链的 `*-reasoner`：忽略 temperature、爱把 frontmatter 写坏
- 长视频按 ~90 秒切块分别蒸馏，最后一步合并；合并那步输出最长，`DISTILL_MAX_TOKENS` 给它留够

三条换模型的路：

1. **官方 DeepSeek** —— 设置里 provider 选 `deepseek`，key 填 `sk-...`，模型 `deepseek-chat`（便宜、稳）
2. **换一家** —— 设置里改 `DISTILL_BASE_URL` + `DISTILL_API_KEY`，任何 OpenAI 兼容的都行
3. **本地 Ollama** —— 装 ollama 拉个 qwen2.5:7b，`DISTILL_BASE_URL=http://localhost:11434/v1`

改完点「测试模型」，显示可用就成。之后重跑一次，笔记会覆盖成蒸馏版。

---

## 六、界面里的顺手功能

- **笔记里的 `[03:24]` 可以点** —— 点一下右边播放器跳到那一秒（Whishper 的做法）
- **编辑** —— 网页里直接改笔记，保存写回 `.md`
- **导出** —— `.md` / `.srt` 字幕
- **在 Obsidian 打开 / 在 Finder 显示** —— 不用自己翻文件
- **设置里密钥留空 = 不修改**，填了才覆盖

---

## 七、命令行也能用

```bash
./scripts/summarize.sh "https://v.douyin.com/xxxx/"      # 一条龙
./scripts/summarize.sh --ui                              # 起网页
./scripts/summarize.sh --check                           # 测云端密钥
```

| 文件 | 干什么 |
|---|---|
| `scripts/pipeline.py` | 唯一编排器，网页和命令行都走它 |
| `scripts/douyin_fetch.py` | 抖音：headless Chrome + a_bogus 签名 |
| `scripts/transcribe_any.py` | 本地 faster-whisper 转写 |
| `scripts/transcribe_cloud.py` | 云端转写（切块 + 拼时间戳） |
| `scripts/distill.py` | 蒸馏笔记（LLM / rules 降级） |
| `scripts/publish.py` | 落进 Obsidian + 维护索引和地图 |
| `server/app.py` | 本地 Web 服务 |

---

## 八、抖音收藏夹：自动取链接，不用粘

### 8.1 两条通道，默认官方优先

同步收藏有两条路，程序会自动挑：

| | 官方 CLI 通道（首选） | Chrome 通道（兜底） |
|---|---|---|
| 原理 | 抖音开放平台官方接口 | headless Chrome 滚页面抓 DOM |
| 速度 | **211 条约 20 秒** | 滚一页等一页，慢得多 |
| 抖音改版 | 不受影响 | 一改版就废 |
| 额外数据 | **点赞 / 评论 / 收藏 / 分享 四个数 + 作者名** | 只有标题和封面 |
| 登录 | 扫一次码，**6 小时过期** | 扫一次码，几个月有效 |
| 需要装 | `douyin-open-cli` | 本机 Chrome |

顺序是：**先试官方 → 不通就安静退回 Chrome**。所以官方登录态过期了也不会中断，
只是当次变慢、且拿不到互动数。

手动指定通道：

```bash
python3 scripts/dy_favs.py sync --source official   # 只走官方，不通就报错
python3 scripts/dy_favs.py sync --source chrome     # 只走 Chrome
python3 scripts/dy_favs.py sync                     # auto（默认）
```

也可以用环境变量 `DOUYIN_SOURCE=official|chrome|auto` 固定下来。

### 8.2 装官方 CLI（一次性）

```bash
tmp_dir="$(mktemp -d)"
curl --fail --location --proto '=https' --proto-redir '=https' \
  'https://lf-aihub.douyinpic.com/obj/developer/douyin-open-cli/install.sh' \
  --output "$tmp_dir/install.sh" && sh "$tmp_dir/install.sh"
douyin-open-cli auth login          # 抖音 App 扫码
```

装到 `~/.local/bin/douyin-open-cli`（19MB 单文件）+ `~/.agents/skills/douyin-open-cli/`。
**不装也能用**，只是走 Chrome 通道。卸载就是删掉这两个路径。

查状态：`python3 scripts/dy_favs.py status` 里的 `official` 字段会告诉你
装没装、登录了没、还能用到几点。

> **官方 CLI 的真实能力（2026-12-06 实测 v1.0.12）**：只有 `auth` / `user favorites` /
> `video list` / `video text` / `self update` 五组八条命令，**全是只读**。
> 没有搜索、没有评论、没有发布。`video text` 只对**自己发的视频**有效
> （他人视频报 `err_no 28001007 只能查自己的视频`），而且返回纯文本、**没有时间戳**，
> 所以**不能**用来替代本地转写。宣传稿里说的「AI 代发视频、替你回评论」并不存在。

### 8.3 原来的 Chrome 流程（还在，兜底用）

界面上「抖音收藏」那一页，走三步：

1. **登录一次** —— 点「窗口登录」，弹出专用 Chrome 窗口，扫码登一次。
   （登录成功的唯一标准是**真能抓到收藏页的视频**，不是某个 cookie —— 抖音的 `LOGIN_STATUS`
   在 PC 网页版已经不再写了，别被它误导。）
   登录态存在 `~/.video-workbench/chrome-profile`，之后**一直有效**，不用反复扫。
   （本机 Chrome 里抖音还登着的话，点「用 Chrome 登录态」可以免扫码直接搬过来。）
2. **同步收藏** —— 自动打开收藏页、往下滚，把所有视频链接收进本地缓存
   （`~/.video-workbench/douyin_favs.json`），带封面和标题，界面上排成网格。
3. **勾选入队 / 一键跑完** —— 选中的灌进同一条流水线；跑过的 id 记在
   `~/.video-workbench/queued_ids.json`，下次不会重复处理。

打开第 2 步的**「自动同步」开关**（`DOUYIN_AUTOSYNC=on`，间隔默认 30 分钟）之后，
工作台自己定时抓收藏、把新视频排队跑完 —— 你连界面都不用点。

命令行等价物：

```bash
python3 scripts/dy_favs.py status          # 登录态 + 缓存情况
python3 scripts/dy_favs.py login --mode window
python3 scripts/dy_favs.py import          # 借本机 Chrome 登录态
python3 scripts/dy_favs.py sync --limit 80 # 抓收藏（离线无窗口）
python3 scripts/dy_favs.py stop            # 关掉专用 Chrome
```

---

## 九、MCP：让别的 AI 直接接管工作台

工作台自带一个 MCP Server（18 个工具），Cursor / Claude Desktop / Zed / 自己写的 agent
都能直接连上来控制它 —— **不用在工作台里再塞一个 AI**。

#### 收藏分类（蒸馏前先归堆）

收藏夹内容杂，同步完会**按标题自动分类**（纯本地规则 `scripts/classify.py`，不花 token、不要模型）：
英语学习 / 跨境电商 / AI 与工具 / 编程与技术 / 健身与体态 / 求职与升学 / 情感与沟通 /
认知与心理 / 表达与写作 / 办公与效率 / 生活与娱乐 / 其他。

- 抖音页顶部一排分类 chip：点一下只看这一类，每类标题栏有「选中这类」「整类排队」
- 分好的类会写进笔记 frontmatter（`分类: X`）并进 tags，Obsidian 里能直接筛
- 分类规则写在 `scripts/classify.py` 的 `RULES` 里，想加词/加类直接改，改完点「重新分类」
- 命令行：`python3 scripts/classify.py`（补分类）`--force`（全重分）`--title "标题"`（单条试算）
- Obsidian 里的总目录 `00 视频笔记索引.md` 也是**按分类归堆**的，用
  `python3 scripts/rebuild_index.py` 重建（扫一遍库里所有笔记，重写索引）
- 无人声的视频（纯音乐/纯画面）会登记成 `status: 无语音` 的条目，转写 0 段时任务直接报失败并说明原因，
  不会再留一个空笔记假装成功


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

纯标准库实现，不用装 MCP SDK；服务没起会自动拉起来。也能走 HTTP：
`POST http://127.0.0.1:8765/mcp`（JSON-RPC）。

详细工具表、编排套路、排错见 [`docs/MCP接入.md`](docs/MCP接入.md)。

---

## 十、已知限制

1. **本地转写慢**：6 分钟视频要 5–7 分钟。想快就上云端。`medium` 更准但慢 3 倍，`base` 快但错字多。
2. **抖音靠逆向**：headless Chrome 渲染 + `a_bogus` 签名，抖音改版就可能失效
   （失效时 `yt-dlp` 那条路会报 `Fresh cookies are needed`）。
3. **硅基流动的时间戳是估算值**（它的接口只回纯文本，没有分段）。Groq 走 `verbose_json`，
   拿到的是真时间戳。要绝对精确、又不想花钱，就用本地 sherpa。
4. **蒸馏质量取决于模型**，rules 降级只是骨架。
5. 主要面向中文视频。英文能转，但提示词是按中文写的。
6. **抖音登录会过期**（一般几个月）：`wb_douyin_import` / 界面会明确提示「Chrome 登录已过期」，
   重新扫一次码即可，收藏缓存和跑过的记录都不会丢。
7. **抖音会改版**：收藏页的 DOM 结构变了，抓取脚本（`scripts/dy_favs.py` 里的 `HARVEST_JS`）要跟着改。
   走官方通道时不受影响。
8. **官方 CLI 登录态只有 6 小时**（实测 16:55 登录 → 22:55 过期，宣传说 1 天是不准的）。
   过期后当次同步会自动退回 Chrome 通道，互动数拿不到；想恢复就再跑一次
   `douyin-open-cli auth login`。
9. **官方 CLI 拿不到播放量 / 完播率 / 涨粉数**，只有点赞、评论、收藏、分享四个数。
