---
name: cloudflare-remote
display_name: "Cloudflare 远程管理"
description: 通过 API Token 远程管理 Cloudflare：查询域名（zone）、DNS 记录增删改查与批量导入导出、清理缓存、创建 Cloudflare Tunnel 并绑定域名实现内网穿透、上传部署 Workers 脚本与路由、读写 Workers KV、管理 R2 桶与对象。当用户提到 Cloudflare、CF、Cloudflare Tunnel、cloudflared、内网穿透、域名解析、DNS 记录、A/CNAME/MX/TXT、橙云代理、清缓存、Workers、边缘函数、KV、R2、zone 接入时使用。
---

# Cloudflare 远程管理

用一个无依赖 CLI 完成 Cloudflare 账号下的日常远程运维。所有写操作先预览、再执行、后复述。

## 前置检查

每次开始先确认凭据与目标，不要凭猜测填域名或账号：

```bash
python3 scripts/cf.py auth status        # 凭据来源、默认账号、API 地址（不联网）
python3 scripts/cf.py verify --json      # token 是否有效
python3 scripts/cf.py zones list --json  # 能看到哪些域名、zone id
```

凭据按以下顺序读取，前两者二选一即可：

| 来源 | 设置方式 |
| --- | --- |
| 环境变量（推荐） | `export CLOUDFLARE_API_TOKEN=<token>` |
| 环境变量（旧版全局密钥） | `export CLOUDFLARE_EMAIL=<邮箱>` + `export CLOUDFLARE_API_KEY=<key>` |
| 配置文件 | `~/.config/cloudflare-remote/credentials.json`，内容 `{"api_token":"...","account_id":"..."}`，权限设 600 |

默认账号用 `CLOUDFLARE_ACCOUNT_ID` 或 `--account` 指定；只有一个账号时可省略。token 需要的权限清单见 `references/api-reference.md`。

## 任务路由

| 用户需求 | 命令起点 |
| --- | --- |
| 看域名、找 zone id | `zones list --json` / `zones get --zone <域名>` |
| 查/加/改/删解析 | `dns list` / `dns add` / `dns update` / `dns delete` |
| 批量迁移解析 | `dns export` 备份 → `dns apply --file plan.json` |
| 清缓存、刷新 CDN | `purge --zone <域名> --everything` 或 `--file <URL>` |
| 内网服务暴露到公网 | `tunnel create` → `tunnel route` → `tunnel token` |
| 部署边缘函数 | `workers deploy --file worker.js` → `workers route-add` |
| 读写配置/会话 | `kv namespaces` / `kv put` / `kv get` |
| 对象存储 | `r2 list` / `r2 put` / `r2 get` |
| 封装未覆盖的接口 | `raw <METHOD> <PATH> --data '{...}'` |

脚本默认输出人类可读表格；需要解析、串联、判断时一律加 `--json`，它返回 `{"result": ...}`。

## DNS 记录

```bash
# 查
python3 scripts/cf.py dns list --zone example.com --type A --json
python3 scripts/cf.py dns get --zone example.com --id <record_id> --json

# 增（A/AAAA/CNAME 可加 --proxied 走橙云，TXT/MX 不支持）
python3 scripts/cf.py dns add --zone example.com --type A \
  --name api.example.com --content 203.0.113.10 --proxied --ttl 1

# 改（只传要改的字段）
python3 scripts/cf.py dns update --zone example.com --id <record_id> --content 203.0.113.11

# 删（必须 --yes；先跑一次不带 --yes 或加 --dry-run 看目标）
python3 scripts/cf.py dns delete --zone example.com --id <record_id> --yes
```

规则：

- `--name` 写完整域名最稳妥（`api.example.com`），只写 `api` 时 Cloudflare 会补当前 zone。
- `--ttl 1` 表示自动；开代理后 TTL 由边缘决定，显示值无实际意义。
- CNAME 不能与同名 A/AAAA 共存，冲突返回 `81044` 或 `1004`，先删旧记录。
- 批量变更先 `dns export --zone <域名> --file backup.txt`，再用 `dns apply`；计划格式见 `references/api-reference.md`。
- 导入 BIND 文件会与现有记录合并，不会自动删除多余记录。

## 缓存

```bash
python3 scripts/cf.py purge --zone example.com --everything
python3 scripts/cf.py purge --zone example.com --file https://example.com/app.js --file https://example.com/app.css
python3 scripts/cf.py purge --zone example.com --tag release-2026-12
```

`--everything` 会清空整站缓存，命中率短时归零，先确认用户接受；能定位 URL 就只清 URL。

