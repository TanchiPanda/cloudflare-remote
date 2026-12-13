#!/usr/bin/env python3
"""Offline smoke test for cf.py — runs the CLI against a local mock Cloudflare API.

No credentials or network access required. Usage:
    python3 scripts/selftest.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CF = Path(__file__).with_name("cf.py")
ZONE = "0123456789abcdef0123456789abcdef"
BAD_ZONE = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
ACCOUNT = "fedcba9876543210fedcba9876543210"
TUNNEL = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
RECORD = "cccccccccccccccccccccccccccccccc"
KV_NS = "dddddddddddddddddddddddddddddddd"

CALLS: list[dict] = []
PORT = 0


def envelope(result, info=None):
    payload = {"success": True, "errors": [], "messages": [], "result": result}
    if info:
        payload["result_info"] = info
    return payload


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, payload=None, text=None, content_type="application/json"):
        if text is not None:
            body = text.encode()
        else:
            body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self, method):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        CALLS.append({
            "method": method, "path": path, "query": query,
            "auth": self.headers.get("Authorization"),
            "body": body,
        })
        base = "/client/v4"

        if path == f"{base}/user/tokens/verify":
            return self._send(200, envelope({"id": "tok", "status": "active"}))

        if path == f"{base}/zones" and method == "GET":
            return self._send(200, envelope([{
                "id": ZONE, "name": "demo.test", "status": "active",
                "plan": {"name": "Free"}, "paused": False,
            }], {"page": 1, "total_pages": 1}))

        if path == f"{base}/zones/{BAD_ZONE}":
            return self._send(403, {"success": False, "result": None, "errors": [
                {"code": 9109, "message": "Unauthorized to access requested resource"}
            ]})

        if path == f"{base}/zones/{ZONE}" and method == "GET":
            return self._send(200, envelope({"id": ZONE, "name": "demo.test", "status": "active"}))

        if path == f"{base}/zones/{ZONE}/dns_records":
            if method == "GET":
                return self._send(200, envelope([{
                    "id": RECORD, "type": "A", "name": "www.demo.test",
                    "content": "1.2.3.4", "proxied": True, "ttl": 1, "priority": None,
                }], {"page": 1, "total_pages": 1}))
            if method == "POST":
                record = json.loads(body)
                record["id"] = RECORD
                return self._send(200, envelope(record))

        if path == f"{base}/zones/{ZONE}/dns_records/{RECORD}" and method == "DELETE":
            return self._send(200, envelope({"id": RECORD}))

        if path == f"{base}/zones/{ZONE}/dns_records/batch" and method == "POST":
            return self._send(200, envelope({"posts": [], "puts": []}))

        if path == f"{base}/accounts" and method == "GET":
            return self._send(200, envelope([{"id": ACCOUNT, "name": "Demo Account"}]))

        if path == f"{base}/accounts/{ACCOUNT}/cfd_tunnel":
            if method == "GET":
                return self._send(200, envelope([{
                    "id": TUNNEL, "name": "edge", "status": "healthy",
                    "connections": [{"id": "1"}], "created_at": "2026-01-01T00:00:00Z",
                }]))
            if method == "POST":
                data = json.loads(body)
                return self._send(200, envelope({"id": TUNNEL, "name": data["name"]}))

        if path == f"{base}/accounts/{ACCOUNT}/cfd_tunnel/{TUNNEL}/token":
            return self._send(200, envelope("tunnel-token-value"))

        if path == f"{base}/accounts/{ACCOUNT}/storage/kv/namespaces":
            return self._send(200, envelope([{"id": KV_NS, "title": "CACHE"}]))

        if path == f"{base}/accounts/{ACCOUNT}/storage/kv/namespaces/{KV_NS}/values/demo":
            if method == "PUT":
                return self._send(200, envelope(None))
            return self._send(200, None, text="hello-kv", content_type="text/plain")

        if path.startswith(f"{base}/accounts/{ACCOUNT}/workers/scripts"):
            if method == "PUT":
                return self._send(200, envelope({"id": "worker-a", "etag": "abc"}))
            return self._send(200, envelope([{"id": "worker-a", "modified_on": "2026-01-01"}]))

        return self._send(404, {"success": False, "result": None,
                                "errors": [{"code": 7003, "message": f"No route for {path}"}]})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_PUT(self):
        self.handle_any("PUT")

    def do_PATCH(self):
        self.handle_any("PATCH")

    def do_DELETE(self):
        self.handle_any("DELETE")


def start_server():
    global PORT
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    PORT = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def run(*argv, token="test-token"):
    env = {
        **os.environ,
        "CLOUDFLARE_API_BASE": f"http://127.0.0.1:{PORT}/client/v4",
        "CLOUDFLARE_API_TOKEN": token,
        "CLOUDFLARE_REMOTE_CONFIG": str(Path(tempfile.gettempdir()) / "cf-none.json"),
        "HOME": tempfile.gettempdir(),
    }
    return subprocess.run([sys.executable, str(CF), *argv],
                          capture_output=True, text=True, env=env, timeout=60)


FAILED = []


def check(name, condition, detail=""):
    if condition:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}  {detail}")
        FAILED.append(name)


def last_call(method=None):
    for call in reversed(CALLS):
        if method is None or call["method"] == method:
            return call
    return None


def main():
    server = start_server()
    try:
        result = run("verify", "--json")
        check("verify 成功", result.returncode == 0, result.stderr)
        check("verify 带 Bearer 头",
              last_call("GET")["auth"] == "Bearer test-token",
              str(last_call("GET")["auth"]))
        check("verify 返回 JSON",
              json.loads(result.stdout)["result"]["status"] == "active", result.stdout)

        result = run("dns", "add", "--zone", "demo.test", "--type", "A",
                     "--name", "www", "--content", "1.2.3.4", "--proxied", "--json")
        call = last_call("POST")
        payload = json.loads(call["body"]) if call else {}
        check("dns add 成功", result.returncode == 0, result.stderr)
        check("dns add 解析 zone 名到 id", call and call["path"].endswith(f"/zones/{ZONE}/dns_records"),
              call["path"] if call else "no call")
        check("dns add 传 proxied/ttl", payload.get("proxied") is True and payload.get("ttl") == 1,
              str(payload))

        before = len([c for c in CALLS if c["method"] == "DELETE"])
        result = run("dns", "delete", "--zone", "demo.test", "--id", RECORD)
        after = len([c for c in CALLS if c["method"] == "DELETE"])
        check("delete 未加 --yes 被拒绝", result.returncode != 0 and before == after,
              result.stdout + result.stderr)

        before = len([c for c in CALLS if c["method"] == "POST"])
        result = run("dns", "add", "--zone", "demo.test", "--type", "A",
                     "--name", "www", "--content", "5.6.7.8", "--dry-run")
        after = len([c for c in CALLS if c["method"] == "POST"])
        check("dry-run 不发请求", result.returncode == 0 and before == after, result.stderr)
        check("dry-run 打印请求", "[dry-run] POST" in result.stdout, result.stdout)

        result = run("dns", "list", "--zone", "demo.test", "--type", "a", "--json")
        call = last_call("GET")
        check("dns list 成功", result.returncode == 0, result.stderr)
        check("dns list 大写 type 并过滤",
              call["query"].get("type") == ["A"], str(call["query"]))
        check("dns list 输出记录",
              json.loads(result.stdout)["result"][0]["id"] == RECORD, result.stdout)

        result = run("zones", "get", "--zone", BAD_ZONE)
        check("403 退出码为 2", result.returncode == 2, str(result.returncode))
        check("403 带错误码提示", "9109" in result.stderr and "提示" in result.stderr, result.stderr)

        result = run("tunnel", "token", "--account", "Demo Account", "--id", TUNNEL)
        check("tunnel token 输出 token", "tunnel-token-value" in result.stdout, result.stderr)

        result = run("kv", "put", "--account", ACCOUNT, "--namespace", KV_NS,
                     "--key", "demo", "--value", "hello-kv")
        call = last_call("PUT")
        check("kv put 写入原文", result.returncode == 0 and call["body"] == b"hello-kv",
              result.stderr + str(call["body"] if call else b""))

        result = run("kv", "get", "--account", ACCOUNT, "--namespace", KV_NS, "--key", "demo")
        check("kv get 输出值", result.returncode == 0 and result.stdout.strip() == "hello-kv",
              result.stdout + result.stderr)

        worker = Path(tempfile.gettempdir()) / "worker.js"
        worker.write_text("export default { fetch: () => new Response('ok') }\n")
        result = run("workers", "deploy", "--account", ACCOUNT, "--name", "worker-a",
                     "--file", str(worker))
        call = last_call("PUT")
        body = call["body"] if call else b""
        check("workers deploy 成功", result.returncode == 0, result.stderr)
        check("workers deploy 是 multipart + main_module",
              b"main_module" in body and b"worker.js" in body, str(body[:300]))

        result = run("raw", "GET", "/zones", "--json")
        check("raw 透传可用", result.returncode == 0 and ZONE in result.stdout, result.stderr)

        result = run("auth")
        check("auth status 不泄露完整 token",
              "test-token" not in result.stdout and "test…oken" not in result.stdout,
              result.stdout)
    finally:
        server.shutdown()

    print()
    if FAILED:
        print(f"{len(FAILED)} check(s) failed: " + ", ".join(FAILED))
        return 1
    print("所有检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
