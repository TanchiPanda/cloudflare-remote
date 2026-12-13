# Cloudflare Tunnel 部署手册

Tunnel 让没有公网 IP 的机器通过出站连接接入 Cloudflare 边缘，把本地端口暴露成 HTTPS 域名。本文件覆盖两种管理模式的选择、connector 安装、常驻与排错。

## 先选模式

| 模式 | 配置存放 | 适合 |
| --- | --- | --- |
| 远程管理（推荐） | Cloudflare 云端（Dashboard 或 `cf.py tunnel config`） | 单机/少量服务、希望集中改路由、用 token 免证书 |
| 本地管理 | 本机 `~/.cloudflared/config.yml` + `cert.pem` | 多服务复杂 ingress、配置要进 Git、离线可读 |

远程管理只需要一个隧道 token；本地管理需要先在浏览器完成 `cloudflared tunnel login` 拿证书。

## 步骤 A：远程管理（token）

1. 建隧道，拿到隧道 id：

```bash
python3 scripts/cf.py tunnel create --name edge
```

2. 绑定域名（自动创建指向 `<id>.cfargotunnel.com` 的代理 CNAME）：

```bash
python3 scripts/cf.py tunnel route --id <tunnel_id> --zone example.com --name app.example.com
```

3. 下发 ingress 到云端（可选，默认 ingress 为空时不会转发）：

```bash
cat > ingress.json <<'JSON'
{
  "config": {
    "ingress": [
      {"hostname": "app.example.com", "service": "http://localhost:8080"},
      {"service": "http_status:404"}
    ]
  }
}
JSON
python3 scripts/cf.py tunnel config --id <tunnel_id> --action-config put --file ingress.json
```

4. 在目标机器安装 cloudflared 并常驻（见下方“安装”和“常驻”）。

5. 验证：

```bash
curl -sSI https://app.example.com | head -1     # 期望 200/301/302
```

## 步骤 B：本地管理（config.yml）

```bash
cloudflared tunnel login                          # 浏览器授权，写入 ~/.cloudflared/cert.pem
cloudflared tunnel create edge                    # 生成 <id>.json 凭据
cloudflared tunnel route dns edge app.example.com
```

`~/.cloudflared/config.yml`：

```yaml
tunnel: <tunnel_id>
credentials-file: /home/ubuntu/.cloudflared/<tunnel_id>.json

ingress:
  - hostname: app.example.com
    service: http://localhost:8080
    originRequest:
      connectTimeout: 15s
      noTLSVerify: false
  - hostname: ws.example.com
    service: http://localhost:9001
    originRequest:
      httpHostHeader: localhost:9001
  - service: http_status:404        # 兜底，必须放最后
```

```bash
cloudflared tunnel run edge
```

## 安装 cloudflared

```bash
# Linux amd64
curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 \
  -o /usr/local/bin/cloudflared && chmod +x /usr/local/bin/cloudflared
# Linux arm64 换 cloudflared-linux-arm64

# macOS
brew install cloudflared

# Windows
winget install --id Cloudflare.cloudflared
```

检查：`cloudflared --version`。

## 常驻运行

远程管理（token）直接用官方服务安装，systemd 会托管并自动重启：

```bash
sudo cloudflared service install <TUNNEL_TOKEN>
sudo systemctl status cloudflared
```

本地管理：

```bash
sudo cloudflared --config /home/ubuntu/.cloudflared/config.yml service install
```

Docker：

```yaml
services:
  cloudflared:
    image: cloudflare/cloudflared:latest
    command: tunnel --no-autoupdate run --token ${TUNNEL_TOKEN}
    restart: unless-stopped
    network_mode: host          # 需要访问 127.0.0.1 上的服务时
```

token 放 `.env` 并设 `chmod 600`，不要写进 compose 文件提交到 Git。

## 排错

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 1033 Argo Tunnel error | DNS 已指向隧道，但 connector 没连上，或隧道已删除 | 看 `journalctl -u cloudflared -f`；确认 token 属于该隧道 |
| 502 Bad Gateway | connector 通了，但本地服务没起/端口错 | 本机 `curl -I http://localhost:8080` 先验证 |
| 530 | DNS 记录没走代理，或缺少隧道路由 | `cf.py dns list --zone <域名>` 检查 CNAME 是否 `proxied=true` |
| 连不上、日志反复重连 | 出站 UDP 7844 被拦 | 加 `--protocol http2`，走 443/TCP |
| 一直 404 | ingress 没命中 hostname 或兜底规则在前 | ingress 从上往下匹配，`http_status:404` 必须最后 |
| WebSocket 断开 | 源站未升级或超时太短 | 确认源站支持 Upgrade；调大 `connectTimeout`/`tcpKeepAlive` |

常用命令：

```bash
cloudflared tunnel list
cloudflared tunnel info edge
cloudflared tunnel cleanup edge     # 清理残留连接
systemctl restart cloudflared
```

安全建议：只暴露必要主机名；入口加 Cloudflare Access（Zero Trust）做身份校验；不要把管理端口（22/3306/6379）直接挂公网域名。