## Cloudflare Tunnel

远程管理模式的完整链路（connector 部署与 systemd 配置见 `references/tunnel.md`）：

```bash
# 1. 建隧道（返回 id；token 默认不回显）
python3 scripts/cf.py tunnel create --name edge

# 2. 绑定域名，自动建 <id>.cfargotunnel.com 的代理 CNAME
python3 scripts/cf.py tunnel route --id <tunnel_id> --zone example.com --name app.example.com

# 3. 在目标机器取 token 并直接注入环境变量，不要打印到对话里
export TUNNEL_TOKEN=$(python3 scripts/cf.py tunnel token --id <tunnel_id>)
cloudflared tunnel run --token "$TUNNEL_TOKEN"
```

- 下发/查看云端 ingress：`tunnel config --id <id> --action-config get|put --file config.json`。
- 常驻：`sudo cloudflared service install "$TUNNEL_TOKEN"`。
- 隧道 token 等同机器凭据：只放环境变量或 600 权限文件，绝不写进回复、日志、Git。
- `tunnel route` 遇到同名 CNAME 会拒绝，确认要接管再加 `--overwrite`。

## Workers / KV / R2

```bash
# Worker 上传（ES Module 默认；旧格式加 --service-worker）
python3 scripts/cf.py workers deploy --account <账号> --name my-api \
  --file worker.js --compat-date 2025-01-01 --compat-flags nodejs_compat

# KV
python3 scripts/cf.py kv namespaces --account <账号>
python3 scripts/cf.py kv put --account <账号> --namespace <ns_id> --key config:site --value '{"theme":"dark"}'
python3 scripts/cf.py kv get --account <账号> --namespace <ns_id> --key config:site

# R2
python3 scripts/cf.py r2 list --account <账号>
python3 scripts/cf.py r2 put --account <账号> --bucket static-assets --key img/logo.png --file ./logo.png
```

`cf.py` 只传脚本本体，不处理 bindings/secret/cron。需要 `env.KV`、`env.BUCKET`、`wrangler secret` 时用 wrangler 部署，日常读写仍可用本 CLI；示例见 `references/workers-kv-r2.md`。

R2 大文件与分片上传走 S3 兼容 API（`https://<account_id>.r2.cloudflarestorage.com`），不要用 REST 对象接口硬传。

## 任意接口

封装没覆盖的能力直接透传，不要为此改脚本：

```bash
python3 scripts/cf.py raw GET "/zones/<zone_id>/settings/always_use_https" --json
python3 scripts/cf.py raw PATCH /zones/<zone_id>/settings/always_use_https --data '{"value":"on"}'
python3 scripts/cf.py raw POST /accounts/<account_id>/workers/subdomain --data '{"subdomain":"demo"}'
```

`--data` 支持 `@file.json`；下载类响应加 `--raw-output` 重定向到文件。

## 变更纪律

1. 改之前先读：`dns get` / `tunnel config --action-config get` / `kv get`，把当前值记下来。
2. 写之前预览：加 `--dry-run` 打印将发送的 method、URL、body；确认 zone、记录 id、记录名三处无误。
3. 执行后复述：用“变更前 → 变更后”的表格回报，并给出验证命令与结果（`dig`、`curl -I`、`dns list`）。
4. 删除、清空全站缓存、覆盖路由、改生产 CNAME 前必须得到用户明确确认；这些操作脚本都要求 `--yes`。
5. 批量或高风险变更先在测试子域验证，再动主域名。

## 输出与排错

- 成功时只回关键字段：记录 id、类型、名称、值、是否代理；不要把整个 JSON 贴给用户。
- 失败时按错误码给下一步：`9109` 补 token scope，`1004` 修记录内容，`81044` 改用 update，`429` 等 `Retry-After`。
- 网络不通先查代理/出站 443，再确认 `CLOUDFLARE_API_BASE` 没被改错。
- 需要完整错误码表、端点清单、curl 对照时读 `references/api-reference.md`。

## 资源

- `scripts/cf.py`：全部子命令，无第三方依赖，Python 3.9+。
- `scripts/selftest.py`：用本地 mock API 跑 21 项检查，不联网、不需要真实 token；改动脚本后必须跑通。
- `references/api-reference.md`：权限、端点、错误码、批量计划格式。
- `references/tunnel.md`：cloudflared 安装、两种管理模式、systemd/Docker、故障表。
- `references/workers-kv-r2.md`：Worker 形态、wrangler 绑定、KV/R2 限制与示例。
