"""测试与演示脚本共用的 HTTP 夹具与小工具。"""

import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

# 允许直接 `python3 -I tests/xxx.py` 运行：把仓库根目录与 tests 目录加入 sys.path
_ROOT = Path(__file__).resolve().parent.parent
_HERE = Path(__file__).resolve().parent
for _p in (str(_ROOT), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lifting.app import build_server  # noqa: E402
from lifting.service import MarshallingService  # noqa: E402


class ServerHarness:
    """在后台线程启动真实 HTTP 服务，返回 base_url。"""

    def __init__(self, service: MarshallingService | None = None, host: str = "127.0.0.1", port: int = 0):
        self.server, self.service = build_server(host, port, service)
        self.base_url = f"http://{self.server.server_address[0]}:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "ServerHarness":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)


def request(method: str, url: str, payload: dict | None = None):
    """发起 HTTP 请求，返回 (status_code, json_body)。"""
    data = None
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class FakeClock:
    """可控时钟，配合 MarshallingService(clock=...) 做超时测试。"""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_athletes(spec: list[tuple[str, str, int, int]]) -> list[dict]:
    """spec: [(id, name, lot, opener_weight), ...]"""
    return [
        {"id": aid, "name": name, "lot": lot, "opener_weight": weight}
        for aid, name, lot, weight in spec
    ]
