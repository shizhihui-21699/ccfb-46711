#!/usr/bin/env python3
"""编排服务的规则单元测试 + HTTP 集成测试（标准库 unittest，无第三方依赖）。

运行（在 weightlifting/ 目录下）：
    python3 -m unittest discover -s tests -v
或：
    python3 tests/test_service.py
"""

from __future__ import annotations

import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wl import rules  # noqa: E402
from wl.engine import ApiError, Attempt, MeetEngine  # noqa: E402
from wl.server import create_server  # noqa: E402


def roster() -> list[Dict[str, Any]]:
    """三人小赛：丙 90kg 最轻；甲/乙同为 100kg，抽签号乙(1)<甲(3)。"""
    return [
        {"id": "P", "name": "甲", "draw_no": 3, "bodyweight_kg": 70.0,
         "coach": "甲教练", "snatch_open": 100, "cj_open": 120},
        {"id": "Q", "name": "乙", "draw_no": 1, "bodyweight_kg": 70.0,
         "coach": "乙教练", "snatch_open": 100, "cj_open": 120},
        {"id": "R", "name": "丙", "draw_no": 2, "bodyweight_kg": 60.0,
         "coach": "丙教练", "snatch_open": 90, "cj_open": 110},
    ]


def drive_to_finish(engine: MeetEngine, mid: str,
                    result: str = "success") -> Dict[str, Any]:
    for _ in range(200):
        st = engine.state(mid)
        if st["status"] == "finished":
            return st
        cur = st.get("current")
        if cur is None:
            raise AssertionError("比赛运行中但没有当前呼叫")
        engine.judge(mid, cur["id"], result)
    raise AssertionError("比赛未能在 200 步内结束")


# ---------------------------------------------------------------------------
# 纯规则
# ---------------------------------------------------------------------------
class RuleTests(unittest.TestCase):
    def test_order_key_weight_then_attempt_then_draw(self):
        entries = [
            {"weight": 100, "attempt_no": 2, "draw_no": 1},
            {"weight": 90, "attempt_no": 3, "draw_no": 9},   # 最轻 -> 最前
            {"weight": 100, "attempt_no": 1, "draw_no": 5},  # 同重次数少 -> 次
            {"weight": 100, "attempt_no": 1, "draw_no": 2},  # 同重同次抽签小
            {"weight": 100, "attempt_no": 1, "draw_no": 2},
        ]
        ordered = rules.sort_queue(entries)
        keys = [rules.order_key(e) for e in ordered]
        self.assertEqual(keys, [(90, 3, 9), (100, 1, 2), (100, 1, 2),
                                (100, 1, 5), (100, 2, 1)])

    def test_clock_allowance(self):
        cfg = rules.DEFAULT_CONFIG
        self.assertEqual(rules.clock_allowance_seconds(False, cfg), 60)
        self.assertEqual(rules.clock_allowance_seconds(True, cfg), 180)

    def test_weight_coercion_and_range(self):
        cfg = rules.merge_config({})
        self.assertEqual(rules.coerce_weight(100, cfg), 100)
        self.assertEqual(rules.coerce_weight(100.0, cfg), 100)
        for bad in ("100", True, 100.5, 0, 999):
            with self.assertRaises(rules.RuleError):
                rules.coerce_weight(bad, cfg)

    def test_best_successful_first_achievement_seq(self):
        atts = [
            {"no": 1, "weight": 100, "result": "failure", "seq": 1},
            {"no": 2, "weight": 100, "result": "success", "seq": 5},
            {"no": 3, "weight": 100, "result": "success", "seq": 9},
            {"no": 1, "weight": 105, "result": "success", "seq": 12},
        ]
        best = rules.best_successful(atts)
        self.assertEqual(best, {"weight": 105, "seq": 12})
        same = [{"weight": 100, "result": "success", "seq": 9},
                {"weight": 100, "result": "success", "seq": 3}]
        # 输入乱序时仍取最早 seq
        self.assertEqual(rules.best_successful(same)["seq"], 3)
        self.assertIsNone(rules.best_successful(
            [{"weight": 100, "result": "failure", "seq": 1}]))

    def test_total_tie_key_earlier_secured_first(self):
        y = {"total": 240, "total_secured_seq": 20, "draw_no": 2}
        x = {"total": 240, "total_secured_seq": 30, "draw_no": 1}
        z = {"total": 239, "total_secured_seq": 1, "draw_no": 1}
        dnf = {"total": None, "total_secured_seq": None, "draw_no": 1}
        rows = sorted([x, y, z, dnf], key=rules.total_tie_key)
        # 顺序：同分 240 中 Y(seq20) 先于 X(seq30)（抽签号在此不生效）；
        # 然后是总成绩 239 的 Z；无总成绩者最后
        self.assertEqual([r["draw_no"] for r in rows], [2, 1, 1, 1])
        self.assertEqual([r["total_secured_seq"] for r in rows[:2]], [20, 30])
        self.assertIsNone(rows[3]["total"])


