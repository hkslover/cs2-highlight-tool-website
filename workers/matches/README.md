# Matches API

地址：`https://cs2.snowblog.xyz/matches`。比赛档案保存到 D1 `cs2-matches`，每场一行，历史持续累积。

| 请求 | 行为 |
| --- | --- |
| `GET /matches` | 公开读取，按比赛时间倒序，默认第 1 页、每页 20 条 |
| `POST /matches` | 验证密钥后追加新比赛；已有 `match_id` 一律忽略，不覆盖、不删除 |
| `POST /matches/exists` | 验证密钥后批量判断哪些比赛 ID 已同步 |
| `POST /matches/demo-links` | 验证密钥后只补齐已有比赛的空 demo_link；不覆盖已有链接或其他字段 |
| `HEAD /matches` | 与 GET 相同的状态、响应头，没有响应体 |
| `OPTIONS` | CORS 预检，允许 Authorization 和 Content-Type |

地址支持末尾 `/`。比赛接口允许跨域读取及携带密钥的 POST。密钥为 Cloudflare 中的 `MATCHES_WRITE_TOKEN` Secret，本机 `.env.matches.local` 被 Git 忽略；不要把它写入源码、前端或 URL。

## 追加比赛

接受数组，或旧格式 `{"matches":[...]}`。每场必须有正整数 `match_id`；数字字符串会规范为整数。保留其他原始字段，例如队伍、比分、赛事、详情 URL、demo_link、fetched_at、updated_at。

```sh
source .env.matches.local
curl --fail-with-body https://cs2.snowblog.xyz/matches \
  -H "Authorization: Bearer $MATCHES_WRITE_TOKEN" \
  -H 'Content-Type: application/json' \
  --data-binary @new-matches.json
```

写入返回：

```json
{"ok":true,"inserted":2,"skipped":3,"total":206,"updatedAt":"2026-12-04T18:00:00.000Z","bytes":1234}
```

`inserted` 是新增数，`skipped` 包含数据库中已有及同一批次重复的 ID。空数组不会清库。旧脚本发送完整快照也兼容：只插入尚未存在的比赛，快照中省略的历史比赛不会被删除。即使重试，旧行也不会改变；无新增时不会推进 updatedAt。

POST 最大 1 MiB、每批最多 1000 场，要求 JSON Content-Type。日期或记录无效时整批返回 400；D1 批处理发生错误时整批回滚，返回 503。未提供正确密钥返回 401。不再支持把任意标量或不含比赛列表的 JSON 当作存储快照。

## 抓取端增量同步

采集范围现限定为 HLTV results 顶部的 Featured 区块，不同步普通 results 表格。脚本见 [fetch_hltv.py](../../scripts/hltv/fetch_hltv.py)。比赛时间和 demo_link 从比赛详情页获取，详情时间未知时留队重试；每轮提取 Featured 比赛 ID 后分批查询：

```sh
curl --fail-with-body https://cs2.snowblog.xyz/matches/exists \
  -H "Authorization: Bearer $MATCHES_WRITE_TOKEN" \
  -H 'Content-Type: application/json' \
  --data '{"match_ids":[2401068,2401067,9999999]}'
```

```json
{"existing":[2401068,2401067],"missing":[9999999]}
```

每次最多检查 100 个 ID，重复 ID 自动合并；空列表返回两个空数组。旧请求的响应格式保持不变。设置 `include_demo_status: true` 时额外返回 `missing_demo`，表示已有比赛中链接不存在、为 null 或空白字符串的 ID，例如：

```json
{"existing":[2400778,2400779],"missing":[],"missing_demo":[2400779]}
```

采集器对 missing 抓详情并追加；对 missing_demo 重新抓详情并补链接；已有且链接完整的比赛跳过。20 仅为 API 默认每页条数，不限制同步数量或历史总量。

新比赛详情未成功或时间未知时不提交占位记录。有真实比赛时间但尚无 demo 的记录可先入库，之后持续补抓。普通追加接口仍忽略重复 ID；只有下面的专用接口允许补齐空链接。

## 补齐 demo 链接

```json
{"matches":[{"match_id":2400779,"demo_link":"https://www.hltv.org/download/demo/114428"}]}
```

