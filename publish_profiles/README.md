# 多版本分频道发布配置说明（扁平 `.env` 风格）

本目录用于把**同一份提炼后的 TXT 节点列表**分别发布到多个版本（例如 3 个版本）。每个版本只需一个像主 `.env` 一样清爽的配置文件（**无需写 JSON 括号、引号或逗号**），即可独立配置：
- **2 个及以上目标发送频道**（`CHANNEL_IDS`）
- **独立文件名前缀与说明文案**
- **6 个底部按钮**（前 4 个文本弹窗按钮 + 后 2 个链接跳转按钮）

> 同时保留对旧版 `*.json` 配置文件的兼容。

- 真实配置文件：`publish_profiles/*.env`（已被 `.gitignore` 忽略，不会误提交到 Git）
- 示例模板：`publish_profiles/*.example.env`（启动时自动忽略）
- 若目录中没有任何已启用的 `*.env` 或 `*.json` 文件，自动回退到主 `.env` 中的单频道 `OUTPUT_CHANNEL_ID`。

## 快速启用 3 个版本

```bash
cp -n publish_profiles/channel_1.example.env publish_profiles/channel_1.env
cp -n publish_profiles/channel_2.example.env publish_profiles/channel_2.env
cp -n publish_profiles/channel_3.example.env publish_profiles/channel_3.env
chmod 600 publish_profiles/channel_*.env
```

分别编辑这 3 个文件，将 Bot 拉进**所有目标频道**并设为管理员（授予**发消息**和**发文件**权限），重启主程序即可生效。

## 字段说明

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `ID` | 文件名去 `.env` | 唯一标识，用于 SQLite 分频道记录与防重复补发 |
| `NAME` | 同 `ID` | 显示名称（用于启动日志核对） |
| `ENABLED` | `true` | `false` 可临时停用该版本 |
| `CHANNEL_IDS` | - | 目标频道列表，多个用英文逗号分隔（支持 `-100...` 数字 ID 或 `@username`） |
| `FILENAME` | 空 | 发送的 TXT 文件名（如 `my_sub.txt`，自动补 `.txt`；留空则按 `FILENAME_PREFIX` 生成如 `nodes_v1.txt`） |
| `FILENAME_PREFIX` | `nodes` | `FILENAME` 留空时使用的文件名前缀（不包含来源频道名或消息 ID） |
| `CAPTION_TITLE` | `✅ 节点预览：（可直接点击复制单个节点导入）` | 顶部加粗标题（留空则不显示标题） |
| `PREVIEW_NODES` | `5` | 预览展示的最多节点条数（范围 `0-10`，受 Telegram 1024 字上限自动适配，`0` 表示不显示预览） |
| `INCLUDE_STATS` | `true` | 是否在预览下方显示简洁节点总数提示行（默认样式不再显示来源频道、来源消息和协议明细） |
| `CAPTION_HEADER` | 空 | 标题下方自定义说明文字（换行写 `\n`） |
| `CAPTION_FOOTER` | 空 | 底部自定义说明文字（换行写 `\n`） |
| `CAPTION_TEMPLATE` | 空 | 可选：完整纯文本模板（非空时覆盖上面几项） |
| `BUTTONS_PER_ROW` | `2` | 每行排几个按钮（默认 2，即 3 行 × 2 列） |
| `TEXT_BTN_SHOW_ALERT` | `true` | 文本按钮默认是否居中弹窗（`false` 为顶部轻提示） |
| `TEXT_BTN_<n>_TEXT` / `_ALERT` | - | 文本弹窗按钮（`ALERT` 最多 200 字，可另设 `_SHOW_ALERT` 单独覆盖） |
| `COPY_BTN_<n>_TEXT` / `_COPY` | - | 可选：一键复制按钮（`COPY` 最多 256 字） |
| `URL_BTN_<n>_TEXT` / `_URL` | - | 链接跳转按钮（仅支持 `http://`、`https://` 或 `tg://`） |

按钮按 **`TEXT_BTN_*` → `COPY_BTN_*` → `URL_BTN_*`** 的顺序（编号从小到大）自动排成多行；留空的槽位自动跳过。即使主 `.env` 设为 `ENABLE_MANUAL_BOT=false`，只要加载了文本按钮，主程序仍会自动开启回调轮询响应弹窗。

## `CAPTION_TEMPLATE` 可用占位符

模板按纯文本安全 HTML 转义后渲染，总长度控制在 1024 字符以内（不会泄露原始订阅 URL）：

- `{profile_id}`、`{profile_name}`
- `{channel_title}`、`{message_link}`
- `{total_urls}`、`{success_urls}`、`{failed_urls}`
- `{raw_node_count}`、`{duplicate_node_count}`、`{final_node_count}`
- `{vmess}`、`{vless}`、`{ss}`、`{ssr}`、`{trojan}`
- `{processed_at}`
