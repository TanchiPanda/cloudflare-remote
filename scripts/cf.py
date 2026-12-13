#!/usr/bin/env python3
"""Cloudflare Remote — dependency-free CLI over the Cloudflare API v4.

Covers zones, DNS records, cache purge, Cloudflare Tunnel (cfd_tunnel),
Workers KV, R2 buckets/objects, Workers scripts/routes, plus a raw escape hatch.

Auth (first match wins, CLI flags override environment, environment overrides config file):
  CLOUDFLARE_API_TOKEN              scoped API token (preferred)
  CLOUDFLARE_API_KEY + CLOUDFLARE_EMAIL   legacy Global API Key
  ~/.config/cloudflare-remote/credentials.json
      {"api_token": "...", "account_id": "..."}  or  {"email": "...", "global_api_key": "..."}
  CLOUDFLARE_ACCOUNT_ID             default account id/name
  CLOUDFLARE_API_BASE               override API base (tests / proxies)

Exit codes: 0 ok, 1 request failed, 2 auth/permission failed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_BASE = "https://api.cloudflare.com/client/v4"
CONFIG_PATH = Path(
    os.environ.get(
        "CLOUDFLARE_REMOTE_CONFIG",
        str(Path.home() / ".config" / "cloudflare-remote" / "credentials.json"),
    )
)
HEX32 = re.compile(r"^[0-9a-fA-F]{32}$")

ERROR_HINTS = {
    1000: "请求参数不合法，检查字段名/取值。",
    1001: "缺少 Authorization 头：没有读到凭据，设置 CLOUDFLARE_API_TOKEN 或运行 cf.py auth status 自查。",
    1004: "DNS 记录校验失败：检查 type/name/content 组合，A 记录 content 必须是 IPv4，CNAME 不能与其它记录冲突。",
    7003: "路由不存在：通常是 account/zone id 写错，或该资源不属于当前账号。",
    81044: "记录已存在：同名同类型记录已存在，改用 dns update。",
    81045: "记录数量超限：免费套餐 DNS 记录上限为 200 条（含已删除但未清理的记录）。",
    9109: "Token 无权访问该资源：缺少对应 scope，或资源不在该 token 授权的账号/域内。",
    10000: "认证失败：token 无效或已吊销。",
}


def mask(secret: str) -> str:
    if not secret:
        return "(未设置)"
    if len(secret) < 24:
        return "***"
    return f"{secret[:4]}…{secret[-4:]}"


class ApiError(RuntimeError):
    def __init__(self, status: int, errors, url: str):
        self.status = status
        self.errors = errors if isinstance(errors, list) else [{"code": None, "message": str(errors)}]
        self.url = url
        lines = [f"错误：Cloudflare API 返回 HTTP {status} ({url})"]
        for err in self.errors:
            code = err.get("code")
            msg = err.get("message") or err
            lines.append(f"  - [{code}] {msg}" if code else f"  - {msg}")
            hint = ERROR_HINTS.get(code)
            if hint:
                lines.append(f"    提示：{hint}")
        super().__init__("\n".join(lines))


def encode_multipart(fields: dict, files: dict):
    """fields: name->str ; files: name->(filename, bytes, content_type)."""
    boundary = "----cfremote" + uuid.uuid4().hex
    out = bytearray()
    for name, value in fields.items():
        out += (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n"
        ).encode("utf-8")
    for name, (filename, content, ctype) in files.items():
        out += (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; "
            f"filename=\"{filename}\"\r\nContent-Type: {ctype}\r\n\r\n"
        ).encode("utf-8")
        out += content + b"\r\n"
    out += f"--{boundary}--\r\n".encode("utf-8")
    return bytes(out), f"multipart/form-data; boundary={boundary}"


class Credentials:
    def __init__(self, token="", email="", key="", account="", source="未配置"):
        self.token = token
        self.email = email
        self.key = key
        self.account = account
        self.source = source

    def ok(self) -> bool:
        return bool(self.token or (self.email and self.key))


def load_credentials(args) -> Credentials:
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    email = os.environ.get("CLOUDFLARE_EMAIL", "").strip()
    key = os.environ.get("CLOUDFLARE_API_KEY", "").strip()
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    source = "环境变量" if (token or key) else "未配置"

    cfg = {}
    if CONFIG_PATH.is_file():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        if not token:
            token = str(cfg.get("api_token") or "").strip()
        if not key:
            key = str(cfg.get("global_api_key") or "").strip()
        if not email:
            email = str(cfg.get("email") or "").strip()
        if not account:
            account = str(cfg.get("account_id") or "").strip()
        if cfg and (token or key):
            source = f"配置文件 {CONFIG_PATH}"

    if args.token:
        token, key, source = args.token.strip(), "", "命令行参数"
    if args.email and args.key:
        email, key, token, source = args.email.strip(), args.key.strip(), "", "命令行参数"
    if args.default_account:
        account = args.default_account.strip()
    return Credentials(token=token, email=email, key=key, account=account, source=source)


class Client:
    def __init__(self, creds: Credentials, base: str, timeout: float = 30.0,
                 dry_run: bool = False, verbose: bool = False):
        self.creds = creds
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.dry_run = dry_run
        self.verbose = verbose
        self.last_info = {}
        self._zones = {}
        self._accounts = {}

    # ---------- transport ----------
    def _url(self, path: str, params=None) -> str:
        if path.startswith("http"):
            url = path
            if params:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(
                    [(k, v) for k, v in params.items() if v is not None], doseq=True
                )
            return url
        url = f"{self.base}/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(
                [(k, v) for k, v in params.items() if v is not None], doseq=True
            )
        return url

    def _headers(self, content_type=None) -> dict:
        headers = {"Accept": "application/json", "User-Agent": "cloudflare-remote-skill/1.0"}
        if self.creds.token:
            headers["Authorization"] = f"Bearer {self.creds.token}"
        elif self.creds.key and self.creds.email:
            headers["X-Auth-Email"] = self.creds.email
            headers["X-Auth-Key"] = self.creds.key
        else:
            raise SystemExit(
                "错误：没有可用凭据。请设置 CLOUDFLARE_API_TOKEN，"
                "或 CLOUDFLARE_EMAIL + CLOUDFLARE_API_KEY，"
                f"或写入 {CONFIG_PATH}（参见 cf.py auth status）。"
            )
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _http(self, method: str, url: str, data: bytes | None, headers: dict) -> bytes:
        last_error = None
        for attempt in range(3):
            request = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return response.read()
            except urllib.error.HTTPError as exc:
                body = exc.read()
                status = exc.code
                if status in (429, 500, 502, 503, 504) and attempt < 2:
                    retry_after = exc.headers.get("Retry-After")
                    wait = float(retry_after) if (retry_after or "").isdigit() else 2.0 * (attempt + 1)
                    if self.verbose:
                        print(f"[retry] HTTP {status}, {wait:.0f}s 后重试", file=sys.stderr)
                    time.sleep(wait)
                    last_error = (status, body, url)
                    continue
                raise self._to_api_error(status, body, url)
            except urllib.error.URLError as exc:
                raise SystemExit(f"错误：无法连接 Cloudflare API（{exc.reason}），检查网络/代理后重试。")
        status, body, url = last_error
        raise self._to_api_error(status, body, url)

    @staticmethod
    def _to_api_error(status: int, body: bytes, url: str) -> ApiError:
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
            errors = payload.get("errors") or [{"message": body.decode("utf-8", "replace")[:300]}]
        except ValueError:
            errors = [{"message": body.decode("utf-8", "replace")[:300] or "空响应"}]
        return ApiError(status, errors, url)

    def request(self, method: str, path: str, params=None, body=None,
                data: bytes | None = None, content_type=None, raw=False):
        url = self._url(path, params)
        headers = self._headers(content_type)
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        if self.dry_run and method != "GET":
            print(f"[dry-run] {method} {url}")
            if body is not None:
                print("[dry-run] body:", json.dumps(body, ensure_ascii=False))
            if data is not None and body is None:
                print(f"[dry-run] raw body: {len(data)} bytes")
            return {}

        if self.verbose:
            print(f"[{method}] {url}", file=sys.stderr)

        raw_body = self._http(method, url, data, headers)
        if raw:
            return raw_body

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except ValueError:
            return raw_body.decode("utf-8", "replace")

        if isinstance(payload, dict) and payload.get("success") is False:
            raise ApiError(200, payload.get("errors") or [], url)
        if isinstance(payload, dict):
            self.last_info = payload.get("result_info") or {}
            return payload.get("result")
        return payload

    # ---------- convenience ----------
    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def get_all(self, path, params=None):
        page, out = 1, []
        while True:
            query = dict(params or {})
            query.update({"page": page, "per_page": 100})
            result = self.get(path, query)
            out.extend(result or [])
            total_pages = (self.last_info or {}).get("total_pages") or 1
            if page >= total_pages:
                return out
            page += 1

    def resolve_zone(self, value: str | None) -> str:
        value = (value or "").strip()
        if not value:
            sys.exit("错误：需要 --zone（域名或 zone id，也支持 ZONE_ID 环境变量）。")
        if HEX32.match(value):
            return value
        if value in self._zones:
            return self._zones[value]
        result = self.get("/zones", {"name": value, "per_page": 1})
        if not result:
            sys.exit(
                f"错误：账户下找不到域名 {value}。确认域名已接入该账号、拼写正确，"
                "且 token 具备 Zone:Read 权限。"
            )
        zone_id = result[0]["id"]
        self._zones[value] = zone_id
        return zone_id

    def resolve_account(self, value: str | None) -> str:
        value = (value or self.creds.account or "").strip()
        if value and HEX32.match(value):
            return value
        if value and value in self._accounts:
            return self._accounts[value]
        accounts = self.get("/accounts", {"per_page": 50}) or []
        if value:
            for account in accounts:
                if account.get("name", "").lower() == value.lower():
                    self._accounts[value] = account["id"]
                    return account["id"]
            sys.exit(f"错误：找不到账号 {value}，可用账号：" + ", ".join(a.get("name", "?") for a in accounts))
        if len(accounts) == 1:
            return accounts[0]["id"]
        if not accounts:
            sys.exit("错误：当前 token 看不到任何账号，需要 Account:Read 权限，或显式传 --account。")
        listing = "\n".join(f"  - {a.get('name')}  ({a['id']})" for a in accounts)
        sys.exit("错误：存在多个账号，请用 --account 指定（id 或名称）：\n" + listing)


# ---------- output ----------
def fmt(value) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    if value is None or value == "":
        return "-"
    text = str(value).replace("\n", " ")
    return text


def print_table(headers, rows):
    cells = [[fmt(v) for v in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in cells:
        for i, cell in enumerate(row):
            widths[i] = min(max(widths[i], len(cell)), 64)
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in cells:
        print("  ".join(row[i][: widths[i]].ljust(widths[i]) for i in range(len(headers))))


def emit(items, headers, row_fn, json_mode: bool, info=None):
    if json_mode:
        payload = {"result": items}
        if info:
            payload["result_info"] = info
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if not items:
        print("(no results)")
        return
    print_table(headers, [row_fn(item) for item in items])


def emit_one(item, json_mode: bool):
    if json_mode:
        print(json.dumps({"result": item}, ensure_ascii=False, indent=2))
    else:
        _pretty(item)


def _pretty(value, indent=0):
    pad = "  " * indent
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)) and item:
                print(f"{pad}{key}:")
                _pretty(item, indent + 1)
            else:
                print(f"{pad}{key}: {fmt(item)}")
    elif isinstance(value, list):
        for item in value:
            print(f"{pad}- {fmt(item) if not isinstance(item, (dict, list)) else json.dumps(item, ensure_ascii=False)}")
    else:
        print(f"{pad}{fmt(value)}")


def require_yes(args, what: str):
    if not args.yes and not args.dry_run:
        sys.exit(
            f"错误：{what} 是不可逆操作。确认目标无误后追加 --yes 执行；"
            "只想看请求内容可加 --dry-run。"
        )


# ---------- handlers ----------
def cmd_auth(args, client):
    print(f"凭据来源: {client.creds.source}")
    print(f"模式:     {'API Token' if client.creds.token else 'Global API Key'}")
    print(f"Token:    {mask(client.creds.token) if client.creds.token else '-'}")
    print(f"Email:    {client.creds.email or '-'}")
    print(f"默认账号: {client.creds.account or '(未设置，运行时自动解析)'}")
    print(f"API 地址: {client.base}")
    print(f"配置文件: {CONFIG_PATH} {'(存在)' if CONFIG_PATH.is_file() else '(不存在)'}")
    if not client.creds.ok():
        print("\n未检测到凭据。设置 CLOUDFLARE_API_TOKEN=<token> 后重试。")
        return 2
    return 0


def cmd_verify(args, client):
    result = client.get("/user/tokens/verify")
    emit_one(result, args.json)


def cmd_zones(args, client):
    if args.action == "list":
        params = {"name": args.name} if args.name else {}
        items = client.get_all("/zones", params)
        emit(
            items,
            ["id", "name", "status", "plan", "paused"],
            lambda z: [z.get("id"), z.get("name"), z.get("status"),
                       (z.get("plan") or {}).get("name"), z.get("paused")],
            args.json,
        )
    else:
        zone_id = client.resolve_zone(args.zone)
        emit_one(client.get(f"/zones/{zone_id}"), args.json)


def _dns_row(record):
    return [
        record.get("id"),
        record.get("type"),
        record.get("name"),
        record.get("content"),
        record.get("proxied"),
        record.get("ttl"),
        record.get("priority"),
    ]


def cmd_dns(args, client):
    action = args.action

    if action == "list":
        zone_id = client.resolve_zone(args.zone)
        params = {}
        if args.type:
            params["type"] = args.type.upper()
        if args.name:
            params["name"] = args.name
        items = client.get_all(f"/zones/{zone_id}/dns_records", params)
        emit(items, ["id", "type", "name", "content", "proxied", "ttl", "priority"],
             _dns_row, args.json)
        return

    if action == "get":
        zone_id = client.resolve_zone(args.zone)
        emit_one(client.get(f"/zones/{zone_id}/dns_records/{args.id}"), args.json)
        return

    if action in ("add", "update"):
        zone_id = client.resolve_zone(args.zone)
        record_type = (args.type or "").upper()
        body = {}
        if record_type:
            body["type"] = record_type
        if args.name:
            body["name"] = args.name
        if args.content is not None:
            body["content"] = args.content
        if args.ttl is not None:
            body["ttl"] = args.ttl
        if args.priority is not None:
            body["priority"] = args.priority
        if args.comment is not None:
            body["comment"] = args.comment
        if args.proxied is not None:
            effective = record_type or (args.type or "").upper()
            if effective in ("A", "AAAA", "CNAME") or not effective:
                body["proxied"] = args.proxied
            else:
                print(f"提示：{effective} 记录不支持代理，已忽略 --proxied/--no-proxied。", file=sys.stderr)
        if action == "add":
            if not (body.get("type") and body.get("name") and body.get("content") is not None):
                sys.exit("错误：dns add 需要 --type、--name、--content。")
            body.setdefault("ttl", 1)
            result = client.request("POST", f"/zones/{zone_id}/dns_records", body=body)
        else:
            if not args.id:
                sys.exit("错误：dns update 需要 --id。")
            if not body:
                sys.exit("错误：dns update 至少需要一个要改的字段。")
            result = client.request("PATCH", f"/zones/{zone_id}/dns_records/{args.id}", body=body)
        emit_one(result, args.json)
        return

    if action == "delete":
        require_yes(args, "删除 DNS 记录")
        zone_id = client.resolve_zone(args.zone)
        result = client.request("DELETE", f"/zones/{zone_id}/dns_records/{args.id}")
        emit_one(result or {"deleted": args.id}, args.json)
        return

    if action == "export":
        zone_id = client.resolve_zone(args.zone)
        content = client.request("GET", f"/zones/{zone_id}/dns_records/export", raw=True)
        text = content.decode("utf-8", "replace") if isinstance(content, bytes) else str(content)
        if args.file and args.file != "-":
            Path(args.file).write_text(text, encoding="utf-8")
            print(f"已导出 {len(text.splitlines())} 行到 {args.file}")
        else:
            print(text)
        return

    if action == "import":
        zone_id = client.resolve_zone(args.zone)
        raw = Path(args.file).read_bytes()
        body, ctype = encode_multipart({}, {"file": (Path(args.file).name, raw, "text/plain")})
        result = client.request("POST", f"/zones/{zone_id}/dns_records/import",
                                data=body, content_type=ctype)
        emit_one(result, args.json)
        return

    if action == "apply":
        plan = json.loads(Path(args.file).read_text(encoding="utf-8"))
        zone_id = client.resolve_zone(args.zone or plan.get("zone"))
        payload = {key: plan.get(key, []) for key in ("posts", "puts", "patches", "deletes")}
        result = client.request("POST", f"/zones/{zone_id}/dns_records/batch", body=payload)
        emit_one(result, args.json)
        return

    sys.exit(f"错误：未知 dns 子命令 {action}")


def cmd_purge(args, client):
    zone_id = client.resolve_zone(args.zone)
    if args.everything:
        body = {"purge_everything": True}
    else:
        body = {}
        if args.file:
            body["files"] = args.file
        if args.tag:
            body["tags"] = args.tag
        if args.host:
            body["hosts"] = args.host
        if not body:
            sys.exit("错误：purge 需要 --everything，或 --file/--tag/--host 之一。")
    result = client.request("POST", f"/zones/{zone_id}/purge_cache", body=body)
    emit_one(result or {"purged": True}, args.json)


def _tunnel_row(tunnel):
    return [
        tunnel.get("id"),
        tunnel.get("name"),
        tunnel.get("status"),
        len(tunnel.get("connections") or []),
        tunnel.get("created_at"),
    ]


def cmd_tunnel(args, client):
    account_id = client.resolve_account(getattr(args, "account", None))
    action = args.action

    if action == "list":
        data = client.get(f"/accounts/{account_id}/cfd_tunnel", {"is_deleted": "false"})
        emit(data or [], ["id", "name", "status", "conns", "created_at"], _tunnel_row, args.json)
        return

    if action == "create":
        result = client.request(
            "POST", f"/accounts/{account_id}/cfd_tunnel",
            body={"name": args.name, "config_src": "cloudflare"},
        )
        # 创建响应里带连接 token，默认不回显，避免 token 落进对话或日志。
        shown = {k: v for k, v in (result or {}).items() if k != "token"}
        emit_one(shown, args.json)
        if not args.json:
            print("\n连接 token 已隐藏。需要时单独获取："
                  f"python3 cf.py tunnel token --id {shown.get('id', '<id>')}")
            print(f"绑定域名：python3 cf.py tunnel route --id {shown.get('id', '<id>')} "
                  "--zone <域名> --name <子域名>")
        return

    if action == "delete":
        require_yes(args, "删除 Tunnel")
        result = client.request("DELETE", f"/accounts/{account_id}/cfd_tunnel/{args.id}")
        emit_one(result or {"deleted": args.id}, args.json)
        return

    if action == "token":
        result = client.get(f"/accounts/{account_id}/cfd_tunnel/{args.id}/token")
        token = result if isinstance(result, str) else (result or {}).get("token", "")
        if args.json:
            print(json.dumps({"result": token}, ensure_ascii=False, indent=2))
        else:
            print(token)
            print("\n在本机运行：cloudflared tunnel run --token <上面的 token>", file=sys.stderr)
        return

    if action == "config":
        path = f"/accounts/{account_id}/cfd_tunnel/{args.id}/configurations"
        if args.action_config == "get":
            emit_one(client.get(path), args.json)
        else:
            if not args.file:
                sys.exit("错误：tunnel config --action-config put 需要 --file（ingress JSON）。")
            config = json.loads(Path(args.file).read_text(encoding="utf-8"))
            if "config" not in config:
                config = {"config": config}
            emit_one(client.request("PUT", path, body=config), args.json)
        return

    if action == "route":
        zone_id = client.resolve_zone(args.zone)
        body = {
            "type": "CNAME",
            "name": args.name,
            "content": f"{args.id}.cfargotunnel.com",
            "proxied": True,
            "ttl": 1,
            "comment": "managed by cloudflare-remote",
        }
        existing = client.get(f"/zones/{zone_id}/dns_records",
                              {"name": args.name, "type": "CNAME"}) or []
        if existing and not args.overwrite:
            sys.exit(
                f"错误：{args.name} 已有 CNAME（id={existing[0]['id']}）。"
                "确认要接管请加 --overwrite。"
            )
        if existing:
            body["type"] = "CNAME"
            result = client.request("PUT", f"/zones/{zone_id}/dns_records/{existing[0]['id']}",
                                    body=body)
        else:
            result = client.request("POST", f"/zones/{zone_id}/dns_records", body=body)
        emit_one(result, args.json)
        return

    sys.exit(f"错误：未知 tunnel 子命令 {action}")


def _kv_row(namespace):
    return [namespace.get("id"), namespace.get("title"), namespace.get("supports_url_encoding")]


def cmd_kv(args, client):
    account_id = client.resolve_account(getattr(args, "account", None))
    base = f"/accounts/{account_id}/storage/kv/namespaces"
    action = args.action

    if action == "namespaces":
        items = client.get_all(base)
        emit(items, ["id", "title", "url_encoding"], _kv_row, args.json)
        return
    if action == "create":
        emit_one(client.request("POST", base, body={"title": args.title}), args.json)
        return
    if action == "delete":
        require_yes(args, "删除 KV namespace")
        emit_one(client.request("DELETE", f"{base}/{args.namespace}") or {"deleted": args.namespace},
                 args.json)
        return
    if action == "keys":
        params = {"prefix": args.prefix} if args.prefix else {}
        items = client.get_all(f"{base}/{args.namespace}/keys", params)
        emit(items, ["name"], lambda k: [k.get("name")], args.json)
        return
    if action == "get":
        content = client.request("GET", f"{base}/{args.namespace}/values/{args.key}", raw=True)
        text = content.decode("utf-8", "replace") if isinstance(content, bytes) else str(content)
        if args.file and args.file != "-":
            Path(args.file).write_text(text, encoding="utf-8")
            print(f"已写入 {args.file}（{len(text)} 字符）")
        else:
            sys.stdout.write(text)
            if not text.endswith("\n"):
                sys.stdout.write("\n")
        return
    if action == "put":
        if args.file:
            data = Path(args.file).read_bytes()
        elif args.value is not None:
            data = args.value.encode("utf-8")
        else:
            data = sys.stdin.buffer.read()
        params = {"expiration_ttl": args.ttl} if args.ttl else None
        result = client.request("PUT", f"{base}/{args.namespace}/values/{args.key}",
                                params=params, data=data,
                                content_type=args.content_type or "text/plain")
        emit_one(result or {"written": args.key}, args.json)
        return
    if action == "rm":
        require_yes(args, "删除 KV key")
        emit_one(client.request("DELETE", f"{base}/{args.namespace}/values/{args.key}")
                 or {"deleted": args.key}, args.json)
        return
    sys.exit(f"错误：未知 kv 子命令 {action}")


def _r2_row(bucket):
    return [bucket.get("name"), bucket.get("location"), bucket.get("creation_date")]


def cmd_r2(args, client):
    account_id = client.resolve_account(getattr(args, "account", None))
    root = f"/accounts/{account_id}/r2"
    action = args.action

    if action == "list":
        raw = client.get(f"{root}/buckets")
        items = raw.get("buckets", []) if isinstance(raw, dict) else (raw or [])
        emit(items, ["name", "location", "creation_date"], _r2_row, args.json)
        return
    if action == "create":
        body = {"name": args.name}
        if args.location:
            body["locationHint"] = args.location
        emit_one(client.request("POST", f"{root}/buckets", body=body), args.json)
        return
    if action == "delete":
        require_yes(args, "删除 R2 bucket")
        emit_one(client.request("DELETE", f"{root}/buckets/{args.name}") or {"deleted": args.name},
                 args.json)
        return
    if action == "ls":
        raw = client.get(f"{root}/buckets/{args.bucket}/objects",
                         {"prefix": args.prefix, "per_page": 100})
        items = raw.get("objects", []) if isinstance(raw, dict) else (raw or [])
        emit(items, ["key", "size", "last_modified"],
             lambda o: [o.get("key"), o.get("size"), o.get("last_modified")], args.json)
        return
    if action == "get":
        content = client.request("GET", f"{root}/buckets/{args.bucket}/objects/{args.key}", raw=True)
        if args.file and args.file != "-":
            Path(args.file).write_bytes(content if isinstance(content, bytes) else str(content).encode())
            print(f"已写入 {args.file}")
        else:
            sys.stdout.buffer.write(content if isinstance(content, bytes) else str(content).encode())
        return
    if action == "put":
        data = Path(args.file).read_bytes()
        result = client.request("PUT", f"{root}/buckets/{args.bucket}/objects/{args.key}",
                                data=data, content_type=args.content_type or "application/octet-stream")
        emit_one(result or {"uploaded": args.key}, args.json)
        return
    if action == "rm":
        require_yes(args, "删除 R2 对象")
        emit_one(client.request("DELETE", f"{root}/buckets/{args.bucket}/objects/{args.key}")
                 or {"deleted": args.key}, args.json)
        return
    sys.exit(f"错误：未知 r2 子命令 {action}")


def cmd_workers(args, client):
    account_id = client.resolve_account(getattr(args, "account", None))
    action = args.action

    if action == "list":
        items = client.get_all(f"/accounts/{account_id}/workers/scripts")
        emit(items, ["id", "modified_on", "etag"],
             lambda w: [w.get("id"), w.get("modified_on"), w.get("etag")], args.json)
        return

    if action == "deploy":
        source = Path(args.file)
        content = source.read_bytes()
        metadata = {"compatibility_date": args.compat_date}
        if args.compat_flags:
            metadata["compatibility_flags"] = args.compat_flags
        if args.service_worker:
            metadata["body_part"] = "script"
            files = {"script": (source.name, content, "application/javascript")}
        else:
            metadata["main_module"] = source.name
            files = {source.name: (source.name, content, "application/javascript+module")}
        body, ctype = encode_multipart({"metadata": json.dumps(metadata)}, files)
        result = client.request("PUT", f"/accounts/{account_id}/workers/scripts/{args.name}",
                                data=body, content_type=ctype)
        emit_one(result, args.json)
        if args.route:
            zone_id = client.resolve_zone(args.zone)
            client.request("POST", f"/zones/{zone_id}/workers/routes",
                           body={"pattern": args.route, "script": args.name})
            print(f"已绑定路由 {args.route} -> {args.name}")
        return

    if action == "delete":
        require_yes(args, "删除 Worker 脚本")
        emit_one(client.request("DELETE", f"/accounts/{account_id}/workers/scripts/{args.name}")
                 or {"deleted": args.name}, args.json)
        return

    if action == "routes":
        zone_id = client.resolve_zone(args.zone)
        items = client.get_all(f"/zones/{zone_id}/workers/routes")
        emit(items, ["id", "pattern", "script"],
             lambda r: [r.get("id"), r.get("pattern"), r.get("script")], args.json)
        return

    if action == "route-add":
        zone_id = client.resolve_zone(args.zone)
        result = client.request("POST", f"/zones/{zone_id}/workers/routes",
                                body={"pattern": args.pattern, "script": args.script})
        emit_one(result, args.json)
        return

    if action == "route-remove":
        require_yes(args, "删除 Worker 路由")
        zone_id = client.resolve_zone(args.zone)
        emit_one(client.request("DELETE", f"/zones/{zone_id}/workers/routes/{args.id}")
                 or {"deleted": args.id}, args.json)
        return

    sys.exit(f"错误：未知 workers 子命令 {action}")


def cmd_raw(args, client):
    method = args.method.upper()
    body = None
    data = None
    content_type = args.content_type
    if args.data:
        body = json.loads(Path(args.data[1:]).read_text(encoding="utf-8")
                          if args.data.startswith("@") else args.data)
    if args.file:
        data = Path(args.file).read_bytes()
    result = client.request(method, args.path, body=body, data=data,
                            content_type=content_type, raw=args.raw_output)
    if args.raw_output:
        sys.stdout.buffer.write(result if isinstance(result, bytes) else str(result).encode())
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))


# ---------- parser ----------
def add_zone_flag(sp, required=False):
    sp.add_argument("--zone", required=required, help="域名（如 example.com）或 32 位 zone id")


def add_account_flag(sp):
    sp.add_argument("--account", help="账号 id 或名称；缺省取 CLOUDFLARE_ACCOUNT_ID/自动解析")


def add_proxied_flags(sp):
    sp.add_argument("--proxied", dest="proxied", action="store_true", help="开启 Cloudflare 代理（橙云）")
    sp.add_argument("--no-proxied", dest="proxied", action="store_false", help="仅 DNS（灰云）")
    sp.set_defaults(proxied=None)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="cf.py",
        description="Cloudflare 远程管理：DNS / Tunnel / KV / R2 / Workers",
        epilog="示例：python3 cf.py dns list --zone example.com --json",
    )
    parser.add_argument("--token", help="Cloudflare API Token（覆盖环境变量）")
    parser.add_argument("--email", help="Global API Key 模式下的账号邮箱")
    parser.add_argument("--api-key", dest="key", help="Global API Key（旧版全局密钥）")
    parser.add_argument("--account", dest="default_account", help="默认账号 id 或名称")
    parser.add_argument("--base", default=os.environ.get("CLOUDFLARE_API_BASE", DEFAULT_BASE),
                        help="API 根地址，默认 https://api.cloudflare.com/client/v4")
    parser.add_argument("--timeout", type=float, default=30.0, help="单请求超时秒数")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON（推荐给 Agent 串联）")
    parser.add_argument("--dry-run", action="store_true", help="写入请求只打印不发送")
    parser.add_argument("-v", "--verbose", action="store_true", help="打印请求行到 stderr")

    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("auth", help="查看当前凭据来源（不联网）")
    sub.add_parser("verify", help="校验 token 是否有效")

    zones = sub.add_parser("zones", help="域名（zone）列表与详情")
    zones_sub = zones.add_subparsers(dest="action", required=True)
    zones_list = zones_sub.add_parser("list", help="列出可访问的域名")
    zones_list.add_argument("--name", help="按域名精确过滤")
    zones_get = zones_sub.add_parser("get", help="查看域名详情")
    add_zone_flag(zones_get, required=True)

    dns = sub.add_parser("dns", help="DNS 记录管理")
    dns_sub = dns.add_subparsers(dest="action", required=True)

    dns_list = dns_sub.add_parser("list", help="列出记录")
    add_zone_flag(dns_list, required=True)
    dns_list.add_argument("--type", help="记录类型过滤，如 A/AAAA/CNAME/MX/TXT")
    dns_list.add_argument("--name", help="记录名精确过滤")

    dns_get = dns_sub.add_parser("get", help="查看单条记录")
    add_zone_flag(dns_get, required=True)
    dns_get.add_argument("--id", required=True)

    for name, label in (("add", "新增记录"), ("update", "修改记录")):
        sp = dns_sub.add_parser(name, help=label)
        add_zone_flag(sp, required=True)
        if name == "update":
            sp.add_argument("--id", required=True)
        sp.add_argument("--type", help="记录类型")
        sp.add_argument("--name", help="记录名，如 www 或 www.example.com")
        sp.add_argument("--content", help="记录值（IP / 目标域名 / 文本）")
        sp.add_argument("--ttl", type=int, help="TTL 秒，1=自动")
        sp.add_argument("--priority", type=int, help="MX/SRV 优先级")
        sp.add_argument("--comment", help="备注")
        add_proxied_flags(sp)

    dns_delete = dns_sub.add_parser("delete", help="删除记录")
    add_zone_flag(dns_delete, required=True)
    dns_delete.add_argument("--id", required=True)
    dns_delete.add_argument("--yes", action="store_true", help="确认删除")

    dns_export = dns_sub.add_parser("export", help="导出 BIND 区域文件")
    add_zone_flag(dns_export, required=True)
    dns_export.add_argument("--file", default="-", help="输出文件，默认 stdout")

    dns_import = dns_sub.add_parser("import", help="导入 BIND 区域文件")
    add_zone_flag(dns_import, required=True)
    dns_import.add_argument("--file", required=True)

    dns_apply = dns_sub.add_parser("apply", help="按 JSON 计划批量变更（batch 接口）")
    add_zone_flag(dns_apply, required=True)
    dns_apply.add_argument("--file", required=True, help="含 posts/puts/patches/deletes 的 JSON")

    purge = sub.add_parser("purge", help="清理缓存")
    add_zone_flag(purge, required=True)
    purge.add_argument("--everything", action="store_true", help="清理全部缓存")
    purge.add_argument("--file", action="append", help="要清理的 URL，可重复")
    purge.add_argument("--tag", action="append", help="Cache-Tag，可重复")
    purge.add_argument("--host", action="append", help="主机名，可重复")

    tunnel = sub.add_parser("tunnel", help="Cloudflare Tunnel 管理")
    tunnel_sub = tunnel.add_subparsers(dest="action", required=True)

    t_list = tunnel_sub.add_parser("list", help="列出隧道")
    add_account_flag(t_list)

    t_create = tunnel_sub.add_parser("create", help="创建隧道")
    add_account_flag(t_create)
    t_create.add_argument("--name", required=True)

    t_delete = tunnel_sub.add_parser("delete", help="删除隧道")
    add_account_flag(t_delete)
    t_delete.add_argument("--id", required=True)
    t_delete.add_argument("--yes", action="store_true")

    t_token = tunnel_sub.add_parser("token", help="获取连接 token")
    add_account_flag(t_token)
    t_token.add_argument("--id", required=True)

    t_config = tunnel_sub.add_parser("config", help="查看/下发 ingress 配置")
    add_account_flag(t_config)
    t_config.add_argument("--id", required=True)
    t_config.add_argument("--file", help="PUT 时的 config JSON")
    t_config.add_argument("--action-config", dest="action_config", default="get",
                          choices=["get", "put"], help="默认 get")

    t_route = tunnel_sub.add_parser("route", help="把域名 CNAME 指向隧道")
    add_account_flag(t_route)
    t_route.add_argument("--id", required=True, help="隧道 id")
    add_zone_flag(t_route, required=True)
    t_route.add_argument("--name", required=True, help="要绑定的主机名，如 app.example.com")
    t_route.add_argument("--overwrite", action="store_true", help="覆盖已存在的同名 CNAME")

    kv = sub.add_parser("kv", help="Workers KV 管理")
    kv_sub = kv.add_subparsers(dest="action", required=True)

    kv_ns = kv_sub.add_parser("namespaces", help="列出 namespace")
    add_account_flag(kv_ns)

    kv_create = kv_sub.add_parser("create", help="创建 namespace")
    add_account_flag(kv_create)
    kv_create.add_argument("--title", required=True)

    kv_delete = kv_sub.add_parser("delete", help="删除 namespace")
    add_account_flag(kv_delete)
    kv_delete.add_argument("--namespace", required=True)
    kv_delete.add_argument("--yes", action="store_true")

    kv_keys = kv_sub.add_parser("keys", help="列出 key")
    add_account_flag(kv_keys)
    kv_keys.add_argument("--namespace", required=True)
    kv_keys.add_argument("--prefix")

    kv_get = kv_sub.add_parser("get", help="读取 key 的值")
    add_account_flag(kv_get)
    kv_get.add_argument("--namespace", required=True)
    kv_get.add_argument("--key", required=True)
    kv_get.add_argument("--file", default="-")

    kv_put = kv_sub.add_parser("put", help="写入 key")
    add_account_flag(kv_put)
    kv_put.add_argument("--namespace", required=True)
    kv_put.add_argument("--key", required=True)
    kv_put.add_argument("--value")
    kv_put.add_argument("--file")
    kv_put.add_argument("--ttl", type=int, help="过期秒数")
    kv_put.add_argument("--content-type", default="text/plain")

    kv_rm = kv_sub.add_parser("rm", help="删除 key")
    add_account_flag(kv_rm)
    kv_rm.add_argument("--namespace", required=True)
    kv_rm.add_argument("--key", required=True)
    kv_rm.add_argument("--yes", action="store_true")

    r2 = sub.add_parser("r2", help="R2 存储桶与对象")
    r2_sub = r2.add_subparsers(dest="action", required=True)

    r2_list = r2_sub.add_parser("list", help="列出桶")
    add_account_flag(r2_list)

    r2_create = r2_sub.add_parser("create", help="创建桶")
    add_account_flag(r2_create)
    r2_create.add_argument("--name", required=True)
    r2_create.add_argument("--location", help="locationHint，如 apac / eeur / wnam")

    r2_delete = r2_sub.add_parser("delete", help="删除桶")
    add_account_flag(r2_delete)
    r2_delete.add_argument("--name", required=True)
    r2_delete.add_argument("--yes", action="store_true")

    r2_ls = r2_sub.add_parser("ls", help="列出对象")
    add_account_flag(r2_ls)
    r2_ls.add_argument("--bucket", required=True)
    r2_ls.add_argument("--prefix")

    r2_get = r2_sub.add_parser("get", help="下载对象")
    add_account_flag(r2_get)
    r2_get.add_argument("--bucket", required=True)
    r2_get.add_argument("--key", required=True)
    r2_get.add_argument("--file", default="-")

    r2_put = r2_sub.add_parser("put", help="上传对象")
    add_account_flag(r2_put)
    r2_put.add_argument("--bucket", required=True)
    r2_put.add_argument("--key", required=True)
    r2_put.add_argument("--file", required=True)
    r2_put.add_argument("--content-type", default="application/octet-stream")

    r2_rm = r2_sub.add_parser("rm", help="删除对象")
    add_account_flag(r2_rm)
    r2_rm.add_argument("--bucket", required=True)
    r2_rm.add_argument("--key", required=True)
    r2_rm.add_argument("--yes", action="store_true")

    workers = sub.add_parser("workers", help="Workers 脚本与路由")
    workers_sub = workers.add_subparsers(dest="action", required=True)

    w_list = workers_sub.add_parser("list", help="列出脚本")
    add_account_flag(w_list)

    w_deploy = workers_sub.add_parser("deploy", help="上传/更新脚本")
    add_account_flag(w_deploy)
    w_deploy.add_argument("--name", required=True, help="脚本名（即服务名）")
    w_deploy.add_argument("--file", required=True, help="worker.js / worker.mjs")
    w_deploy.add_argument("--compat-date", default="2025-01-01")
    w_deploy.add_argument("--compat-flags", nargs="*", default=None,
                          help="如 nodejs_compat")
    w_deploy.add_argument("--service-worker", action="store_true",
                          help="按 service-worker 旧格式上传（默认 ES module）")
    w_deploy.add_argument("--route", help="部署后绑定路由，如 example.com/*")
    add_zone_flag(w_deploy)

    w_delete = workers_sub.add_parser("delete", help="删除脚本")
    add_account_flag(w_delete)
    w_delete.add_argument("--name", required=True)
    w_delete.add_argument("--yes", action="store_true")

    w_routes = workers_sub.add_parser("routes", help="列出域名上的路由")
    add_zone_flag(w_routes, required=True)

    w_route_add = workers_sub.add_parser("route-add", help="新增路由")
    add_zone_flag(w_route_add, required=True)
    w_route_add.add_argument("--pattern", required=True)
    w_route_add.add_argument("--script", required=True)

    w_route_rm = workers_sub.add_parser("route-remove", help="删除路由")
    add_zone_flag(w_route_rm, required=True)
    w_route_rm.add_argument("--id", required=True)
    w_route_rm.add_argument("--yes", action="store_true")

    raw = sub.add_parser("raw", help="直接调用任意 API")
    raw.add_argument("method", help="GET/POST/PUT/PATCH/DELETE")
    raw.add_argument("path", help="/zones 或完整 URL")
    raw.add_argument("--data", help="JSON 字符串，或 @file.json")
    raw.add_argument("--file", help="原始二进制请求体")
    raw.add_argument("--content-type")
    raw.add_argument("--raw-output", action="store_true", help="响应按原始字节输出")

    return parser


HANDLERS = {
    "auth": cmd_auth,
    "verify": cmd_verify,
    "zones": cmd_zones,
    "dns": cmd_dns,
    "purge": cmd_purge,
    "tunnel": cmd_tunnel,
    "kv": cmd_kv,
    "r2": cmd_r2,
    "workers": cmd_workers,
    "raw": cmd_raw,
}


GLOBAL_VALUE_OPTS = {"--token", "--email", "--api-key", "--account", "--base", "--timeout"}
GLOBAL_BOOL_OPTS = {"--json", "--dry-run", "-v", "--verbose"}


def normalize_argv(argv):
    """Allow global flags anywhere on the command line (e.g. `dns list --zone x --json`)."""
    head, rest, index = [], [], 0
    while index < len(argv):
        arg = argv[index]
        option = arg.split("=", 1)[0]
        if option in GLOBAL_BOOL_OPTS:
            head.append(arg)
        elif option in GLOBAL_VALUE_OPTS:
            head.append(arg)
            if "=" not in arg and index + 1 < len(argv):
                head.append(argv[index + 1])
                index += 1
        else:
            rest.append(arg)
        index += 1
    return head + rest


def main(argv=None):
    argv = normalize_argv(list(sys.argv[1:] if argv is None else argv))
    args = build_parser().parse_args(argv)
    creds = load_credentials(args)
    client = Client(creds, base=args.base, timeout=args.timeout,
                    dry_run=args.dry_run, verbose=args.verbose)
    try:
        return HANDLERS[args.cmd](args, client) or 0
    except ApiError as exc:
        print(str(exc), file=sys.stderr)
        return 2 if exc.status in (401, 403) else 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
