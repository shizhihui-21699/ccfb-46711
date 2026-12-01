"""端到端测试 2：并发改申报与并发叫号。

场景：
- 4 个教练线程同时不停改各自队员的申报重量；
- 1 个大屏轮询线程，每次拿到队列都校验排序不变量与“台上唯一”；
- 主线程推进比赛（叫号→判定），并在多人同时 call-next 时验证只有一人成功；
- 所有减重/锁定请求都必须被规则拒绝（409），不能出现脏状态。

直接运行: python3 -I tests/test_concurrent_http.py
"""

import random
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 直接运行时找到 http_harness

from http_harness import ServerHarness, make_athletes, request  # noqa: E402
from lifting.models import Lift  # noqa: E402


class ConcurrentHttpTest(unittest.TestCase):
    def test_concurrent_redeclarations(self):
        rng = random.Random(42)
        stop = threading.Event()
        errors: list[str] = []
        invariant_breaches: list[str] = []

        with ServerHarness() as h:
            base = h.base_url
            athletes = make_athletes([
                ("A001", "甲", 1, 70),
                ("A002", "乙", 2, 72),
                ("A003", "丙", 3, 74),
                ("A004", "丁", 4, 76),
            ])
            st, _ = request("POST", f"{base}/sessions",
                            {"name": "并发测试赛", "athletes": athletes})
            self.assertEqual(st, 200)

            def check_invariants(screen: dict):
                # 1) 队列始终严格按 (重量, 试举次数, 抽签号) 排序
                keys = [(q["weight"], q["attempt_number"], q["lot"]) for q in screen["up_next"]]
                if keys != sorted(keys):
                    invariant_breaches.append(f"队列乱序: {keys}")
                # 2) 台上最多一人，且台上的人不出现在等待队列
                active = screen["current_attempt"]
                if active:
                    ids = [q["athlete_id"] for q in screen["up_next"]]
                    if active["athlete_id"] in ids:
                        invariant_breaches.append("台上运动员同时出现在等待队列")
                # 3) 队列重量不得低于杠铃当前重量
                if screen["bar_weight"] is not None:
                    for q in screen["up_next"]:
                        if q["weight"] < screen["bar_weight"]:
                            invariant_breaches.append(
                                f"队列重量 {q['weight']} 低于杠铃 {screen['bar_weight']}")

            # --- 教练线程：随机加重，偶尔尝试减重（必须被 409 拒绝）---
            def coach(athlete_id: str, seed: int):
                local = random.Random(seed)
                while not stop.is_set():
                    st, session = request("GET", f"{base}/session")
                    if session["phase"] == "finished":
                        return
                    target = next((q for q in session["queue"]
                                   if q["athlete_id"] == athlete_id), None)
                    if target is None:
                        stop.wait(0.01)
                        continue
                    if local.random() < 0.8:
                        weight = target["weight"] + local.choice([1, 1, 2, 5])
                        expected = 200
                    else:
                        weight = max(1, target["weight"] - local.choice([1, 5]))
                        expected = 409
                    st, resp = request(
                        "POST",
                        f"{base}/athletes/{athlete_id}/declaration",
                        {"weight": weight},
                    )
                    if st != expected:
                        # 锁定导致的 409 对加重请求也是合法响应
                        if st == 409 and resp["error"] in ("attempt_locked", "weight_decrease_forbidden",
                                                           "below_bar_weight"):
                            continue
                        errors.append(f"教练 {athlete_id} 改 {weight}kg 返回 {st}: {resp}")
                    elif st == 200:
                        check_invariants(resp and {"up_next": resp["queue"],
                                                   "current_attempt": resp["current_attempt"],
                                                   "bar_weight": resp["bar_weight"]})

            # --- 大屏线程：高频轮询，全程检查不变量 ---
            def big_screen():
                while not stop.is_set():
                    st, screen = request("GET", f"{base}/screen")
                    if st != 200:
                        errors.append(f"大屏轮询失败: {st}")
                        continue
                    check_invariants(screen)
                    stop.wait(0.005)

            threads = [threading.Thread(target=coach, args=(aid, 100 + i), daemon=True)
                       for i, aid in enumerate(["A001", "A002", "A003", "A004"])]
            threads.append(threading.Thread(target=big_screen, daemon=True))
            for t in threads:
                t.start()

            # --- 主线程推进整场比赛，其间插入并发叫号仲裁 ---
            calls = 0
            while True:
                st, session = request("GET", f"{base}/session")
                if session["phase"] == "finished":
                    break

                # 并发叫号：5 个线程同时 POST /call-next，必须恰好 1 个成功
                results: list[tuple[int, dict]] = []
                barrier = threading.Barrier(5)

                def concurrent_call():
                    barrier.wait()
                    results.append(request("POST", f"{base}/call-next", {}))

                callers = [threading.Thread(target=concurrent_call, daemon=True) for _ in range(5)]
                for t in callers:
                    t.start()
                for t in callers:
                    t.join()
                ok = [r for r in results if r[0] == 200]
                rejected = [r for r in results if r[0] == 409]
                self.assertEqual(len(ok), 1, f"并发叫号成功数应为 1，实际: {results}")
                self.assertEqual(len(rejected), 4)

                active = ok[0][1]["current_attempt"]
                calls += 1

                # 给教练线程一点并发改申报的窗口（改台上这位会被锁定拒绝）
                stop.wait(0.02)

                result = "success" if rng.random() < 0.6 else "failure"
                st, resp = request("POST", f"{base}/judge",
                                   {"athlete_id": active["athlete_id"], "result": result})
                self.assertEqual(st, 200, resp)

            stop.set()
            for t in threads:
                t.join(timeout=5)

            self.assertEqual(errors, [])
            self.assertEqual(invariant_breaches, [])
            self.assertEqual(calls, 4 * 2 * 3)  # 4 人 × 2 项 × 3 次

            # 终态校验：每人 6 次试举全部有判定
            st, session = request("GET", f"{base}/session")
            self.assertEqual(session["phase"], "finished")
            for athlete in session["athletes"]:
                for lift in Lift.all():
                    self.assertEqual(len(athlete["attempts"][lift]), 3)
                    self.assertTrue(all(a["result"] in ("success", "failure")
                                        for a in athlete["attempts"][lift]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
