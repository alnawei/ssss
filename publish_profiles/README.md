# 多版本分频道发布配置说明

本目录用于把**同一份提炼后的 TXT 节点列表**分别发布到多个独立频道（例如 3 个频道），每个版本拥有独立文件，互不干扰、不易搞混。

- 真实配置文件：`publish_profiles/*.json`（已被 `.gitignore` 忽略，不会误提交到 Git）
- 示例模板：`publish_profiles/*.example.json`（启动时自动忽略，不会被当成正式配置加载）
- 如果本目录不存在任何非示例 `.json` 文件，程序会自动回退到 `.env` 中的单频道 `OUTPUT_CHANNEL_ID`。

## 快速启用 3 个版本

```bash
cp -n publish_profiles/channel_1.example.json publish_profiles/channel_1.json
cp -n publish_profiles/channel_2.example.json publish_profiles/channel_2.json
cp -n publish_profiles/channel_3.example.json publish_profiles/channel_3.json
chmod 600 publish_profiles/channel_*.json
```

然后分别编辑这 3 个文件，填入各自的：
1. `channel_id`：目标频道 ID（如 `-1001234567890`）或 `@username`（**注意把你的 Bot 拉进这 3 个频道并设为管理员，授予发消息与发文件权限**）。
2. `caption_title` / `caption_header` / `caption_footer`：该版本的独立标题、顶部说明与底部说明（纯文本，发送时自动做 HTML 安全转义）。
3. `buttons`：Telegram 消息底部的内联跳转按钮。

## 字段说明

| 字段 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `id` | 否 | 文件名去 `.json` | 唯一标识，用于 SQLite 分频道记录与防重复补发 |
| `name` | 否 | 同 `id` | 便于运维核对的显示名称 |
| `enabled` | 否 | `true` | 设为 `false` 可临时停用该版本 |
| `channel_id` | 启用时必填 | - | 目标频道数字 ID（`-100...`）或 `@username` |
| `filename_prefix` | 否 | `nodes` | 发送的 TXT 文件名前缀（如 `nodes_v1_频道_消息ID.txt`） |
| `caption_title` | 否 | `「自动订阅更新」` | Caption 加粗标题 |
| `include_stats` | 否 | `true` | 是否附带来源、订阅数、节点数与协议统计 |
| `caption_header` | 否 | `""` | 标题下方的自定义说明文案 |
| `caption_footer` | 否 | `""` | 统计信息下方的自定义底部文案 |
| `caption_template` | 否 | `""` | 可选：完全自定义整段纯文本模板（非空时覆盖 title/header/stats/footer） |
| `buttons` | 否 | `[]` | 底部跳转按钮列表（支持二维数组控制同行多按钮，或一维数组每行一个按钮） |

### 按钮写法

- **二维数组**（推荐，自由控制一行几个按钮）：
  ```json
  "buttons": [
    [
      { "text": "按钮1", "url": "https://t.me/channel_1" },
      { "text": "按钮2", "url": "https://example.com" }
    ],
    [
      { "text": "第二行按钮", "url": "https://t.me/admin_1" }
    ]
  ]
  ```
- **一维数组**（每个按钮独占一行）：
  ```json
  "buttons": [
    { "text": "按钮1", "url": "https://t.me/channel_1" },
    { "text": "按钮2", "url": "https://example.com" }
  ]
  ```
- 按钮 `url` 仅允许 `http://`、`https://` 或 `tg://`。

### `caption_template` 可用占位符（可选）

模板按纯文本安全转义后渲染，所有占位符自动做 HTML 转义且最终总长度严格控制在 Telegram 1024 字符以内（不会泄露原始订阅 URL）：

- `{profile_id}`、`{profile_name}`
- `{channel_title}`、`{message_link}`
- `{total_urls}`、`{success_urls}`、`{failed_urls}`
- `{raw_node_count}`、`{duplicate_node_count}`、`{final_node_count}`
- `{vmess}`、`{vless}`、`{ss}`、`{ssr}`、`{trojan}`
- `{processed_at}`
