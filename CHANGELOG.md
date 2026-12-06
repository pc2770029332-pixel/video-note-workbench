# 更新记录

人话版。每条只说「现在能干什么了」，技术细节去翻 git log。

---

## v0.2.2-cloud-status-fix — 2026-12-06

**云端没坏，是「报错话术」和「探测方式」坏了。这一版把四个会骗你的地方修好了。**

### 变了什么

- **「测试云端转写」不再报「未知 provider: local」这种鬼话。**
  现在它会直接告诉你：当前是本地离线模式，云端压根没开，要测就去设置里切成
  siliconflow 或 groq。密钥没填也会直说是哪个 Key 空的。
- **「云端优先 → 本地兜底」这个选项现在是真的。**
  以前选它会读到配置里的 `local` 就闷头跑本地，云端一次都没试过（白等好几分钟）。
  现在会**真的先上传云端**，失败了才退回本地。实测：402 → 自动回退 → 照样出 4 段转写。
- **抖音官方通道的状态不再永远显示「未确认」。**
  那个 CLI 冷启动要 11~15 秒，代码只给了 8 秒，必然超时。改成 25 秒后能正常显示
  「已登录，有效期至 X 点 X 分」。
- **`./scripts/summarize.sh --check` 能用了。**
  以前它直接 `source .env`，而 `.env` 里 `SHERPA_TERMS` 带空格，被 shell 当命令执行，
  报 `RPA: command not found`，整条命令根本没跑到。改成用 python 解析后逐条导出。

### 注意

- **硅基流动账户余额是 0，所有语音模型都返 402。** 这是钱的问题，代码修不了。
  要恢复云端转写：充值，或者改用 Groq（免费，每天约 8 小时音频）。
- 蒸馏那条线（DeepSeek）一直是好的，连测 3 次 4~10 秒返回。

---

## v0.2-official-favorites — 2026-12-06

**现在同步抖音收藏会先走官方接口，比以前快、比以前稳，还多给你四个数据。**

### 变了什么

- 同步收藏时，程序先试着用抖音官方的 `douyin-open-cli` 去拿。
  拿得到就完全不启动 Chrome——**211 条约 20 秒**，比以前滚页面快一大截。
- 每条收藏多了 **点赞 / 评论 / 收藏 / 分享** 四个数和**作者昵称**（以前只有标题和封面）。
- 官方那条路不通（没装、或者登录态过期），会**自动退回原来的 Chrome 方案**，不会中断。
- 抖音改版不再影响收藏同步（官方接口不怕改版）。

### 你要做什么

想用新的快通道，装一次官方 CLI 并扫码（**不装也能用，只是走老路**）：

```bash
tmp_dir="$(mktemp -d)"
curl --fail --location --proto '=https' --proto-redir '=https' \
  'https://lf-aihub.douyinpic.com/obj/developer/douyin-open-cli/install.sh' \
  --output "$tmp_dir/install.sh" && sh "$tmp_dir/install.sh"
douyin-open-cli auth login
```

### 注意

- **官方登录态只有 6 小时**，过期后当次会退回 Chrome 通道，互动数拿不到。想恢复再扫一次码。
- 官方 CLI **不能**替代本地转写：它的逐字稿只对你自己发的视频有效，而且没有时间戳。
- 想强制指定通道：`python3 scripts/dy_favs.py sync --source official`（或 `chrome`）。

---

## v0.1-baseline — 2026-12-06

改造前的存档点。这个版本能干的事：

- 粘链接 → 解析 → 下载 → 转写 → 蒸馏成笔记 → 落进 Obsidian
- 本地 faster-whisper 转写（带精确时间戳），或云端
- 抖音收藏夹用 headless Chrome 抓
- MCP Server 18 个工具，别的 AI 可以接管工作台

**这个版本随时可以回退**：`git checkout v0.1-baseline`
