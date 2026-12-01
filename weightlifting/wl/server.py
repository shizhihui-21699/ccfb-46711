"""HTTP 接口层：基于标准库 http.server 的多线程服务。

接口一览（所有请求/响应均为 JSON，除大屏/操作台页面外）：

  GET  /                         大屏页面 (web/screen.html)
  GET  /screen                   大屏页面
  GET  /console                  裁判台/教练申报台演示操作台
  GET  /api/health               健康检查
  GET  /api/meets                比赛列表
  POST /api/meets                创建比赛  {name, config?, athletes:[...]}
  GET  /api/meets/{mid}/state    完整状态快照（会顺带扫尾超时）
  POST /api/meets/{mid}/start    开始比赛（幂等）
  POST /api/meets/{mid}/declarations
        教练改申报 {athlete_id, weight}
  POST /api/meets/{mid}/calls/{cid}/judge
        裁判判定 {result: "success"|"failure", referee?, note?}
  POST /api/meets/{mid}/calls/{cid}/timeout
        宣布超时（按失败推进）
  GET  /api/meets/{mid}/events?limit=
  GET  /api/meets/{mid}/rankings

错误响应统一为 {"error": {"code", "message", "details?"}}，并带对应 HTTP 状态。
"""

from __future__ import annotations

import json
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse, parse_qs

from .engine import MeetEngine, ApiError

WEB_DIR = Path(__file__).resolve().parent / "web"

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
}


def create_server(host: str = "127.0.0.1", port: int = 8000,
                  engine: Optional[MeetEngine] = None) -> ThreadingHTTPServer:
    engine = engine or MeetEngine()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        # 安静一点的访问日志（需要时可注释掉覆盖）
        def log_message(self, fmt: str, *args: Any) -> None:
            try:
                print(f"[http] {self.address_string()} - {fmt % args}")
            except Exception:
                pass

        # ---- 基础响应 ----------------------------------------------------
        def _add_cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

        def _send_bytes(self, body: bytes, status: int = 200,
                        content_type: str = "application/json; charset=utf-8",
                        cache: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self._add_cors()
            if not cache:
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(body, status=status)

        def _send_error(self, err: ApiError) -> None:
            self._send_json({"error": err.to_dict()}, status=err.status)

        def _send_file(self, rel: str) -> None:
            path = (WEB_DIR / rel).resolve()
            # 防目录穿越：必须仍在 WEB_DIR 内
            if WEB_DIR.resolve() not in path.parents and path != WEB_DIR.resolve():
                self._send_json({"error": {"code": "NOT_FOUND",
                                           "message": "页面不存在"}}, 404)
                return
            if not path.is_file():
                self._send_json({"error": {"code": "NOT_FOUND",
                                           "message": f"静态资源缺失: {rel}"}}, 404)
                return
            data = path.read_bytes()
            ctype = _CONTENT_TYPES.get(path.suffix, "application/octet-stream")
            self._send_bytes(data, status=200, content_type=ctype, cache=True)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ApiError(400, "BAD_JSON", f"请求体不是合法 JSON: {exc}")
            if not isinstance(data, dict):
                raise ApiError(400, "BAD_REQUEST", "JSON 顶层必须是对象")
            return data

        # ---- 路由 --------------------------------------------------------
        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self._add_cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)
            try:
                self._route(method, path, query)
            except ApiError as exc:
                # rules.RuleError 是 ApiError 子类，规则校验错误也走这里
                self._send_error(exc)
            except Exception as exc:  # noqa: BLE001 - 服务不能因单个请求崩溃
                traceback.print_exc()
                self._send_json(
                    {"error": {"code": "INTERNAL",
                               "message": f"服务内部错误: {exc}"}}, 500)

        def _route(self, method: str, path: str,
                    query: Dict[str, list]) -> None:
            # 页面
            if method == "GET" and path in ("/", "/screen", "/index.html"):
                self._send_file("screen.html")
                return
            if method == "GET" and path == "/console":
                self._send_file("console.html")
                return

            if path == "/api/health" and method == "GET":
                self._send_json({"ok": True, "service": "wl-orchestrator",
                                 "time": __import__("time").time()})
                return

            if path == "/api/meets":
                if method == "GET":
                    self._send_json({"meets": engine.list_meets()})
                    return
                if method == "POST":
                    payload = self._read_json()
                    meet = engine.create_meet(payload)
                    self._send_json({"ok": True, "meet_id": meet.id,
                                     "state": engine.state(meet.id)}, 201)
                    return
                raise ApiError(405, "METHOD_NOT_ALLOWED", "不支持的方法")

            parts = path.split("/")
            # /api/meets/{mid}/...
            if len(parts) >= 4 and parts[1] == "api" and parts[2] == "meets":
                mid = parts[3]

                if len(parts) == 4 and method == "GET":
                    # /api/meets/{mid} 等价于状态快照
                    self._send_json({"state": engine.state(mid)})
                    return

                if len(parts) == 5 and parts[4] == "state" and method == "GET":
                    self._send_json({"state": engine.state(mid)})
                    return

                if len(parts) == 5 and parts[4] == "start" and method == "POST":
                    engine.start(mid)
                    self._send_json({"ok": True, "state": engine.state(mid)})
                    return

                if len(parts) == 5 and parts[4] == "declarations" \
                        and method == "POST":
                    body = self._read_json()
                    athlete_id = body.get("athlete_id")
                    if not athlete_id:
                        raise ApiError(400, "BAD_REQUEST",
                                       "缺少 athlete_id")
                    if "weight" not in body:
                        raise ApiError(400, "BAD_REQUEST", "缺少 weight")
                    result = engine.update_declaration(
                        mid, str(athlete_id), body.get("weight"))
                    self._send_json(result)
                    return

                if len(parts) == 5 and parts[4] == "events" and method == "GET":
                    limit = None
                    if "limit" in query and query["limit"][0].isdigit():
                        limit = int(query["limit"][0])
                    self._send_json({"events": engine.events(mid, limit)})
                    return

                if len(parts) == 5 and parts[4] == "rankings" and method == "GET":
                    self._send_json({"rankings": engine.rankings(mid)})
                    return

                # /api/meets/{mid}/calls/{cid}/judge|timeout
                if (len(parts) == 7 and parts[4] == "calls"
                        and parts[6] in ("judge", "timeout")):
                    cid = parts[5]
                    if parts[6] == "judge" and method == "POST":
                        body = self._read_json()
                        result = body.get("result")
                        if result not in ("success", "failure"):
                            raise ApiError(400, "BAD_RESULT",
                                           "result 必须是 success 或 failure")
                        out = engine.judge(
                            mid, cid, result,
                            referee=body.get("referee"),
                            note=body.get("note"))
                        self._send_json(out)
                        return
                    if parts[6] == "timeout" and method == "POST":
                        self._send_json(engine.force_timeout(mid, cid))
                        return

            if path.startswith("/api/"):
                raise ApiError(404, "NOT_FOUND", f"接口不存在: {path}")
            # 其它非 API 路径：尝试作为静态文件
            if method == "GET":
                rel = path.lstrip("/") or "screen.html"
                if rel.endswith(".html") or "." not in rel:
                    rel = rel if rel.endswith(".html") else rel + ".html"
                self._send_file(rel)
                return
            raise ApiError(404, "NOT_FOUND", f"路径不存在: {path}")

    server = ThreadingHTTPServer((host, port), Handler)
    server.engine = engine  # type: ignore[attr-defined]
    server.daemon_threads = True
    return server
