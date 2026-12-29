# Telegram 公开频道订阅自动采集与发布系统 (`ssss`)

本项目在原有 `node_bot.py` 手动订阅解析机器人基础上进行模块化升级，新增 **Telethon 个人账号监听 + SQLite 持久化与漏消息补偿 + 安全版 Cloudflare Worker 中转 + aiogram 自动发布** 完整流水线，同时保留原有私聊手动发送订阅链接生成预览和 TXT 文件的功能（与自动流水线复用同一套 `SubscriptionService`）。

## 系统架构

```text
第三方公开来源频道 (个人账号仅需加入，无需管理员权限)
        │  events.NewMessage + 周期/重连补偿扫描
        ▼
channel_monitor.py (Telethon)
        │  subscription_extractor.py (文本/隐藏链接/URL实体/媒体说明/白名单)
        ▼
storage.py (SQLite WAL + 唯一约束 + 游标 + 重试/退避 + 崩溃恢复)
        │
        ▼
pipeline.py (有界并发 MAX_CONCURRENT_JOBS)
        │
        ▼
subscription_service.py ──► worker_client.py ──POST/Bearer──► Cloudflare Worker (HTTPS/白名单/SSRF防护)
        │  node_parser.py (Base64/原始URI/5协议/协议感知指纹去重)
        │  node_renamer.py (防误匹配地区识别 + 含 SSR 重编码)
        ▼
publisher.py (aiogram Bot, UUID 独立临时文件, HTML 转义, 1024 字符限制, FloodWait 处理)
        │
        ▼
目标发布频道 (Bot 需为管理员，授予发布消息与发送文件权限)
```

## 项目目录结构

```text
ssss/
├── node_bot.py                 # 统一入口：协调 Telethon、SQLite 流水线与 aiogram Bot（保留手动功能）
├── auth_telethon.py            # Telethon 个人账号一次性交互授权与 Session 校验工具
├── config.py                   # 环境变量加载与校验
├── logging_utils.py            # 轮转日志与密钥/URL/手机号脱敏过滤器
├── channel_monitor.py          # Telethon 公开频道监听、白名单过滤、断线重连与历史补偿扫描
├── web_channel_monitor.py      # 免 Telethon 公开频道网页预览轮询采集器（t.me/s/）
├── publish_profiles.py         # 多版本分频道发布配置加载、校验与内联按钮构建
├── subscription_extractor.py   # 订阅链接提取与清洗（支持 UTF-16 实体偏移与域名白名单）
├── subscription_service.py     # 统一订阅抓取、解析、合并、指纹去重、改名与 TXT 生成服务
├── worker_client.py            # 连接池 aiohttp 客户端（POST + Bearer + 流式体积限制）
├── node_parser.py              # 多协议节点解析器与协议感知 SHA-256 指纹
├── node_renamer.py             # 防误匹配地区识别与 5 协议重命名（补齐 SSR 重编码）
├── publisher.py                # 多版本自动发布 TXT 文件、自定义文案与底部按钮（HTML 转义/并发隔离）
├── pipeline.py                 # 有界并发任务调度、分频道发布记录与重启恢复流水线
├── storage.py                  # SQLite 持久化层（含 task_publications 分频道记录表）
├── publish_profiles/           # 3 套扁平发布配置模板（channel_1~3.example.env，亦兼容 .json）
├── cloudflare-worker/
│   ├── src/index.js            # 升级版 Cloudflare Worker（POST + Bearer + 白名单 + SSRF/跳转/超时/流式限制）
│   ├── wrangler.toml           # Wrangler 部署配置模板
│   ├── README.md               # Worker 部署说明
│   └── test/worker.test.mjs    # Node.js 自动化测试
├── tests/                      # Python pytest 自动化回归测试套件
├── data/                       # 运行期 SQLite 与 Telethon Session 目录（Git 忽略）
├── logs/                       # 运行日志目录（Git 忽略）
├── requirements.txt            # Python 依赖列表
├── pyproject.toml              # pytest 配置
├── .env.example                # 环境变量配置模板
└── .gitignore                  # 敏感文件与运行产物忽略规则
```

---

## 完整部署指南

### 1. Python 环境安装

建议使用 **Python 3.10 及以上版本**（已于 Python 3.12 验证）。

