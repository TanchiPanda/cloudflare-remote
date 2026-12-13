# Workers / KV / R2

`cf.py` 负责脚本上传、KV 读写、R2 对象管理这类“单文件、无绑定”的操作；需要 bindings、secret、定时触发、多模块打包时改用 wrangler，两者可以混用：脚本用 wrangler 管，日常读写用 `cf.py`。

## Worker 两种形态

ES Module（新，推荐）：

```javascript
export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === "/health") return new Response("ok");
    return new Response("hello from edge", {
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },
};
```

Service Worker（旧）：

```javascript
addEventListener("fetch", (event) => {
  event.respondWith(new Response("legacy style"));
});
```

## 部署

```bash
# ES Module（默认）
python3 scripts/cf.py workers deploy --account <账号> --name my-api \
  --file worker.js --compat-date 2025-01-01 --compat-flags nodejs_compat

# 旧格式需显式声明
python3 scripts/cf.py workers deploy --name my-api --file worker.js --service-worker

# 部署并绑定路由
python3 scripts/cf.py workers deploy --name my-api --file worker.js \
  --route "api.example.com/*" --zone example.com

python3 scripts/cf.py workers list
python3 scripts/cf.py workers routes --zone example.com
```

`--route` 会在 zone 上新增 route，命中该 pattern 的请求不再走源站。上线前确认 pattern 不会误伤主站。

## 用 wrangler 管绑定

```toml
# wrangler.toml
name = "my-api"
main = "src/index.js"
compatibility_date = "2025-01-01"
compatibility_flags = ["nodejs_compat"]

[[kv_namespaces]]
binding = "CACHE"
id = "<namespace_id>"

[[r2_buckets]]
binding = "ASSETS"
bucket_name = "static-assets"

[vars]
API_ORIGIN = "https://api.internal"
```

```bash
npx wrangler deploy
npx wrangler secret put API_KEY    # 密钥走 secret，不要写进 vars
npx wrangler tail                  # 实时日志
```

Worker 里通过 `env.CACHE.get(key)`、`env.ASSETS.get(key)` 访问绑定。

## KV

```bash
python3 scripts/cf.py kv namespaces --account <账号>
python3 scripts/cf.py kv create --account <账号> --title CACHE

python3 scripts/cf.py kv put --account <账号> --namespace <ns_id> \
  --key "config:site" --value '{"theme":"dark"}'
python3 scripts/cf.py kv put --account <账号> --namespace <ns_id> \
  --key "blob" --file ./payload.json --ttl 3600

python3 scripts/cf.py kv keys --account <账号> --namespace <ns_id> --prefix "config:"
python3 scripts/cf.py kv get --account <账号> --namespace <ns_id> --key "config:site"
python3 scripts/cf.py kv rm --account <账号> --namespace <ns_id> --key "config:site" --yes
```

限制与语义：

- key ≤ 512 字节，value ≤ 25 MiB，namespace 内 key 数无硬上限。
- 写入是最终一致，全球生效通常几秒到 60 秒，不要当强一致数据库用。
- 读取按“离用户最近的边缘”计费，适合配置、开关、会话、缓存片段。
- 需要原子计数、事务、SQL 查询用 Durable Objects 或 D1。

## R2

```bash
python3 scripts/cf.py r2 list --account <账号>
python3 scripts/cf.py r2 create --account <账号> --name static-assets --location apac
python3 scripts/cf.py r2 ls --account <账号> --bucket static-assets --prefix img/

python3 scripts/cf.py r2 put --account <账号> --bucket static-assets \
  --key img/logo.png --file ./logo.png --content-type image/png
python3 scripts/cf.py r2 get --account <账号> --bucket static-assets \
  --key img/logo.png --file ./download.png
python3 scripts/cf.py r2 rm --account <账号> --bucket static-assets --key img/logo.png --yes
```

- 桶名 3–63 字符，小写字母/数字/连字符，账号内唯一。
- REST 对象接口是 beta；大文件、分片上传、预签名 URL 用 S3 兼容 API：

```bash
aws s3 cp ./big.iso s3://static-assets/big.iso \
  --endpoint-url https://<account_id>.r2.cloudflarestorage.com
```

- 出网流量不计费，计费看存储量与 A 类/B 类操作数。
- 公开访问需要绑定自定义域名或开启 r2.dev 子域；默认桶是私有的。

## 组合建议

- 静态站点：R2 存资源 + Worker 做鉴权/重写，`env.ASSETS.get(key)` 直接回源。
- 边缘配置：KV 存开关，Worker 每次请求读取，改动无需重新部署。
- 注意 Worker 单次请求 CPU 时间限制（免费 10ms / 付费 30s 可调），大文件不要经 Worker 中转。
