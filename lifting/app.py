"""HTTP 接口层（仅标准库 http.server，线程化）。

路由：
    POST   /sessions                     创建比赛
    GET    /session                      比赛全量快照（裁判台/申报台用）
    GET    /screen                       大屏视图（台上信息 + 后续序列 + 排名）
    GET    /rankings                     排名
    POST   /athletes/<id>/declaration    教练改申报  {"weight": 100}
    POST   /call-next                    裁判台叫下一位
    POST   /judge                        裁判台判定  {"athlete_id": "A001", "result": "success"}
    POST   /tick                         超时巡检（超时自动记失败），无超时返回空
    GET    /healthz                      健康检查
"""

from __future__ import annotations

import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# 兼容 `python -m lifting.app` 与 `python lifting/app.py` 两种启动方式
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from lifting.service import (  # noqa: E402
        ConflictError,
        MarshallingService,
        NotFoundError,
        ServiceError,
        ValidationError,
    )
else:
    from .service import (
        ConflictError,
        MarshallingService,
        NotFoundError,
        ServiceError,
        ValidationError,
    )

_DECLARATION_RE = re.compile(r"^/athletes/([^/]+)/declaration$")


def make_handler(service: MarshallingService):
    class Handler(BaseHTTPRequestHandler):
        server_version = "LiftingMarshalling/1.0"

        def log_message(self, fmt, *args):  # 静默默认访问日志，事件流已在 /session 中
            return

        # ------------------------------------------------------------ 基础
        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise ValidationError("请求体不是合法 JSON")
            if not isinstance(data, dict):
                raise ValidationError("请求体必须是 JSON 对象")
            return data

        def _handle(self, fn, *args):
            try:
                result = fn(*args)
            except ServiceError as exc:
                self._send_json(exc.http_status, exc.to_dto())
            except (TypeError, KeyError) as exc:
                self._send_json(400, {"error": "invalid_request", "message": str(exc)})
            else:
                self._send_json(200, result)

        # ------------------------------------------------------------ 路由
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._send_json(200, {"status": "ok"})
            elif path == "/session":
                self._handle(service.get_session)
            elif path == "/screen":
                self._handle(service.get_screen)
            elif path == "/rankings":
                self._handle(service.rankings)
            else:
                self._send_json(404, {"error": "not_found", "message": f"无此路由: {path}"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            try:
                data = self._read_json()
            except ValidationError as exc:
                self._send_json(exc.http_status, exc.to_dto())
                return

            if path == "/sessions":
                self._handle(service.create_session, data.get("name", ""), data.get("athletes", []))
                return
            if path == "/call-next":
                self._handle(service.call_next)
                return
            if path == "/judge":
                self._handle(service.judge, data.get("athlete_id", ""), data.get("result", ""))
                return
            if path == "/tick":
                result = service.check_timeout()
                self._send_json(200, result or {"timed_out": False})
                return

            match = _DECLARATION_RE.match(path)
            if match:
                self._handle(service.update_declaration, match.group(1), data.get("weight"))
                return

            self._send_json(404, {"error": "not_found", "message": f"无此路由: {path}"})

    return Handler


def build_server(host: str = "127.0.0.1", port: int = 8000, service: MarshallingService | None = None):
    service = service or MarshallingService()
    return ThreadingHTTPServer((host, port), make_handler(service)), service


def main():
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    server, _ = build_server(host, port)
    print(f"举重赛场编排服务已启动: http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
