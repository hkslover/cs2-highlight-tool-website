# Matches API

地址：`https://cs2.snowblog.xyz/matches`（也接受末尾 `/` 和查询参数）。

| 请求 | 行为 |
| --- | --- |
| `GET` | 公开读取上次提交的 JSON，响应体就是原 JSON |
| `POST` | 验证 Bearer 密钥后，用本次 JSON 完整覆盖上一份数据 |
| `HEAD` | 读取状态及响应头，不返回响应体 |
| `OPTIONS` | CORS 预检，允许 `Authorization`、`Content-Type` |

POST 支持任意合法 JSON，最大 1 MiB（按 UTF-8 字节计），要求 `Content-Type: application/json` 或 `application/*+json`。写入成功返回 `{ "ok": true, "updatedAt": "...", "bytes": 123 }`；未提供正确密钥返回 401；非法 JSON 返回 400；体积超限返回 413。首次提交前 GET 返回 404 / `{"error":"no_data"}`。

当前线上部署已通过读写验证，并初始化为 `{"matches":[]}`，可以直接提交你的真实数据进行替换。

数据没有自动过期时间。GET 返回 `X-Matches-Updated-At` 响应头。响应使用 `Cache-Control: no-store`，避免额外的浏览器和 CDN 缓存；KV 自身仍是最终一致的，跨节点更新可能延迟约 60 秒或更久。POST 的成功响应表示 KV 写入已完成，不保证所有节点立即读到新值。

## 调用

项目根目录的 `.env.matches.local` 保存生产写入密钥（已被 `.gitignore` 排除）。密钥在 Cloudflare 中保存为 `MATCHES_WRITE_TOKEN` Secret；不要写进前端、仓库或 URL。

在项目根目录执行，`matches.json` 是你准备上传的 JSON 文件：

```sh
source .env.matches.local
curl --fail-with-body https://cs2.snowblog.xyz/matches \
  -H "Authorization: Bearer $MATCHES_WRITE_TOKEN" \
  -H 'Content-Type: application/json' \
  --data-binary @matches.json

curl --fail-with-body https://cs2.snowblog.xyz/matches
```

GET 公开，POST 只有持有密钥才能更新；已允许跨域读取和携带密钥的跨域 POST。

## 部署与费用

API 是独立的 `cs2-matches-api` Worker，绑定 `CS2_MATCHES_KV`，KV key 为 `matches`。部署参数见 `deployment.json`，代码见 `index.js`。

域名的 Worker Route 为 `cs2.snowblog.xyz/matches*`，以支持查询参数；代码严格只接受 `/matches` 与 `/matches/`，类似 `/matches-other` 或 `/matches/nested` 的地址返回 404。这个前缀范围内的请求（含失败请求、OPTIONS）会调用 API Worker。

首页继续由原 `cs2-highlight-tool-website` Worker 的静态资源托管，并保留原 Git 自动部署。API 独立运行，首页及 JS/CSS/图片/视频请求不会经过 API Worker；API 请求计入 Workers 额度，KV 读写另外计入 KV 额度。若首页将来主动调用 API，该调用会单独计数。

### GitHub 自动部署

API 已连接同一个 GitHub 仓库 `hkslover/cs2-highlight-tool-website` 的 `main` 分支，由 Cloudflare Workers Builds 监听推送。修改 `workers/matches/` 下的文件并推送到 `main` 后，自动执行：

当前自动部署配置已建立；首次 Git 构建待这些本地文件提交、推送后验证。之前的线上版本为直接通过 Cloudflare API 发布。

| 设置 | 值 |
| --- | --- |
| 根目录 | `/workers/matches` |
| 构建命令 | `node --test index.test.js` |
| 部署命令 | `node deploy.mjs` |
| 监听路径 | `workers/matches/*` |

构建使用 Cloudflare 中已有的构建 API Token；生产写入密钥保留在 Worker 的 Secret 中，不提交到 GitHub，也不放入构建变量。

### 手动部署

修改代码后运行：

```sh
npm run test:matches
# 先通过你的凭据管理方式设置 CLOUDFLARE_API_TOKEN，然后：
npm run deploy:matches
```

部署脚本需要 Cloudflare API Token，权限包括账户的 Workers Scripts 编辑（包含读取 Worker）以及此域名的 Workers Routes 编辑。脚本通过 Cloudflare REST API 发布，默认保留线上写入密钥；仅当环境中提供 `MATCHES_WRITE_TOKEN` 时才设置/轮换该密钥。脚本不会把 `.env.matches.local` 自动加载为部署凭据。

本地检查使用 Node 内置测试运行器和内存 KV 替身；线上部署后还需验证 Cloudflare 中真实 KV 的读写。
