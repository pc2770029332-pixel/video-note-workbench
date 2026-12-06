# 更新记录

人话版。每条只说「现在能干什么了」，技术细节去翻 git log。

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
