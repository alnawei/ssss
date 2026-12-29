# Cloudflare Worker 订阅安全中转服务部署说明

本目录替代仓库根目录原先存在语法错误且硬编码密钥的旧 `Cloudflare Worker` 文件，提供安全、受控的 `POST` 中转接口。

## 接口规范

- 方法：仅允许 `POST`（其余方法返回 `405`）
- 请求头：`Authorization: Bearer <WORKER_TOKEN>`
- 请求体：`{"url": "https://订阅域名/路径"}`
- 成功响应：`200 text/plain; charset=utf-8`（原始订阅正文，不记录完整订阅 URL，不向源站转发鉴权头）
- 错误响应：JSON `{"error": "...", "message": "..."}`（上游异常额外包含 `upstream_status`）

## 部署步骤

1. 进入目录并安装 Wrangler（或使用 `npx wrangler`）：
   ```bash
   cd cloudflare-worker
   npx wrangler login
   ```
2. 编辑 `wrangler.toml`，将 `ALLOWED_DOMAINS` 设为允许代理的订阅域名（逗号分隔，例如 `sub.example.com,.provider.net`）。
   - **安全说明**：由于仅靠 URL 字符串检查无法彻底防止域名 DNS 重绑定解析到内网地址，默认设置 `REQUIRE_DOMAIN_WHITELIST = "true"`，拒绝未配置白名单或不在白名单中的目标域名。请不要随意关闭该限制将 Worker 变成开放代理。
3. 设置密钥 Secret（值须与 Python 项目 `.env` 中的 `CF_WORKER_SECRET` 一致）：
   ```bash
   npx wrangler secret put WORKER_TOKEN
   ```
4. 部署 Worker：
   ```bash
   npx wrangler deploy
   ```
5. 将部署后获得的 HTTPS 地址填入 Python `.env` 的 `CF_WORKER_URL`（示例：`https://ssss-subscription-proxy.<你的子域>.workers.dev`）。

## 运行自动化测试

在仓库根目录执行（需 Node.js 18+，推荐 Node.js 22）：
```bash
node --test cloudflare-worker/test/worker.test.mjs
```
