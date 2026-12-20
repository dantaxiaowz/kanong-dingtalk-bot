# GitHub Actions 云端 24 小时推送部署指南（电脑关机也运行）

本项目已内置 GitHub Actions 工作流文件 `.github/workflows/kanong-monitor.yml` 与脱敏配置 `config.github.json`，上传到 GitHub 后即可实现**免服务器、电脑关机也能 24 小时推送**。

> **安全提示**：`.gitignore` 已严格排除本地 `config.json`（含你的真实钉钉密钥）与 `state.json`，请**不要**手动把 Webhook 或 Secret 写进仓库文件里，统一放到 GitHub Secrets 中保管！

---

## 第一步：在 GitHub 创建仓库

1. 登录 [GitHub](https://github.com/new) 新建一个仓库（例如命名为 `kanong-dingtalk-bot`）。
2. **重要：公开仓库 vs 私有仓库的选择**
   - **Public（公开仓库，推荐）**：GitHub Actions **完全免费、不限运行分钟数**！你的钉钉 Webhook 和加签密钥存放在 GitHub Secrets 里，别人完全看不到；代码和配置本身没有任何隐私信息。
   - **Private（私有仓库）**：GitHub 免费账号每月仅送 **2,000 分钟**（每次任务最少按 1 分钟计费）。如果建私有仓库，请打开 `.github/workflows/kanong-monitor.yml`，把 `cron: '*/5 * * * *'` 改成 `cron: '*/25 * * * *'`（每 25 分钟抓取一次，每月约 1,730 分钟，刚好在免费额度内）。

---

## 第二步：配置 GitHub Secrets（填入钉钉密钥）

打开刚建好的 GitHub 仓库 → 顶部 **Settings** → 左侧 **Secrets and variables** → **Actions** → 点击 **New repository secret**，依次添加：

| Secret 名称（严格区分大小写） | 填入内容 |
| --- | --- |
| `DINGTALK_WEBHOOK` | 你的钉钉机器人 Webhook 地址（`https://oapi.dingtalk.com/robot/send?access_token=...`） |
| `DINGTALK_SECRET` | 你的钉钉加签密钥（`SEC...` 开头） |

（如果机器人用了自定义关键词而非加签，再加一个 `DINGTALK_KEYWORD` 即可。）

---

## 第三步：上传代码到 GitHub

在桌面 `D:\Desktop\kanong-dingtalk-bot` 目录打开 PowerShell，运行下面命令（把仓库地址换成你自己的）：

```powershell
cd D:\Desktop\kanong-dingtalk-bot
git branch -M main
git remote add origin https://github.com/你的用户名/kanong-dingtalk-bot.git
git push -u origin main
```

---

## 第四步：手动测试 & 避免本地重复推送

1. 打开仓库顶部的 **Actions** 页面（如提示启用 Actions，点击绿色启用按钮）。
2. 左侧选中 **51kanong 羊毛交流 -> 钉钉24小时推送** → 点击右侧 **Run workflow** → `mode` 选 `test` → 点击运行。
3. 几十秒后看到绿色对勾、钉钉群收到带图和链接的测试消息，即表示云端部署成功！之后会自动按计划 24 小时运行。
4. **避免双份推送**：云端跑通后，双击桌面上的 `24h_stop.bat` 关闭本机 Windows 24 小时任务，以后电脑关机也会由 GitHub 云端持续推送。

---

## 进阶：公开仓库实现“近 50 秒级”实时推送

GitHub Actions 的 `cron` 最短约每 5 分钟触发一次。如果你建的是 **Public（公开仓库，免费无限时长）**，想接近每 50 秒抓一次，可以把 `.github/workflows/kanong-monitor.yml` 第 61 行的：

```yaml
python monitor.py --config config.github.json --no-log-file --once
```

改为：

```yaml
python monitor.py --config config.github.json --no-log-file --duration-seconds 240
```

这样每次 5 分钟定时触发后，云端任务会在内部每 50 秒循环抓取一轮（持续 4 分钟），然后自动保存 `state.json` 并交接给下一次定时任务。

---

## 注意事项

1. **海外节点访问**：GitHub Actions 运行在海外机房。如果某天 `51kanong.com` 开启了针对海外 IP 的访问限制，Actions 日志中会出现请求超时或拦截提示；遇到这种情况再改用国内轻量服务器运行即可。
2. **60 天不活跃暂停**：GitHub 默认如果仓库连续 60 天没有任何 commit，会自动暂停 `schedule` 定时任务，届时到 Actions 页面点一下 **Enable workflow** 即可恢复。
