# VirtualsWatch

Virtuals 新项目及 VIRTUAL 官方代币行情监控，通过飞书和 Telegram 推送。

本次备份日期：2026-12-12。`VIrtualsWatch.py` 与本机后台运行版本一致。

## 当前功能

- 每 15 秒扫描一次，上线 4 小时内的新项目进入监控。
- 持有人数从 20 人起提醒，此后每增加 5 人提醒一次；首次达到或跨过 200 人仍提醒一次，之后静默。
- 项目方 X 粉丝数大于 100 时也触发提醒。首次获取的粉丝数跨重启缓存，后续推送复用。
- 项目推送附带所属链、发射模式、防狙击税总时长及剩余时间、项目方 X、粉丝数和推送时间。
- 监控 VIRTUAL 的 5 分钟、15 分钟、1 小时、6 小时和 24 小时涨跌，以及关键价位变化；多源报价校验并设置冷却时间。
- 每天北京时间 19:00 汇报一次。项目扫描或 VIRTUAL 行情连续异常 10 分钟时通知飞书。
- 每次新进程启动、完成首次数据检查后，向飞书发送一条启动自检，包含启动时间、项目扫描、行情和数据库状态；发送失败记录日志，程序继续监控。
- SQLite 保存行情、提醒状态和 X 粉丝数缓存；后台日志自动轮转并隐藏推送凭据。

## 运行

安装依赖并运行：

```sh
python3 -m pip install requests
python3 VIrtualsWatch.py
```

运行前，通过环境变量配置需要的推送通道：

| 环境变量 | 用途 |
| --- | --- |
| `Feishubot` | 飞书机器人 Webhook；启动自检及异常通知使用此通道 |
| `FeishubotMY` | 飞书签名密钥；机器人启用签名校验时填写 |
| `TelegramBotAPI` | Telegram Bot Token，可选 |
| `TelegramChatID` | Telegram 接收会话 ID，使用 Telegram 时填写 |
| `XBearerToken` | X API Bearer Token，可选；未配置时尝试公开粉丝数接口 |
| `VirtualsWatchStateDB` | SQLite 文件路径，默认 `~/.virtualswatch/virtualswatch.db` |
| `VirtualsWatchLogDir` | 后台日志目录；不配置时输出到终端 |

凭据从环境变量读取。本仓库不包含本机密钥、运行日志或数据库缓存。

## 版本备份

- `backup-before-2026-12-12`：本次更新前的 GitHub 版本。
- `backup-2026-12-12`：本次备份的后台监控程序版本。