# ---------------------------------------------------------------------------
# 引擎（进程内）
# ---------------------------------------------------------------------------
class EngineFlowTests(unittest.TestCase):
    def setUp(self):
        self.engine = MeetEngine()
        self.meet = self.engine.create_meet({"name": "单元测试赛", "athletes": roster()})
        self.mid = self.meet.id

    def test_initial_order_and_natural_consecutive_relaxation(self):
        self.engine.start(self.mid)
        st = self.engine.state(self.mid)
        self.assertEqual(st["current"]["athlete_id"], "R")  # 90kg 最轻
        self.assertEqual(st["current"]["weight"], 90)
        self.assertFalse(st["current"]["consecutive"])
        self.assertEqual(st["current"]["clock_seconds"], 60)

        # 丙第一次成功后，其第 2 次仍申报 90，且他人都 >=100 -> 丙连续上场
        self.engine.judge(self.mid, st["current"]["id"], "success")
        st = self.engine.state(self.mid)
        self.assertEqual(st["current"]["athlete_id"], "R")
        self.assertEqual(st["current"]["attempt_no"], 2)
        self.assertTrue(st["current"]["consecutive"])
        self.assertEqual(st["current"]["clock_seconds"], 180)  # 计时放宽

        self.engine.judge(self.mid, st["current"]["id"], "success")
        st = self.engine.state(self.mid)
        self.assertEqual((st["current"]["athlete_id"], st["current"]["attempt_no"]),
                         ("R", 3))
        self.assertTrue(st["current"]["consecutive"])
        self.assertEqual(st["current"]["clock_seconds"], 180)

        # 丙三次结束后，100kg 同重的甲/乙按抽签号：乙(1) 先
        self.engine.judge(self.mid, st["current"]["id"], "success")
        st = self.engine.state(self.mid)
        self.assertEqual(st["phase"], "snatch")
        self.assertEqual(st["current"]["athlete_id"], "Q")
        self.assertEqual(st["current"]["attempt_no"], 1)
        self.assertFalse(st["current"]["consecutive"])
        self.assertEqual(st["current"]["clock_seconds"], 60)

    def test_declaration_monotonic_and_locked(self):
        self.engine.start(self.mid)
        # 未上场的 P（100kg）不能减重
        with self.assertRaises(ApiError) as cm:
            self.engine.update_declaration(self.mid, "P", 95)
        self.assertEqual(cm.exception.code, "WEIGHT_DECREASE_FORBIDDEN")
        # 相等重量幂等
        out = self.engine.update_declaration(self.mid, "P", 100)
        self.assertFalse(out["changed"])
        # 可以加重，队列即时重算
        out = self.engine.update_declaration(self.mid, "P", 103)
        self.assertTrue(out["changed"])
        p_entry = next(e for e in out["order"] if e["athlete_id"] == "P")
        self.assertEqual(p_entry["weight"], 103)
        # 当前呼叫 R 的重量已锁定，即使报更高也拒绝
        st = self.engine.state(self.mid)
        with self.assertRaises(ApiError) as cm2:
            self.engine.update_declaration(self.mid, "R", 95)
        self.assertEqual(cm2.exception.code, "CALL_WEIGHT_LOCKED")
        # 未知运动员 / 未知比赛
        with self.assertRaises(ApiError) as cm3:
            self.engine.update_declaration(self.mid, "NOPE", 100)
        self.assertEqual(cm3.exception.status, 404)
        with self.assertRaises(ApiError) as cm4:
            self.engine.state("M_NO_SUCH")
        self.assertEqual(cm4.exception.code, "MEET_NOT_FOUND")

    def test_declaration_window_expiry(self):
        eng = MeetEngine()
        m = eng.create_meet({
            "name": "时限测试",
            "config": {"declaration_window_seconds": 0.2},
            "athletes": roster()})
        eng.start(m.id)
        time.sleep(0.35)
        # P 不是当前呼叫（当前是 R），但其申报时限已过
        with self.assertRaises(ApiError) as cm:
            eng.update_declaration(m.id, "P", 105)
        self.assertEqual(cm.exception.code, "DECLARATION_WINDOW_EXPIRED")

    def test_duplicate_judge_rejected_and_unique_slots(self):
        self.engine.start(self.mid)
        st = self.engine.state(self.mid)
        cid = st["current"]["id"]
        self.engine.judge(self.mid, cid, "success")
        with self.assertRaises(ApiError) as cm:
            self.engine.judge(self.mid, cid, "failure")
        self.assertEqual(cm.exception.code, "CALL_ALREADY_JUDGED")

        final = drive_to_finish(self.engine, self.mid)
        self.assertEqual(final["status"], "finished")
        self.assertEqual(len(final["calls"]), 18)  # 3 人 × 2 项 × 3 次
        slots = [(c["athlete_id"], c["lift"], c["attempt_no"]) for c in final["calls"]]
        self.assertEqual(len(slots), len(set(slots)))
        # 所有人全部成功且每次按默认重复申报 -> 最佳=开场重量
        totals = {r["athlete_id"]: r["total"] for r in final["rankings"]["total"]}
        self.assertEqual(totals["P"], 100 + 120)
        self.assertEqual(totals["Q"], 100 + 120)
        self.assertEqual(totals["R"], 90 + 110)

    def test_timeout_advances_and_sweep(self):
        eng = MeetEngine()
        m = eng.create_meet({
            "name": "超时测试",
            "config": {"clock_normal_seconds": 1,
                       "clock_consecutive_seconds": 2,
                       "declaration_window_seconds": 3600},
            "athletes": roster()})
        eng.start(m.id)
        first_id = eng.state(m.id)["current"]["id"]
        # 显式超时接口
        out = eng.force_timeout(m.id, first_id)
        self.assertEqual(out["call"]["reason"], "timeout")
        self.assertEqual(out["call"]["result"], "failure")
        self.assertIsNotNone(out["next_call"])
        # 再等超过常规计时，state 轮询应自动扫尾
        time.sleep(1.2)
        st = eng.state(m.id)
        # C0002 是丙连续第 2 次（放宽 2s），这里 sleep 1.2 不会让它超时；
        # 但 C0001 已被显式结算。验证没有遗留 active 的超时呼叫即可。
        for c in st["calls"]:
            if c["status"] == "active" and c["remaining_seconds"] is not None:
                self.assertGreater(c["remaining_seconds"], -0.01)
        drive_to_finish(eng, m.id)
        final = eng.state(m.id)
        timeout_calls = [c for c in final["calls"] if c.get("reason") == "timeout"]
        self.assertGreaterEqual(len(timeout_calls), 1)

    def test_sweep_auto_timeout_on_poll(self):
        eng = MeetEngine()
        m = eng.create_meet({
            "name": "自动扫尾测试",
            "config": {"clock_normal_seconds": 1,
                       "clock_consecutive_seconds": 1,
                       "declaration_window_seconds": 3600},
            "athletes": roster()})
        eng.start(m.id)
        c1 = eng.state(m.id)["current"]["id"]
        time.sleep(1.3)
        st = eng.state(m.id)  # 这次 GET 触发 sweep：C0001 超时并立刻呼叫 C0002
        self.assertEqual(st["calls"][0]["id"], c1)
        self.assertEqual(st["calls"][0]["reason"], "timeout")
        self.assertEqual(st["current"]["id"], "C0002")
        drive_to_finish(eng, m.id)

    def test_total_tie_earlier_secured_wins_end_to_end_ranking(self):
        eng = MeetEngine()
        m = eng.create_meet({"name": "同分裁定", "athletes": [
            {"id": "X", "name": "同分甲", "draw_no": 1,
             "snatch_open": 100, "cj_open": 140},
            {"id": "Y", "name": "同分乙", "draw_no": 2,
             "snatch_open": 101, "cj_open": 139},
        ]})
        with eng._lock:
            # 直接构造受控的成功记录，制造总成绩同为 240：
            # X: 抓100(seq10) + 挺140(seq30)，总成绩在 seq30 才确定
            # Y: 抓101(seq12) + 挺139(seq20)，总成绩在 seq20 确定 -> Y 先举起
            m.athletes["X"].attempts["snatch"].append(
                Attempt(1, 100, "success", 10, time.time()))
            m.athletes["X"].attempts["clean_jerk"].append(
                Attempt(1, 140, "success", 30, time.time()))
            m.athletes["Y"].attempts["snatch"].append(
                Attempt(1, 101, "success", 12, time.time()))
            m.athletes["Y"].attempts["clean_jerk"].append(
                Attempt(1, 139, "success", 20, time.time()))
            ranks = eng._rankings_locked(m)
        order = [r["athlete_id"] for r in ranks["total"]]
        self.assertEqual(order, ["Y", "X"])
        self.assertTrue(ranks["total"][0]["tied_with_previous"] is False)
        self.assertTrue(ranks["total"][1]["tied_with_previous"] is True)

    def test_create_validation(self):
        eng = MeetEngine()
        with self.assertRaises(ApiError) as cm:
            eng.create_meet({"name": "空", "athletes": []})
        self.assertEqual(cm.exception.code, "NO_ATHLETES")
        with self.assertRaises(ApiError) as cm2:
            eng.create_meet({"athletes": [
                {"id": "a", "name": "甲", "draw_no": 1,
                 "snatch_open": 100, "cj_open": 120},
                {"id": "b", "name": "乙", "draw_no": 1,
                 "snatch_open": 100, "cj_open": 120}]})
        self.assertEqual(cm2.exception.code, "DUP_DRAW_NO")
        with self.assertRaises(ApiError) as cm3:
            eng.create_meet({"athletes": [
                {"id": "a", "name": "甲", "draw_no": 1,
                 "snatch_open": "heavy", "cj_open": 120}]})
        self.assertEqual(cm3.exception.code, "INVALID_WEIGHT")


