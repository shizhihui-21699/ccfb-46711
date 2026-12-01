#!/usr/bin/env python3
"""省举重锦标赛赛场编排服务启动入口。

用法:
    python run_server.py                 # 默认 127.0.0.1:8000
    python run_server.py --port 9000
    python run_server.py --host 0.0.0.0 --port 8000

启动后:
    大屏       http://127.0.0.1:8000/
    操作台     http://127.0.0.1:8000/console
    健康检查   http://127.0.0.1:8000/api/health
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 允许从任意工作目录启动：把项目根目录加入 sys.path
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wl.engine import MeetEngine  # noqa: E402
from wl.server import create_server  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="省举重锦标赛赛场编排服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8000, help="监听端口（默认 8000）")
    args = parser.parse_args()

    engine = MeetEngine()
    server = create_server(args.host, args.port, engine)
    actual_port = server.server_address[1]
    print("=" * 64)
    print("  省举重锦标赛 · 赛场编排服务已启动（Python 标准库）")
    print(f"  监听:   http://{args.host}:{actual_port}")
    print(f"  大屏:   http://127.0.0.1:{actual_port}/")
    print(f"  操作台: http://127.0.0.1:{actual_port}/console")
    print(f"  健康:   http://127.0.0.1:{actual_port}/api/health")
    print("  按 Ctrl+C 停止")
    print("=" * 64)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务…")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
