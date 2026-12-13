# Cloudflare API 速查

`scripts/cf.py` 已经把下列接口封装成子命令；本文件用于查参数、查权限、查错误码，以及需要绕开封装时直接调 API。

## 凭据与权限

| 方式 | 请求头 | 适用 |
| --- | --- | --- |
| API Token（推荐） | `Authorization: Bearer <token>` | 可精确限定账号、域名与权限，可随时吊销 |
| Global API Key（旧版） | `X-Auth-Email` + `X-Auth-Key` | 拥有账号全部权限，仅在无 token 时兜底 |

Token 在 Dashboard → My Profile → API Tokens 创建。按任务勾选权限：

| 权限（API 名称） | 用途 |
| --- | --- |
| Zone → Zone → Read | `zones list/get`、按域名解析 zone id |
| Zone → DNS → Edit | DNS 记录增删改、导入、批量 |
| Zone → Cache Purge → Purge | `purge` |
| Account → Cloudflare Tunnel → Edit | 隧道创建/删除/token/配置 |
| Account → Workers Scripts → Edit | Worker 上传与删除 |
| Zone → Workers Routes → Edit | 路由绑定 |
| Account → Workers KV Storage → Edit | KV 读写 |
| Account → Workers R2 Storage → Edit | R2 桶与对象 |
| Account → Account Settings → Read | 列出账号（多账号时必须） |

资源范围（Zone Resources / Account Resources）要包含目标域名与账号，否则会返回 `9109`。

## 通用约定

- 根地址：`https://api.cloudflare.com/client/v4`，可用 `CLOUDFLARE_API_BASE` 指向代理或测试服务。
- 响应包：`{"success": bool, "errors": [], "messages": [], "result": ..., "result_info": {...}}`。
- 分页：`page`、`per_page`（最大 100），`result_info.total_pages` 判断是否还有下一页。`cf.py` 的 `list` 默认翻完所有页。
- 限流：约 1200 请求 / 5 分钟 / 用户，超限返回 `429` 并带 `Retry-After`；`cf.py` 对 429/5xx 自动退避重试 2 次。
- id 与名称：zone、account、tunnel 的 id 都是 32 位十六进制；`cf.py` 允许直接传域名/账号名，自动换成 id。

## 端点对照

| 能力 | 方法与路径 |
| --- | --- |
| 校验 token | `GET /user/tokens/verify` |
| 列账号 | `GET /accounts?per_page=50` |
| 列域名 | `GET /zones?name=<域名>` |
| 域名详情 | `GET /zones/{zone_id}` |
| 列 DNS | `GET /zones/{zone_id}/dns_records?type=&name=` |
| 增 DNS | `POST /zones/{zone_id}/dns_records` |
| 改 DNS | `PATCH /zones/{zone_id}/dns_records/{id}` |
| 删 DNS | `DELETE /zones/{zone_id}/dns_records/{id}` |
| 导出 BIND | `GET /zones/{zone_id}/dns_records/export` |
| 导入 BIND | `POST /zones/{zone_id}/dns_records/import`（multipart，字段 `file`） |
| 批量 DNS | `POST /zones/{zone_id}/dns_records/batch` |
| 清缓存 | `POST /zones/{zone_id}/purge_cache` |
| 列隧道 | `GET /accounts/{account_id}/cfd_tunnel?is_deleted=false` |
| 建隧道 | `POST /accounts/{account_id}/cfd_tunnel` |
| 删隧道 | `DELETE /accounts/{account_id}/cfd_tunnel/{tunnel_id}` |
| 隧道 token | `GET /accounts/{account_id}/cfd_tunnel/{tunnel_id}/token` |
| 隧道配置 | `GET/PUT /accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations` |
| KV namespace | `GET/POST /accounts/{account_id}/storage/kv/namespaces` |
| KV 键列表 | `GET /accounts/{account_id}/storage/kv/namespaces/{ns}/keys?prefix=` |
| KV 值 | `GET/PUT/DELETE .../values/{key}` |
| R2 桶 | `GET/POST /accounts/{account_id}/r2/buckets` |
| R2 对象 | `GET/PUT/DELETE /accounts/{account_id}/r2/buckets/{bucket}/objects/{key}` |
| Worker 脚本 | `GET/PUT/DELETE /accounts/{account_id}/workers/scripts/{name}` |
| Worker 路由 | `GET/POST /zones/{zone_id}/workers/routes` |

## DNS 批量计划

`cf.py dns apply --zone example.com --file plan.json` 对应 batch 接口，一次调用完成多种变更：

```json
{
  "posts": [
    {"type": "A", "name": "api.example.com", "content": "203.0.113.10", "proxied": true, "ttl": 1},
    {"type": "TXT", "name": "_verify.example.com", "content": "token=abc", "ttl": 300}
  ],
  "patches": [
    {"id": "记录id", "content": "203.0.113.11"}
  ],
  "puts": [
    {"id": "记录id", "type": "CNAME", "name": "www.example.com", "content": "example.com", "proxied": true}
  ],
  "deletes": [
    {"id": "记录id"}
  ]
}
```

约束：`posts` 不含 id；`patches`/`puts`/`deletes` 必须带 id；单次最多 1000 条操作。批量前先 `dns export` 备份。

## 错误码

| code | 含义 | 处理 |
| --- | --- | --- |
| 1000 | 请求参数不合法 | 核对字段名与取值，尤其是 `type`/`content` 组合 |
| 1001 | 缺少 Authorization | 没有读到凭据，先 `cf.py auth status` |
| 1004 | DNS 记录校验失败 | A 记录值必须是 IPv4；CNAME 不能与 A/AAAA 同名；TXT 需加引号 |
| 7003 | 路由不存在 | account/zone id 写错，或资源不属于该账号 |
| 81044 | 记录已存在 | 同名同类型已存在，改用 `dns update` |
| 81045 | 记录数超限 | 免费套餐 200 条上限，先清理无用记录 |
| 9109 | 无权访问 | token 缺 scope，或资源不在授权范围内 |
| 10000 | 认证失败 | token 无效/吊销，重新签发 |
| 429 | 触发限流 | 等待 `Retry-After` 秒；批量操作加间隔 |

## 直接调 API

封装没覆盖的接口用 `raw`，不必改脚本：

```bash
python3 scripts/cf.py raw GET "/zones?per_page=5" --json
python3 scripts/cf.py raw PUT /zones/<zone_id>/settings/always_use_https --data '{"value":"on"}'
python3 scripts/cf.py raw POST /accounts/<account_id>/workers/subdomain --data '{"subdomain":"demo"}'
```

等价的 curl（排查网络/代理问题时用）：

```bash
curl -sS https://api.cloudflare.com/client/v4/zones?name=example.com \
  -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" | jq '.result[].id'
```

`--data` 支持 `@file.json` 从文件读请求体；`--file` 用于二进制请求体；`--raw-output` 直接输出原始字节（下载、导出场景）。

## 已知边界

- R2 对象 REST 接口仍属 beta，大文件、分片、预签名 URL 走 S3 兼容 API 更稳。
- Workers 的 bindings、secret、cron、多模块打包不在 `cf.py` 覆盖范围，用 wrangler（见 `workers-kv-r2.md`）。
- 隧道 connector 必须跑在能访问本地服务的那台机器上；`cf.py` 只负责云端资源，不负责进程守护。