Ubuntu / Debian 示例：

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip sqlite3
python3 --version
```

### 2. 安装 Python 依赖 (`requirements.txt`)

```bash
git clone https://github.com/alnawei/ssss.git
cd ssss
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### 3. 创建 Telegram `API ID` 和 `API HASH`

1. 浏览器访问 [https://my.telegram.org](https://my.telegram.org)。
2. 使用即将用于监听公开频道的**个人 Telegram 账号手机号**登录。
3. 点击 **API development tools**。
4. 填写 App title 与 Short name，创建一个应用。
5. 记录页面显示的 `App api_id`（纯数字）与 `App api_hash`（32 位字符串）。

> **安全提醒**：切勿将 `API ID`、`API HASH`、`BOT_TOKEN`、`CF_WORKER_SECRET` 或两步验证密码写入代码或提交至 Git 仓库。

### 4. 填写 `.env` 配置文件

从模板复制 `.env`（**不会覆盖已有 `.env`**）：

```bash
cp -n .env.example .env
chmod 600 .env
```

核心环境变量说明：

| 变量名 | 必填 | 示例 / 默认值 | 说明 |
| --- | --- | --- | --- |
| `BOT_TOKEN` | 是 | `123456:ABC...` | 向 `@BotFather` 申请的 Bot Token |
| `TELETHON_API_ID` | 监听时必填 | `1234567` | 来自 my.telegram.org |
| `TELETHON_API_HASH` | 监听时必填 | `01234567...` | 来自 my.telegram.org |
| `TELETHON_PHONE` | 授权时必填 | `+8613800138000` | 个人账号手机号（带国际区号） |
| `TELETHON_SESSION_PATH` | 否 | `./data/telethon_listener` | Session 文件前缀（实际文件为 `.session`） |
| `SOURCE_CHANNELS` | 监听时必填 | `@ch1,https://t.me/ch2,-1001234567890` | 监听的公开来源频道白名单（逗号分隔） |
| `OUTPUT_CHANNEL_ID` | 监听时必填 | `-1009876543210` | 目标发布频道 ID（或 `@username`） |
| `CF_WORKER_URL` | 是 | `https://xxx.workers.dev` | Cloudflare Worker HTTPS 地址 |
| `CF_WORKER_SECRET` | 是 | 随机长密钥 | 与 Worker Secret `WORKER_TOKEN` 保持一致 |
| `CUSTOM_SUFFIX` | 否 | `\| 线路定制：@your_channel` | 节点统一改名后缀 |
| `SUBSCRIPTION_DOMAIN_WHITELIST` | 否 | 留空 | Python 端提取链接可选域名白名单 |
| `SUBSCRIPTION_DOMAIN_BLACKLIST` | 否 | 留空 | Python 端提取链接可选域名黑名单（逗号分隔，如 `.ads.net`） |
| `SUBSCRIPTION_URL_EXCLUDE_PATTERNS` | 否 | 留空 | Python 端排除 URL 的可选正则列表（逗号分隔，如 `/live$`） |
| `MAX_CONCURRENT_JOBS` | 否 | `2` | 流水线最大并发任务数 |
| `MAX_RETRIES` | 否 | `3` | 可重试错误最大重试次数 |
| `REQUEST_TIMEOUT` | 否 | `20` | Worker 请求超时（秒） |
| `MAX_SUBSCRIPTION_SIZE` | 否 | `5242880` | 单订阅响应体上限（字节，5 MiB） |
| `WORKER_MAX_RESPONSE_SIZE` | 否 | `5242880` | Worker 返回上限（字节，取二者较小值） |
| `MAX_NODES_PER_TASK` | 否 | `5000` | 单任务最大节点数 |
| `RETRY_BASE_DELAY` / `RETRY_MAX_DELAY` | 否 | `5` / `300` | 指数退避基础秒数与上限 |
| `FAILURE_NOTIFY_ENABLED` | 否 | `false` | 任务最终失败是否通知管理员 |
| `FAILURE_NOTIFY_CHAT_ID` | 条件 | 管理员 Chat ID | 开启失败通知时填写 |
| `COMPENSATION_SCAN_INTERVAL` | 否 | `300` | 低频补偿扫描周期（秒） |
| `COMPENSATION_SCAN_LIMIT` | 否 | `100` | 单批补偿扫描消息数 |
| `INITIAL_BACKFILL_ENABLED` | 否 | `false` | 首次启动是否补抓最近几条历史消息 |
| `INITIAL_BACKFILL_LIMIT` | 否 | `5` | 首次补抓上限 |
| `MONITOR_MODE` | 否 | `telethon` | `telethon`（个人号实时监听）或 `web`（免 Telethon，`t.me/s/` 网页预览轮询） |
| `WEB_POLL_INTERVAL` | 否 | `60` | `web` 模式轮询间隔（秒，15–3600） |
| `WEB_MONITOR_PROXY` | 否 | 留空 | `web` 模式访问 `t.me/s/` 的可选 HTTP/HTTPS 代理 |
| `ENABLE_CHANNEL_MONITOR` | 否 | `true` | 是否开启频道自动监听与发布流水线 |
| `ENABLE_MANUAL_BOT` | 否 | `true` | 是否保留原有 Bot 私聊手动解析功能 |
| `DATABASE_PATH` | 否 | `./data/subscriptions.db` | SQLite 数据库路径 |
| `TEMP_DIR` | 否 | `./data/tmp` | 并发隔离临时文件目录 |
| `LOG_LEVEL` / `LOG_FILE` | 否 | `INFO` / `./logs/app.log` | 日志级别与文件路径 |

### 4.1 免 Telethon 模式（`MONITOR_MODE=web`）

如果你暂时无法在 `my.telegram.org` 申请到 `API ID` / `API HASH`，可直接启用内置的 `web_channel_monitor.py`（通过 `https://t.me/s/<频道名>` 公开网页预览轮询，**无需个人账号、无需 `auth_telethon.py`、无需新增依赖**）：

```env
MONITOR_MODE=web
WEB_POLL_INTERVAL=60
WEB_MONITOR_PROXY=
ENABLE_CHANNEL_MONITOR=true
ENABLE_MANUAL_BOT=true

BOT_TOKEN=你的_Bot_Token
SOURCE_CHANNELS=@public_channel_1,https://t.me/public_channel_2
OUTPUT_CHANNEL_ID=-1009876543210
CF_WORKER_URL=https://你的worker地址.workers.dev
CF_WORKER_SECRET=与_WORKER_TOKEN_一致
```

- **适用条件与限制**：仅支持**已开启公开网页预览**的频道（`SOURCE_CHANNELS` 必须为 `@username` 或 `t.me/<username>` 链接，不支持纯数字 ID、私有频道或 `t.me/+...` 邀请链接）；消息发现延迟约为 `WEB_POLL_INTERVAL` 秒。
- **能力一致性**：同样支持首次基线不发历史消息、重启后 `?after=<id>` 补扫、SQLite 唯一约束去重、隐藏链接与内联 URL 按钮提取、跳过引用回复中的旧链接。
- **后续切回 Telethon**：申请到 `API ID` / `API HASH` 后，填写 `TELETHON_*`、执行 `python auth_telethon.py`，再将 `MONITOR_MODE` 改回 `telethon` 重启即可。

### 5. 执行首次 Telethon 授权

首次授权与主程序运行完全分离。**两步验证密码不会也严禁写入 `.env`**，必须在终端交互输入：

```bash
source .venv/bin/activate
python auth_telethon.py
```

流程说明：
1. 连接 Telegram 并向个人账号发送登录验证码。
2. 终端输入验证码（最多尝试 3 次，不会无限循环）。
3. 若开启两步验证（2FA），使用隐藏输入（`getpass`）安全输入密码（最多尝试 3 次）。
4. 自动在 `data/` 下生成 Session 文件，并设置目录权限 `0700`、Session 文件权限 `0600`。

### 6. 确认个人账号 Session 有效

随时可以执行只读校验（不会触发重新发送验证码）：

```bash
python auth_telethon.py --check
```

返回退出码 `0` 表示 Session 有效；返回 `2` 表示 Session 不存在或已失效，需要重新执行 `python auth_telethon.py`。

### 7. 配置来源公开频道

- 第三方公开频道**无需**把你的 Bot 加入频道，也**不需要**管理员权限。
- 只需使用已授权的**个人 Telegram 账号**加入对应公开频道即可。
- `SOURCE_CHANNELS` 支持以下格式（逗号分隔）：
  - `@public_channel`
  - `https://t.me/public_channel` 或 `https://t.me/s/public_channel`
  - 数字 ID（如 `-1001234567890`）
- **不支持**直接填写 `t.me/+...` 或 `t.me/joinchat/...` 邀请链接；如为私有频道，请先用个人账号加入后填写数字 ID。

### 8. 配置目标发布频道

1. 将你的现有 Telegram Bot 添加为目标频道的**管理员**。
2. 授予以下权限：**发布消息（Post Messages）**、**发送文件/文档**。
3. 单频道模式：获取目标频道数字 ID（通常为 `-100` 开头的整数）或公开频道 `@username`，填入 `.env` 的 `OUTPUT_CHANNEL_ID`。

#### 8.1 多版本分频道发布配置（3 个扁平 `.env` 独立文件管理）

如需把**同一份提炼后的 TXT 节点列表**同时发到多个版本（例如 3 个版本，每版本 2 个频道），且每个版本的**文件名、说明文案、底部按钮（4 文本 + 2 链接）、目标频道**都各不相同，只需复制 [publish_profiles/](file:///home/antigravity/alnawei/ssss/publish_profiles/README.md) 下的 3 个模板：

```bash
cp -n publish_profiles/channel_1.example.env publish_profiles/channel_1.env
cp -n publish_profiles/channel_2.example.env publish_profiles/channel_2.env
cp -n publish_profiles/channel_3.example.env publish_profiles/channel_3.env
chmod 600 publish_profiles/channel_*.env
```

分别编辑这 3 个文件，将 Bot 添加为**所有目标频道**的管理员并授予发消息/发文件权限即可（亦兼容旧版 `*.json` 格式）。
- 3 个版本共享同一份节点 TXT 内容（共用全局 `CUSTOM_SUFFIX`）。
- 若某个频道临时发送失败，SQLite 的 `task_publications` 表会记录已成功的频道，重试时**仅补发失败频道**，不会向已成功频道重复刷屏。
- `publish_profiles/*.env` 与 `publish_profiles/*.json` 均已被 `.gitignore` 忽略；详见 [publish_profiles/README.md](file:///home/antigravity/alnawei/ssss/publish_profiles/README.md)。

### 9. 部署 Cloudflare Worker

项目根目录原有损坏的 `Cloudflare Worker` 文件已迁移并升级为 `cloudflare-worker/src/index.js`。部署前请确保已安装 Node.js 18+：

```bash
cd cloudflare-worker
npx wrangler login
```

编辑 `cloudflare-worker/wrangler.toml`，设置允许代理的订阅域名白名单（**安全默认强制开启白名单**，防止开放代理与 DNS 重绑定 SSRF）：

```toml
REQUIRE_DOMAIN_WHITELIST = "true"
ALLOWED_DOMAINS = "sub.example.com,.provider.net"
```

执行部署：

```bash
npx wrangler deploy
```

### 10. 设置 Cloudflare Secret

生成强随机密钥，并通过 Cloudflare Secret 安全注入（**不要写入 `wrangler.toml`**）：

```bash
# 生成随机密钥示例
openssl rand -hex 32

# 设置到 Cloudflare Worker Secret（名称必须为 WORKER_TOKEN）
npx wrangler secret put WORKER_TOKEN
```

将**同一个密钥**填入主程序 `.env` 的 `CF_WORKER_SECRET`，并将 Worker 的 HTTPS 地址填入 `CF_WORKER_URL`。

### 11. 启动主程序

```bash
cd /path/to/ssss
source .venv/bin/activate
python node_bot.py
```

主程序在**单个 `asyncio` 事件循环**内协同启动：
- SQLite 存储与崩溃任务恢复（`processing` 自动重置为 `pending`）
- `aiohttp` 连接池 `WorkerClient`
- 有界并发 `SubscriptionPipeline`
- Telethon 公开频道监听 `ChannelMonitor`（首次启动仅记录最新消息游标基线，不批量发布历史旧消息）
- aiogram Bot 自动发布器与（可选）手动私聊轮询

### 12. 查看运行日志

```bash
tail -f logs/app.log
# 若使用 systemd 运行：
journalctl -u ssss-bot -f
```

日志过滤器会自动脱敏 `BOT_TOKEN`、`TELETHON_API_HASH`、`CF_WORKER_SECRET`、`TELETHON_PHONE`、`Bearer` 凭证及完整订阅 URL。

### 13. 处理 Session 失效

当日志出现 `SessionNotAuthorizedError` 或 `python auth_telethon.py --check` 返回退出码 `2` 时：

```bash
sudo systemctl stop ssss-bot          # 若以 systemd 运行
mv data/telethon_listener.session data/telethon_listener.session.bak 2>/dev/null || true
python auth_telethon.py               # 重新完成一次性交互授权
python auth_telethon.py --check       # 确认返回成功
sudo systemctl start ssss-bot
```

### 14. 服务器重启恢复机制

程序具备完整的重启与断线自愈能力：
- **未完成任务恢复**：启动时 `recover_interrupted_tasks()` 会将上次因崩溃或强杀停留在 `processing` 状态的任务原子重置为 `pending`，绝不误标成功。
- **漏消息补偿**：每个来源频道均持久化 `channel_cursors.last_scanned_message_id`。实时事件只在连续消息 ID 时推进游标；重启、重连及低频补偿扫描会按消息 ID 升序补扫游标之后的新消息，并在 SQLite 单事务内完成“入队 + 游标推进”。
- **去重保证**：`source_messages` 与 `subscription_tasks` 均存在 `UNIQUE(channel_id, message_id)` 约束，实时事件与补偿扫描并发触发也只处理一次；不同消息即使包含同一订阅 URL 仍会重新抓取以获取最新节点。

### 15. 备份 SQLite 和 Session

SQLite 启用了 WAL 模式，**不要直接用 `cp` 拷贝正在写入的 `.db` 文件**，请使用 `sqlite3 .backup` 进行在线一致性备份：

```bash
mkdir -p ~/backups/ssss
chmod 700 ~/backups/ssss

# 在线一致性备份 SQLite
sqlite3 ./data/subscriptions.db ".backup '$HOME/backups/ssss/subscriptions_$(date +%F).db'"

# 备份 Session 与 .env（严禁上传至公开仓库或网盘）
cp -p ./data/telethon_listener.session "$HOME/backups/ssss/telethon_listener.session"
cp -p ./.env "$HOME/backups/ssss/.env"
chmod 600 "$HOME/backups/ssss/"*
```

### 16. 使用 `systemd` 长期运行

创建 `/etc/systemd/system/ssss-bot.service`（按实际用户与路径修改）：

```ini
[Unit]
Description=Telegram Public Channel Subscription Collector & Publisher
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/opt/ssss
EnvironmentFile=/opt/ssss/.env
ExecStart=/opt/ssss/.venv/bin/python /opt/ssss/node_bot.py
Restart=always
RestartSec=10
TimeoutStopSec=30
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

启用并启动：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ssss-bot
sudo systemctl status ssss-bot
```

### 17. 安全迁移服务器

1. 在**旧服务器**停止服务，避免两台服务器同时使用同一 Session 触发 Telegram `AuthKeyDuplicatedError`：
   ```bash
   sudo systemctl stop ssss-bot
   ```
2. 执行在线备份（数据库 `.backup` + `.session` + `.env`）。
3. 通过加密通道（`scp` / `rsync -e ssh`）传输备份文件到新服务器，严禁通过微信、Telegram 公开聊天或明文网盘传输。
4. 在**新服务器**拉取代码、安装 `.venv` 依赖，放回 `.env`、`data/subscriptions.db`、`data/telethon_listener.session`，并校验权限：
   ```bash
   chmod 700 data logs
   chmod 600 .env data/subscriptions.db data/telethon_listener.session
   ```
5. 执行 `python auth_telethon.py --check` 确认 Session 在新服务器有效，确认后再启动 `systemd` 服务。
6. 确认新服务器运行稳定后，清理旧服务器上的 `.session` 和 `.env`。

---

## 运行自动化测试

测试完全使用 Mock 与本地回环服务器，不依赖真实 Telegram 账号、Bot Token 或外部订阅源：

```bash
# Python 回归测试
pytest -v

# Cloudflare Worker 安全与行为测试
node --test cloudflare-worker/test/worker.test.mjs
```