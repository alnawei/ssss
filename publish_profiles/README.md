# 多版本分频道发布配置说明

本目录用于把**同一份提炼后的 TXT 节点列表**分别发布到多个版本（例如 3 个版本），每个版本拥有独立 JSON 文件，且**单个版本支持同时发送到多个频道（如 2 个频道）**和**自定义 6 个底部按钮（4 个文本按钮 + 2 个链接按钮）**。

- 真实配置文件：`publish_profiles/*.json`（已被 `.gitignore` 忽略，不会误提交到 Git）
- 示例模板：`publish_profiles/*.example.json`（启动时自动忽略，不会被当成正式配置加载）
- 如果本目录不存在任何非示例 `.json` 文件，程序会自动回退到 `.env` 中的单频道 `OUTPUT_CHANNEL_ID`。
- 程序已内置注释容错：模板使用标准 JSON 的 `_说明` / `_字段说明` 中文注释键（在 GitHub/编辑器中无语法报错），同时也兼容手动写入 `//` 或 `/* */` 注释。

## 快速启用 3 个版本

```bash
cp -n publish_profiles/channel_1.example.json publish_profiles/channel_1.json
cp -n publish_profiles/channel_2.example.json publish_profiles/channel_2.json
cp -n publish_profiles/channel_3.example.json publish_profiles/channel_3.json
chmod 600 publish_profiles/channel_*.json
```

然后分别编辑这 3 个文件，将你的 Bot 拉进**所有目标频道**并设为管理员（授予**发消息**和**发文件**权限）。

## 字段说明

| 字段 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `id` | 否 | 文件名去 `.json` | 唯一标识，用于 SQLite 分频道记录与防重复补发 |
| `name` | 否 | 同 `id` | 便于启动日志核对的显示名称 |
| `enabled` | 否 | `true` | 设为 `false` 可临时停用该版本 |
| `channel_ids` | 与 `channel_id` 二选一 | `[]` | 目标频道列表（可填 2 个及以上，支持 `-100...` 数字 ID 或 `@username`） |
| `channel_id` | 兼容旧单频道 | - | 旧版单频道字段（与 `channel_ids` 同时填写时会自动合并去重） |
| `filename_prefix` | 否 | `nodes` | 发送的 TXT 文件名前缀（如 `nodes_v1_频道_消息ID.txt`） |
| `caption_title` | 否 | `「自动订阅更新」` | Caption 顶部加粗标题 |
| `include_stats` | 否 | `true` | 是否附带来源、订阅数、节点数与协议统计 |
| `caption_header` | 否 | `""` | 标题下方的自定义说明文案（纯文本） |
| `caption_footer` | 否 | `""` | 统计信息下方的自定义底部文案（纯文本） |
| `caption_template` | 否 | `""` | 可选：完全自定义整段纯文本模板（非空时覆盖 title/header/stats/footer） |
| `buttons` | 否 | `[]` | 底部按钮列表（支持二维数组控制行列布局，或一维数组每行一个按钮） |

## 3 种底部按钮类型

1. **`text`（文本弹窗按钮，模板前 4 个）**：用户点击后 Bot 弹出提示文字。
   ```json
   {
     "type": "text",
     "text": "文本按钮 1",
     "alert_text": "点击后弹出的提示文字（最多 200 字）",
     "show_alert": true
   }
   ```
   - `show_alert: true` 为居中弹窗（需要用户点“确定”）；设为 `false` 则为屏幕顶部轻提示。
   - 即使 `.env` 中 `ENABLE_MANUAL_BOT=false`，只要加载了文本按钮，主程序仍会自动开启回调轮询，保证频道里的文本按钮可正常响应。

2. **`copy`（一键复制按钮，可选）**：用户点击后直接把指定文本复制到剪贴板。
   ```json
   {
     "type": "copy",
     "text": "复制口令",
     "copy_text": "要复制的内容（最多 256 字）"
   }
   ```

3. **`url`（链接跳转按钮，模板后 2 个）**：用户点击后跳转到指定网址（仅允许 `http://`、`https://` 或 `tg://`）。
   ```json
   {
     "type": "url",
     "text": "链接按钮 1",
     "url": "https://t.me/your_channel_1"
   }
   ```

> 提示：若省略 `"type"`，程序会自动按字段推断（含 `url` 视为链接按钮，含 `copy_text` 视为复制按钮，否则视为文本弹窗按钮）。

## `caption_template` 可用占位符（可选）

模板按纯文本安全转义后渲染，所有占位符自动做 HTML 转义且最终总长度严格控制在 Telegram 1024 字符以内（不会泄露原始订阅 URL）：

- `{profile_id}`、`{profile_name}`
- `{channel_title}`、`{message_link}`
- `{total_urls}`、`{success_urls}`、`{failed_urls}`
- `{raw_node_count}`、`{duplicate_node_count}`、`{final_node_count}`
- `{vmess}`、`{vless}`、`{ss}`、`{ssr}`、`{trojan}`
- `{processed_at}`
