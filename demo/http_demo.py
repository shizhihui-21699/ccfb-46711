"""命令行演示：在真实 HTTP 服务上跑一小段比赛并打印大屏画面。

用法:
    python3 -I demo/http_demo.py            # 默认 127.0.0.1:8000
    PORT=8123 python3 -I demo/http_demo.py

演示内容：建赛 → 教练改申报（含被拒绝的减重请求）→ 叫号 → 判定 →
连续上场计时放宽 → 超时自动判负 → 查看排名。
"""

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BASE = "http://127.0.0.1:8000"  # 实际地址在 main() 中按 PORT 环境变量/参数重写


def call(method: str, path: str, payload: dict | None = None):
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def show_screen():
    _, screen = call("GET", "/screen")
    print(f"\n===== 大屏 | {screen['name']} | 阶段: {screen['phase']} "
          f"| 杠铃: {screen['bar_weight']}kg =====")
    active = screen["current_attempt"]
    if active:
        print(f"  台上: {active['name']} 第{active['attempt_number']}次 "
              f"{active['weight']}kg  剩余 {active['remaining_seconds']}s "
              f"({'连续上场' if active['consecutive'] else '普通上场'})")
    else:
        print("  台上: 空")
    print("  等候: " + " | ".join(
        f"{q['position']}.{q['name']} {q['weight']}kg(第{q['attempt_number']}次,lot{q['lot']})"
        for q in screen["up_next"]) or "  等候: 空")


def main():
    global BASE
    port = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PORT", "8000")
    BASE = f"http://127.0.0.1:{port}"
    print(f"连接 {BASE}")
    _, body = call("POST", "/sessions", {
        "name": "省举重锦标赛演示",
        "athletes": [
            {"id": "A1", "name": "甲", "lot": 1, "opener_weight": 80},
            {"id": "A2", "name": "乙", "lot": 2, "opener_weight": 75},
            {"id": "A3", "name": "丙", "lot": 3, "opener_weight": 75},
        ],
    })
    print("建赛完成，初始队列:", [(q["name"], q["weight"]) for q in body["queue"]])

    # 教练台：合法加重 + 非法减重
    st, resp = call("POST", "/athletes/A1/declaration", {"weight": 88})
    print("甲加重到 88kg ->", st, "队列:", [(q["name"], q["weight"]) for q in resp["queue"]])
    st, resp = call("POST", "/athletes/A2/declaration", {"weight": 70})
    print("乙试图减到 70kg ->", st, resp["error"], ":", resp["message"])

    # 叫号 + 判定（乙 75 成功，自动开 76）
    st, resp = call("POST", "/call-next")
    show_screen()
    first = resp["current_attempt"]
    print("判定乙 75kg: 成功，系统自动为乙开第二次申报 76kg")
    call("POST", "/judge", {"athlete_id": first["athlete_id"], "result": "success"})

    # 让丙、甲都加到 76 以上且试举次数更多，乙(76,第2次)仍最轻 → 乙连续上场
    call("POST", "/athletes/A3/declaration", {"weight": 80})
    call("POST", "/athletes/A1/declaration", {"weight": 90})

    st, resp = call("POST", "/call-next")
    active = resp["current_attempt"]
    print(f"\n再次叫号: {active['name']} {active['weight']}kg，"
          f"连续={active['consecutive']}，限时 {active['time_limit']}s（连续上场放宽）")
    show_screen()

    # 演示超时：不判定，等 tick 自动记失败（演示服务默认 60s，这里只展示接口行为）
    print("\n超时巡检接口（未超时）:", call("POST", "/tick")[1])
    print("判定:", active["name"], "失败")
    call("POST", "/judge", {"athlete_id": active["athlete_id"], "result": "failure"})

    st, ranking = call("GET", "/rankings")
    print("\n当前排名:")
    for row in ranking["standings"]:
        total = "无总成绩" if row["total"] is None else f"总成绩 {row['total']}kg"
        print(f"  {row['rank']}. {row['name']} 抓{row['best_snatch']} "
              f"挺{row['best_clean_jerk']} {total}")

    print("\n演示结束（服务仍在运行，可继续用 curl 交互）")


if __name__ == "__main__":
    main()
