"""端到端测试 1：通过真实 HTTP 接口模拟整场比赛。

覆盖：
- 创建会话 → 抓举 3 轮 → 自动转挺举 → 挺举 3 轮 → 比赛结束；
- 全程轮询 /screen 校验队列有序（重量↑、次数↑、抽签号↑）；
- 教练随机加重、裁判按概率判成功/失败；
- 校验每人试举次数、重量单调、排名与总成绩。

直接运行: python3 -I tests/test_full_match_http.py
"""

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 直接运行时找到 http_harness

from http_harness import ServerHarness, make_athletes, request  # noqa: E402
from lifting.models import ATTEMPTS_PER_LIFT, Lift  # noqa: E402


def assert_queue_ordered(test: unittest.TestCase, queue: list[dict]):
    keys = [(q["weight"], q["attempt_number"], q["lot"]) for q in queue]
    test.assertEqual(keys, sorted(keys), f"队列未按规则排序: {keys}")


class FullMatchHttpTest(unittest.TestCase):
    def test_full_match_over_http(self):
        rng = random.Random(20261202)
        with ServerHarness() as h:
            base = h.base_url
            athletes = make_athletes([
                ("A001", "陈一", 1, 70),
                ("A002", "黄二", 2, 75),
                ("A003", "张三", 3, 70),
                ("A004", "李四", 4, 85),
                ("A005", "王五", 5, 80),
                ("A006", "赵六", 6, 78),
            ])
            status, body = request("POST", f"{base}/sessions",
                                   {"name": "省举重锦标赛男子组", "athletes": athletes})
            self.assertEqual(status, 200)
            self.assertEqual(body["phase"], Lift.SNATCH)

            history: dict[str, list[dict]] = {a["id"]: [] for a in athletes}
            call_count = 0

            while True:
                status, screen = request("GET", f"{base}/screen")
                self.assertEqual(status, 200)
                if screen["phase"] == "finished":
                    break
                assert_queue_ordered(self, screen["up_next"])

                # 教练台：给尚未叫号的队员随机加重（演示规定时限内改申报）
                status, session = request("GET", f"{base}/session")
                for item in session["queue"]:
                    if rng.random() < 0.25:
                        new_weight = item["weight"] + rng.choice([1, 2, 5])
                        st, resp = request(
                            "POST",
                            f"{base}/athletes/{item['athlete_id']}/declaration",
                            {"weight": new_weight},
                        )
                        self.assertEqual(st, 200, resp)
                        assert_queue_ordered(self, resp["queue"])

                # 裁判台叫号
                st, called = request("POST", f"{base}/call-next", {})
                self.assertEqual(st, 200, called)
                active = called["current_attempt"]
                self.assertIsNotNone(active)
                call_count += 1
                history[active["athlete_id"]].append({
                    "lift": active["lift"],
                    "number": active["attempt_number"],
                    "weight": active["weight"],
                })

                # 大屏在叫号后立即能看到台上选手，且队列里不再有他
                st, screen = request("GET", f"{base}/screen")
                self.assertEqual(screen["current_attempt"]["athlete_id"], active["athlete_id"])
                self.assertNotIn(active["athlete_id"],
                                 [q["athlete_id"] for q in screen["up_next"]])

                # 同一时刻再叫一次必须被拒绝（不能两人同时上场）
                st, resp = request("POST", f"{base}/call-next", {})
                self.assertEqual(st, 409)
                self.assertEqual(resp["error"], "athlete_already_on_platform")

                # 裁判判定（成功率随重量提高而下降）
                success = rng.random() < max(0.3, 0.9 - active["weight"] / 200)
                st, resp = request("POST", f"{base}/judge", {
                    "athlete_id": active["athlete_id"],
                    "result": "success" if success else "failure",
                })
                self.assertEqual(st, 200, resp)
                self.assertIsNone(resp["current_attempt"])  # 判定后台上立即清空
                assert_queue_ordered(self, resp["queue"])

            # 6 人 × 2 项 × 3 次 = 36 次试举
            self.assertEqual(call_count, 6 * 2 * ATTEMPTS_PER_LIFT)
            for aid, items in history.items():
                self.assertEqual(len(items), 6)
                # 每个项目内重量只增不减
                for lift in Lift.all():
                    weights = [i["weight"] for i in items if i["lift"] == lift]
                    self.assertEqual(weights, sorted(weights))
                    self.assertEqual([i["number"] for i in items if i["lift"] == lift],
                                     [1, 2, 3])

            # 排名接口：有总成绩者按总成绩/先举起排序，无总成绩者垫底
            st, ranking = request("GET", f"{base}/rankings")
            self.assertEqual(st, 200)
            self.assertEqual(len(ranking["standings"]), 6)
            ranked = [r for r in ranking["standings"] if r["total"] is not None]
            unranked = [r for r in ranking["standings"] if r["total"] is None]
            totals = [r["total"] for r in ranked]
            self.assertEqual(totals, sorted(totals, reverse=True))
            self.assertEqual([r["rank"] for r in ranking["standings"]], list(range(1, 7)))
            if len(ranked) >= 2:
                self.assertLess(ranked[0]["rank"], ranked[-1]["rank"])
            self.assertTrue(all(r["rank"] > len(ranked) for r in unranked))

            # 健康检查
            st, resp = request("GET", f"{base}/healthz")
            self.assertEqual((st, resp["status"]), (200, "ok"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
