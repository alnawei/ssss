---
description: Repository conventions for user-editable configuration files and templates in ssss.
---

# 项目配置与模板编写规范

凡是本仓库中需要用户手动填写或设置的文件（如 `.env.example`、`publish_profiles/*.example.env` 及后续新增配置模板），必须遵守以下规范：

1. **优先扁平 `.env` 格式**：自定义配置优先采用扁平 `KEY=VALUE` 结构，避免繁杂的嵌套 JSON 和冗余的 `"_说明"` 字段。
2. **统一分区标题**：按功能分组，使用 `# ==================== 分区标题 ====================` 分隔。
3. **逐项中文作用注释**：每个配置项正上方用简洁中文说明作用、格式/取值范围、是否必填（`[必填]` / `[可选]`）及默认值；禁止在 `KEY=VALUE` 同一行末尾追加行内 `#` 注释。
4. **安全与模板规范**：模板顶部注明复制后的实际文件名与 `.gitignore` 状态；密钥/Token 等敏感项留空 `KEY=`，禁止写入真实凭据；真实配置文件必须加入 `.gitignore`。