# ---------------------------------------------------------------------------
# HTTP 集成
# ---------------------------------------------------------------------------
class HttpIntegrationTests(unittest.TestCase):
    server = None
    thread = None
    base = ""

    @classmethod
    def setUpClass(cls):
        cls.engine = MeetEngine()
        cls.server = create_server("127.0.0.1", 0, cls.engine)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def req(self, method: str, path: str, payload: Any = None
            ) -> Tuple[int, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data,
                                         headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            exc.close()
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"raw": raw}
            return exc.code, body

    def test_01_health_and_pages(self):
        status, body = self.req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        for page, marker in (("/", "现场大屏"), ("/console", "裁判台")):
            with urllib.request.urlopen(self.base + page, timeout=10) as resp:
                html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn(marker, html)

    def test_02_full_http_meet_and_error_codes(self):
        status, body = self.req("POST", "/api/meets",
                                 {"name": "HTTP集成赛", "athletes": roster(),
                                  "config": {"declaration_window_seconds": 3600}})
        self.assertEqual(status, 201, body)
        mid = body["meet_id"]
        status, _ = self.req("POST", f"/api/meets/{mid}/start", {})
        self.assertEqual(status, 200)

        status, body = self.req("POST", f"/api/meets/{mid}/declarations",
                                {"athlete_id": "P", "weight": 90})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "WEIGHT_DECREASE_FORBIDDEN")

        status, body = self.req("POST", f"/api/meets/{mid}/declarations",
                                {"athlete_id": "P", "weight": "abc"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "INVALID_WEIGHT")

        status, body = self.req("GET", f"/api/meets/{mid}/state")
        self.assertEqual(status, 200)
        cur = body["state"]["current"]
        self.assertEqual(cur["athlete_id"], "R")

        # 完整跑完全场
        for _ in range(50):
            status, body = self.req("GET", f"/api/meets/{mid}/state")
            st = body["state"]
            if st["status"] == "finished":
                break
            cid = st["current"]["id"]
            status, body = self.req(
                "POST", f"/api/meets/{mid}/calls/{cid}/judge",
                {"result": "success", "referee": "HTTP裁判"})
            self.assertEqual(status, 200, body)
        self.assertEqual(st["status"], "finished")
        self.assertEqual(len(st["calls"]), 18)

        status, body = self.req("GET", f"/api/meets/{mid}/rankings")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["rankings"]["total"]), 3)

        status, _ = self.req("GET", "/api/meets/M_NOT_EXIST/state")
        self.assertEqual(status, 404)

    def test_03_concurrent_judge_same_call(self):
        status, body = self.req("POST", "/api/meets",
                                 {"name": "并发判定赛", "athletes": roster(),
                                  "config": {"clock_normal_seconds": 600,
                                             "declaration_window_seconds": 3600}})
        mid = body["meet_id"]
        self.req("POST", f"/api/meets/{mid}/start", {})
        st = self.req("GET", f"/api/meets/{mid}/state")[1]["state"]
        cid = st["current"]["id"]

        barrier = threading.Barrier(2)
        results = []

        def judge(result: str):
            barrier.wait()
            code, b = self.req(
                "POST", f"/api/meets/{mid}/calls/{cid}/judge",
                {"result": result})
            results.append((code, (b or {}).get("error", {}).get("code")))

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(judge, "success")
            f2 = pool.submit(judge, "failure")
            f1.result(timeout=15)
            f2.result(timeout=15)

        codes = sorted(c for c, _ in results)
        self.assertEqual(codes, [200, 409], results)
        dup = [c for c, code in results if code == "CALL_ALREADY_JUDGED"]
        self.assertEqual(len(dup), 1)

        # 收尾
        for _ in range(50):
            st = self.req("GET", f"/api/meets/{mid}/state")[1]["state"]
            if st["status"] == "finished":
                break
            c = st["current"]
            self.req("POST", f"/api/meets/{mid}/calls/{c['id']}/judge",
                     {"result": "success"})
        self.assertEqual(st["status"], "finished")


if __name__ == "__main__":
    unittest.main(verbosity=2)