提交到 `POST /matches/demo-links`，要求与追加接口相同的 Bearer token 和 JSON Content-Type，每批最多 100 条、总请求不超过 1 MiB。每条只允许 match_id 和 demo_link；链接必须为 HTTPS HLTV `/download/demo/<id>` 地址。

```json
{"ok":true,"filled":1,"skipped":0,"complete":[2400779],"total":16,"updatedAt":"2026-12-05T04:00:00.000Z"}
```

仅更新目标记录为空的 demo_link，不新增缺失比赛，不覆盖已有链接，不改变其他 payload 字段、比赛时间排序键或 ingested_at。filled 为实际补齐数量；skipped 包含已有链接、重复项和不存在的比赛。complete 返回本批中已存在且链接完整的 ID，供采集端确认队列完成状态。无实际变化时不会推进 updatedAt。整批更新、全局更新时间与确认查询在同一个 D1 事务内执行。

## 时间排序与分页

- `page` 或 `pages`：默认 1，正整数、安全整数范围内。
- `size`：默认 20，1 至 100。
- 非法数字、重复参数、冲突的 page/pages 返回 400，且不会访问 D1。

```text
GET /matches?pages=2&size=20
```

```json
{"data":[],"page":2,"size":20,"total":204,"totalPages":11,"hasNext":true}
```

示例省略了 data 内的实际记录。超过末页返回空 data；空数据库返回 200、total=0、totalPages=0。

排序优先使用 `match_time`，要求带时区的 ISO 时间戳；统一换算为 UTC 时间排序。仅有 `match_date`（有效 YYYY-MM-DD）时，内部排序键取当天 UTC 00:00；这不表示已知开赛时间，原始 match_time 仍为空。日期也未知的历史记录排在末尾。同一排序键下按 match_id 倒序稳定排序。fetched_at、updated_at 不作为比赛时间。

响应保留 `X-Matches-Updated-At`，表示档案最后新增或补齐链接的时间；使用 `Cache-Control: no-store` 避免额外 HTTP 缓存。

## D1 存储与迁移

`migrations/0001_matches.sql` 定义：

- matches：match_id 主键、sort_time 排序键、payload 原始记录 JSON、ingested_at 入库时间。
- idx_matches_time：时间和 ID 的复合索引。
- match_stats：插入、删除触发器维护总条数；新增及补齐链接会推进档案更新时间，分页无需每次扫描全表计数。

`INSERT ... ON CONFLICT(match_id) DO NOTHING RETURNING match_id` 保证只新增。批量写入和分页读取分别通过一次 D1 batch 完成。查询只提取当前页，不再读取、解析整个历史 JSON；较深页码的 OFFSET 仍会增加扫描量。

切换为仅 Featured 采集时，按用户要求已备份并删除 D1 原有的 204 场历史比赛、重置 match_stats，同时删除旧 `CS2_MATCHES_KV` 的 matches key。KV namespace/binding 保留，但运行时不读写 KV；D1 出错返回 503。

`migrate.mjs` 是先前从 KV 导入 D1 的一次性历史迁移工具，已不属于当前采集流程；旧 KV key 已删除，不应重新导入旧快照。正常部署不会运行该工具。

## 部署

运行参数、D1/KV 绑定见 deployment.json。Worker 仍为独立的 cs2-matches-api，路由 cs2.snowblog.xyz/matches*。首页由原静态资源 Worker 提供，不会经过这个 API。

GitHub 仓库 hkslover/cs2-highlight-tool-website 的 main 分支已连接 Workers Builds，监听 workers/matches/*，根目录 /workers/matches，构建命令 `node --test index.test.js`，部署命令 `node deploy.mjs`。测试使用 Node 内置 SQLite，需要 Node 22.13+，不安装第三方测试依赖。

```sh
npm run test:matches
# 先配置具有 Workers Scripts 编辑和此域名 Workers Routes 编辑权限的 CLOUDFLARE_API_TOKEN
npm run deploy:matches
```

部署上传 index.js 和 storage.js，默认保留线上 Secret。仅显式提供 MATCHES_WRITE_TOKEN 环境变量时才轮换密钥；脚本不会自动加载 .env.matches.local，也不会自动执行 SQL 迁移。
