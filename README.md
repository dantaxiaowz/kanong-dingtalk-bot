# 卡农论坛（羊毛交流）→ 钉钉群实时监控推送

定时抓取 `https://www.51kanong.com/forum.php?mod=forumdisplay&fid=169&filter=lastpost&orderby=lastpost` 的新帖子，提取**完整标题、正文摘要、帖子原图（自动过滤表情/头像/图标）和原帖链接**，自动去重并推送到钉钉群。

## 1. 获取钉钉群机器人 Webhook

1. 打开目标钉钉群 → 右上角 **群设置** → **机器人** → **添加机器人** → **自定义**。
2. 机器人名字可填例如：`羊毛交流监控`。
3. **安全设置**（三选一，推荐**加签**）：
   - **加签（推荐）**：勾选后复制 `SEC...` 开头的密钥，填入 `config.json` 的 `dingtalk.secret`。
   - **自定义关键词**：例如填 `羊毛`，把同一个词填入 `config.json` 的 `dingtalk.keyword`（程序会自动确保每条消息包含该关键词）。
   - **IP 地址（段）**：填当前运行电脑的公网 IP，`secret` 和 `keyword` 留空即可。
4. 点击完成，复制生成的 **Webhook 地址**（`https://oapi.dingtalk.com/robot/send?access_token=...`）。

## 2. 配置 `config.json`

打开 `config.json`，把 Webhook 和安全配置填进去：

```json
{
  "forum_url": "https://www.51kanong.com/forum.php?mod=forumdisplay&fid=169&filter=lastpost&orderby=lastpost",
  "dingtalk": {
    "webhook": "https://oapi.dingtalk.com/robot/send?access_token=你的token",
    "secret": "SEC你的加签密钥（如用加签则填写，否则留空）",
    "keyword": "",
    "msg_type": "actionCard",
    "at_all": false
  },
  "monitor": {
    "mode": "new_appear",
    "poll_interval_seconds": 60,
    "initial_send_count": 3,
    "max_images_per_post": 4,
    "max_body_chars": 300,
    "include_pinned": false,
    "only_with_images": false,
    "include_keywords": [],
    "exclude_keywords": [],
    "send_delay_seconds": 3.5,
    "request_interval_seconds": 1.5,
    "max_pages": 3,
    "request_timeout_seconds": 15,
    "state_file": "state.json"
  }
}
```

### 常用配置说明

| 字段 | 说明 |
| --- | --- |
| `dingtalk.msg_type` | `actionCard`（默认，图文 Markdown + 底部「查看原帖」按钮）或 `markdown`（纯 Markdown 图文链接，支持 `at_all: true`） |
| `monitor.mode` | `new_appear`（默认，页面新出现的帖子各推一次，不重复刷屏）<br>`new_post_only`（仅推新发布的帖子，忽略旧帖被回复顶上来）<br>`lastpost_update`（新帖或老帖有新回复时都推） |
| `monitor.poll_interval_seconds` | 刷新间隔（秒），默认 `60`（推荐 `30` 配合下方自适应限流切换） |
| `monitor.rate_limit_poll_interval_seconds` | 当 30 分钟内触发多次 `429` 限流时自动切换到的稳态刷新间隔（例如设为 `45`，留空或 `0` 表示关闭自动调速） |
| `monitor.initial_send_count` | 首次启动时推送最新几条，默认 `3`（避免首次刷屏触发钉钉每分钟 20 条限流） |
| `monitor.include_keywords` | 仅推送包含任意指定关键词的帖子，例如 `["浦发", "红包"]`，留空表示全部推送 |
| `monitor.exclude_keywords` | 屏蔽包含指定关键词的帖子 |
| `monitor.only_with_images` | 设为 `true` 时只推送带图片的帖子 |
| `monitor.max_pages` | 当第 1 页全为未读新帖时最多自动翻页补抓几页（默认 `3`，可防止限流恢复或定时延迟后漏帖） |
| `monitor.request_interval_seconds` | 访问论坛任意两次 HTTP 请求的最小间隔秒数（默认 `1.5`，防止过滤跳过时连续抓取触发 429） |

## 3. 运行方式

- **查看 24 小时后台任务状态与日志**：双击 `24h_status.bat`
- **开启 24 小时后台开机自启推送**：双击 `24h_start.bat`
- **停止/暂停 24 小时后台推送**：双击 `24h_stop.bat`
- **本地预览抓取效果（不发钉钉）**：双击 `test_dry_run.bat` 或运行：
  ```powershell
  python monitor.py --dry-run --limit 3
  ```
- **发送 1 条真实带图帖子测试钉钉**：填好 Webhook 后双击 `test_send.bat` 或运行：
  ```powershell
  python monitor.py --test-send
  ```
- **持续刷新监控并推送**：双击 `start.bat` 或运行：
  ```powershell
  python monitor.py
  ```
- **单次运行（配合 Windows 任务计划程序）**：
  ```powershell
  python monitor.py --once
  ```

运行日志会保存在 `logs/monitor.log`，已推送记录保存在 `state.json`（如需重新抓取可运行 `python monitor.py --reset-state`）。
