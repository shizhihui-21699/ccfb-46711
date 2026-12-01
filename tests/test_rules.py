"""编排规则单元测试：排序、加重、计时、换项、超时、排名边界。

直接运行: python3 -I tests/test_rules.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 直接运行时找到 http_harness

from http_harness import FakeClock, make_athletes  # noqa: E402
from lifting.models import Lift  # noqa: E402
from lifting.service import ConflictError, MarshallingService, ValidationError  # noqa: E402


def build_service(clock=None, normal=60, consecutive=120):
    svc = MarshallingService(clock=clock or FakeClock(), normal_limit=normal,
                             consecutive_limit=consecutive)
    svc.create_session("测试赛", make_athletes([
        ("A001", "甲", 1, 80),
        ("A002", "乙", 2, 75),
        ("A003", "丙", 3, 80),
        ("A004", "丁", 4, 90),
    ]))
    return svc


def queue_ids(svc) -> list[str]:
    return [item["athlete_id"] for item in svc.get_session()["queue"]]


class OrderingTests(unittest.TestCase):
    def test_weight_then_attempt_count_then_lot(self):
        svc = build_service()
        # 初始：75(乙) < 80(甲,lot1) < 80(丙,lot3) < 90(丁)
        self.assertEqual(queue_ids(svc), ["A002", "A001", "A003", "A004"])

        # 乙 75 成功后自动开 76；仍最轻，下一轮还是乙先上
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A002")
        svc.judge("A002", "success")
        self.assertEqual(queue_ids(svc)[0], "A002")
        self.assertEqual(svc.get_session()["queue"][0]["weight"], 76)

        # 乙第二次 76 失败：第三次仍报 76
        svc.call_next()
        svc.judge("A002", "failure")
        # 队列头部现在是 76 的乙（第 3 次），让他打完
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A002")
        svc.judge("A002", "failure")

        # 接下来甲 80（第 1 次）失败：第二次仍报 80，与丙的第 1 次 80 同重量，
        # 试举次数多的排后面 → 丙先于甲
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A001")
        svc.judge("A001", "failure")
        self.assertEqual(queue_ids(svc), ["A003", "A001", "A004"])

    def test_redeclaration_reorders_queue_immediately(self):
        svc = build_service()
        # 丙把 80 加到 85：顺序变为 乙75、甲80、丙85、丁90
        svc.update_declaration("A003", 85)
        self.assertEqual(queue_ids(svc), ["A002", "A001", "A003", "A004"])
        # 乙直接加到 95，沉到队尾
        svc.update_declaration("A002", 95)
        self.assertEqual(queue_ids(svc), ["A001", "A003", "A004", "A002"])

    def test_weight_cannot_decrease_and_locked_cannot_change(self):
        svc = build_service()
        with self.assertRaises(ConflictError) as ctx:
            svc.update_declaration("A002", 70)
        self.assertEqual(ctx.exception.code, "weight_decrease_forbidden")

        svc.call_next()  # 乙被叫号锁定
        with self.assertRaises(ConflictError) as ctx:
            svc.update_declaration("A002", 100)
        self.assertEqual(ctx.exception.code, "attempt_locked")

    def test_cannot_go_below_bar_weight(self):
        svc = build_service()
        # 乙 75 失败后杠铃在 75；甲把 80 降不下去（本来也不能减重），
        # 构造“失败后保重量再被别人超过杠铃”的场景：
        svc.call_next()  # 乙 75
        svc.judge("A002", "failure")  # 乙第二次仍 75
        # 甲想把 80 改到杠铃重量 75：属于减重，必须拒绝
        with self.assertRaises(ConflictError) as ctx:
            svc.update_declaration("A001", 75)
        self.assertEqual(ctx.exception.code, "weight_decrease_forbidden")
        # 乙此时第二次 75 合法且等于杠铃重量
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A002")
        self.assertEqual(svc.bar_weight, 75)


class TimingTests(unittest.TestCase):
    def test_normal_and_consecutive_time_limits(self):
        clock = FakeClock()
        svc = build_service(clock, normal=60, consecutive=120)

        def call_and_judge(aid, result):
            svc.call_next()
            self.assertEqual(svc.current_attempt["athlete_id"], aid)
            svc.judge(aid, result)

        # 乙三次 75 打头：第 2、3 次都是乙连续上场 → 放宽到 120s
        call_and_judge("A002", "failure")
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A002")
        self.assertTrue(svc.current_attempt["consecutive"])
        self.assertEqual(svc.current_attempt["time_limit"], 120)
        svc.judge("A002", "failure")
        svc.call_next()
        self.assertTrue(svc.current_attempt["consecutive"])
        svc.judge("A002", "failure")

        # 乙打完，换人到甲 → 普通 60s
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A001")
        self.assertFalse(svc.current_attempt["consecutive"])
        self.assertEqual(svc.current_attempt["time_limit"], 60)
        svc.judge("A001", "failure")

        # 甲第二次仍 80，且丙也是 80（第 1 次）；同重量次数少的先上 → 丙
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A003")
        self.assertFalse(svc.current_attempt["consecutive"])
        svc.judge("A003", "failure")

        # 现在甲(第2次,80) 与 丙(第2次,80) 同重量同次数，抽签号 1 < 3 → 甲
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A001")
        self.assertFalse(svc.current_attempt["consecutive"])  # 上一位是丙
        svc.judge("A001", "failure")

        # 丙第二次 80（与甲第三次 80 同重量，丙次数少先上）
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A003")
        svc.judge("A003", "failure")

        # 甲第三次 80 vs 丙第三次 80：同重量同次数，抽签号 → 甲
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A001")
        self.assertFalse(svc.current_attempt["consecutive"])  # 上一位丙
        svc.judge("A001", "failure")

        # 丙第三次 80（上一位是甲，非连续）；判定后只剩丙自己，随后丙不会再上场，
        # 改由丁 90 收尾。连续场景已在前面乙/丙的连号中验证。
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A003")
        self.assertFalse(svc.current_attempt["consecutive"])
        svc.judge("A003", "failure")
        svc.call_next()
        self.assertEqual(svc.current_attempt["athlete_id"], "A004")
        self.assertFalse(svc.current_attempt["consecutive"])

    def test_consecutive_resets_when_lift_changes(self):
        clock = FakeClock()
        svc = build_service(clock)
        # 快速打完抓举：全部失败三次即可（重量保持开把）
        for _ in range(12):
            svc.call_next()
            aid = svc.current_attempt["athlete_id"]
            svc.judge(aid, "failure")
        self.assertEqual(svc.phase, Lift.CLEAN_JERK)
        # 挺举第一次叫号不应算连续；换项后杠铃随第一次叫号重新设定
        svc.call_next()
        self.assertFalse(svc.current_attempt["consecutive"])
        self.assertEqual(svc.bar_weight, svc.current_attempt["weight"])

    def test_timeout_auto_failure(self):
        clock = FakeClock()
        svc = build_service(clock, normal=60, consecutive=120)
        svc.call_next()  # 乙
        clock.advance(59)
        self.assertIsNone(svc.check_timeout())
        clock.advance(2)  # 61s > 60s
        updated = svc.check_timeout()
        self.assertIsNotNone(updated)
        self.assertIsNone(svc.current_attempt)
        athlete = svc.athletes["A002"]
        self.assertEqual(athlete.attempts[Lift.SNATCH][0].result, "failure")
        # 超时后已自动排好下一位
        self.assertEqual(updated["queue"][0]["athlete_id"], "A002")

    def test_remaining_seconds_on_snapshot(self):
        clock = FakeClock()
        svc = build_service(clock)
        svc.call_next()
        clock.advance(20)
        active = svc.get_session()["current_attempt"]
        self.assertAlmostEqual(active["remaining_seconds"], 40, places=2)
        self.assertFalse(active["timed_out"])


class PlatformAtomicityTests(unittest.TestCase):
    def test_no_two_athletes_called_simultaneously(self):
        svc = build_service()
        svc.call_next()
        with self.assertRaises(ConflictError) as ctx:
            svc.call_next()
        self.assertEqual(ctx.exception.code, "athlete_already_on_platform")

    def test_judge_must_match_athlete_on_platform(self):
        svc = build_service()
        svc.call_next()  # 乙在台上
        with self.assertRaises(ConflictError) as ctx:
            svc.judge("A001", "success")
        self.assertEqual(ctx.exception.code, "not_on_platform")

    def test_invalid_result_rejected(self):
        svc = build_service()
        svc.call_next()
        with self.assertRaises(ValidationError):
            svc.judge("A002", "maybe")


class PhaseAndRankingTests(unittest.TestCase):
    def test_snatch_to_clean_jerk_openers(self):
        svc = build_service()
        # 每人 3 次全失败（12 次叫号/判定）
        for _ in range(12):
            svc.call_next()
            svc.judge(svc.current_attempt["athlete_id"], "failure")
        self.assertEqual(svc.phase, Lift.CLEAN_JERK)
        # 抓举全失败也必须参加挺举；开把 = 最后抓举重量 + 1
        for athlete in svc.athletes.values():
            cj1 = athlete.attempts[Lift.CLEAN_JERK][0]
            snatch_last = athlete.attempts[Lift.SNATCH][2].weight
            self.assertEqual(cj1.weight, snatch_last + 1)

    def test_full_competition_and_ranking_tie_break(self):
        svc = build_service()
        # 甲：抓 100 成功（后续两次失败），挺 120 成功 → 总分 220
        # 丙：抓 100 成功，挺 120 成功 → 总分 220，但更晚举起 → 名次靠后
        plan = {
            "A001": {Lift.SNATCH: ["success", "failure", "failure"],
                     Lift.CLEAN_JERK: ["success", "failure", "failure"]},
            "A002": {Lift.SNATCH: ["failure", "failure", "failure"],
                     Lift.CLEAN_JERK: ["success", "failure", "failure"]},
            "A003": {Lift.SNATCH: ["success", "failure", "failure"],
                     Lift.CLEAN_JERK: ["success", "failure", "failure"]},
            "A004": {Lift.SNATCH: ["success", "failure", "failure"],
                     Lift.CLEAN_JERK: ["success", "failure", "failure"]},
        }
        # 把申报重量调成目标重量（只加重不减重，从低往高调）
        targets = {
            Lift.SNATCH: {"A001": 100, "A002": 75, "A003": 100, "A004": 95},
            Lift.CLEAN_JERK: {"A001": 120, "A002": 100, "A003": 120, "A004": 110},
        }
        while svc.phase != "finished":
            for aid, weight in targets[svc.phase].items():
                athlete = svc.athletes[aid]
                attempt = athlete.current(svc.phase)
                if attempt and not attempt.called and attempt.weight < weight:
                    svc.update_declaration(aid, weight)
            svc.call_next()
            aid = svc.current_attempt["athlete_id"]
            number = svc.current_attempt["attempt_number"]
            result = plan[aid][svc.phase][number - 1]
            svc.judge(aid, result)

        standings = svc.rankings()["standings"]
        by_id = {row["athlete_id"]: row for row in standings}
        # 甲 220、丙 220、丁 205；乙抓举无成绩垫底
        self.assertEqual(by_id["A001"]["total"], 220)
        self.assertEqual(by_id["A003"]["total"], 220)
        self.assertEqual(by_id["A004"]["total"], 205)
        self.assertIsNone(by_id["A002"]["total"])
        self.assertLess(by_id["A001"]["rank"], by_id["A003"]["rank"])
        self.assertEqual(by_id["A002"]["rank"], 4)

    def test_bar_weight_monotonic_within_lift(self):
        svc = build_service()
        svc.call_next()  # 乙 75
        self.assertEqual(svc.bar_weight, 75)
        svc.judge("A002", "success")  # 乙第二次自动报 76
        svc.call_next()  # 仍是乙，76
        self.assertEqual(svc.bar_weight, 76)
        svc.judge("A002", "failure")
        svc.call_next()  # 乙第三次 76
        svc.judge("A002", "failure")
        svc.call_next()  # 甲 80
        self.assertEqual(svc.bar_weight, 80)
        svc.judge("A001", "failure")
        # 杠铃已到 80：乙已完赛，甲第二次自动申报不得低于 80
        athlete = svc.athletes["A001"]
        self.assertGreaterEqual(athlete.attempts[Lift.SNATCH][1].weight, svc.bar_weight)


if __name__ == "__main__":
    unittest.main(verbosity=2)
