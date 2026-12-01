#!/usr/bin/env python3
"""并发改申报专项测试（通过 HTTP 打真实服务）。

覆盖题目点名的难点：
  1. 几个教练同时改申报 -> 服务端锁内串行应用、队列立刻重排，
     所有响应之后 GET 到的 order 与最终申报严格符合规则排序；
  2. 多个线程同时给“同一个运动员”加重（不同目标重量）->
     单调不减规则下最终申报必为所有提交重量的最大值，且服务无 5xx；
  3. 裁判线程持续判定、8 个教练线程持续并发改报，整场 12 人 × 6 次
     试举跑完，期间任意时刻最多一个活跃呼叫；
  4. 两个裁判同时判定同一个呼叫 -> 恰好一个成功、一个 409 已判定，
     绝不产生重复结算/重复下一位；
  5. 结束后用事件快照独立复核每条呼叫链与最终排名。

退出码 0 表示全部断言通过。

用法：
  python3 scripts/test_concurrent.py
  python3 scripts/test_concurrent.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from demo_common import (  # noqa: E402
    ApiError, Client, build_athletes, strip_internal, start_server,
    verify_call_chain, verify_final_rankings, write_report,
)

EXPECTED_REJECT_CODES = {
    "WEIGHT_DECREASE_FORBIDDEN",   # 并发下基于旧快照提交了低于最新前沿的重量
    "CALL_WEIGHT_LOCKED",          # 读取后该槽位恰好被呼叫冻结
    "DECLARATION_WINDOW_EXPIRED",
    "NO_PENDING_ATTEMPT",
    "WEIGHT_OUT_OF_RANGE",         # 风暴中超出赛事重量上限（服务正确拒绝，非 5xx）
    "BAD_WEIGHT_INCREMENT",
}

# 教练风暴自行封顶，避免把申报重量无限抬到服务上限之外
STORM_WEIGHT_CEILING = 220


class Recorder:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ok_updates = 0
        self.changed_updates = 0
        self.reject_codes: Dict[str, int] = {}
        self.server_errors: List[str] = []
        self.transport_errors: List[str] = []
        self.judge_ok = 0
        self.judge_dup = 0
        self.monitor_violations: List[str] = []
        self.poll_count = 0

    def note_update(self, ok: bool, changed: bool = False,
                    err: Optional[ApiError] = None) -> None:
        with self.lock:
            if ok:
                self.ok_updates += 1
                if changed:
                    self.changed_updates += 1
            elif err is not None:
                if err.status >= 500:
                    self.server_errors.append(f"申报 5xx: {err}")
                elif err.code == "CONNECTION_ERROR":
                    self.transport_errors.append(str(err))
                else:
                    self.reject_codes[err.code] = self.reject_codes.get(err.code, 0) + 1

    def note_judge(self, ok: bool, err: Optional[ApiError] = None) -> None:
        with self.lock:
            if ok:
                self.judge_ok += 1
            elif err is not None and err.code == "CALL_ALREADY_JUDGED":
                self.judge_dup += 1
            elif err is not None:
                self.server_errors.append(f"判定异常: {err}")


def wait_meet_finished(client: Client, mid: str, timeout: float = 90) -> Dict[str, Any]:
    deadline = time.time() + timeout
    st = None
    while time.time() < deadline:
        st = client.state(mid)
        if st["status"] == "finished":
            return st
        time.sleep(0.05)
    raise TimeoutError(f"比赛 {mid} 未在 {timeout}s 内结束")


def phase_barrier_burst(client: Client, mid: str, rec: Recorder,
                        failures: List[str]) -> None:
    """阶段 A：10 个教练在同一瞬间各改一名不同等待运动员的申报。"""
    st = client.state(mid)
    waiting = [e for e in st["order"] if not e["is_calling"]]
    targets = waiting[:10]
    if len(targets) < 5:
        failures.append(f"阶段A 等待队列不足: {len(targets)}")
        return
    barrier = threading.Barrier(len(targets))
    results: List[Dict[str, Any]] = []
    res_lock = threading.Lock()

    def worker(e: Dict[str, Any]) -> None:
        new_w = int(e["weight"]) + 10  # 统一加 10kg，目标互不相同
        barrier.wait()
        try:
            resp = client.declare(mid, e["athlete_id"], new_w)
            rec.note_update(True, bool(resp.get("changed")))
            with res_lock:
                results.append({"athlete_id": e["athlete_id"], "weight": new_w,
                                "ok": True})
        except ApiError as exc:
            rec.note_update(False, err=exc)
            with res_lock:
                results.append({"athlete_id": e["athlete_id"], "weight": new_w,
                                "ok": False, "code": exc.code})

    threads = [threading.Thread(target=worker, args=(e,)) for e in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    bad = [r for r in results if not r["ok"]]
    if bad:
        failures.append(f"阶段A 屏障并发有 {len(bad)} 个申报失败: {bad[:3]}")

    st2 = client.state(mid)
    order = st2["order"]
    keys = [(e["weight"], e["attempt_no"], e["draw_no"]) for e in order]
    if keys != sorted(keys):
        failures.append("阶段A 后队列未按 (重量,次数,抽签号) 排序")
    by_aid = {a["id"]: a for a in st2["athletes"]}
    for r in results:
        if not r["ok"]:
            continue
        a = by_aid[r["athlete_id"]]
        no = len(a["attempts"][st2["phase"]]) + 1
        cur_w = a["declarations"][st2["phase"]][no - 1]
        if cur_w != r["weight"]:
            failures.append(
                f"阶段A 运动员 {r['athlete_id']} 申报重量 {cur_w} != 提交 {r['weight']}")
    print(f"[A] 屏障齐发 {len(targets)} 名教练改不同运动员："
          f"成功 {sum(1 for r in results if r['ok'])}/{len(results)}，队列即时重排且有序 ✓")


def phase_same_athlete_race(client: Client, mid: str, rec: Recorder,
                            failures: List[str]) -> None:
    """阶段 B：16 个线程同时给同一运动员提交 基重+1..+16，验证串行化与最大值。"""
    st = client.state(mid)
    waiting = [e for e in st["order"] if not e["is_calling"]]
    if not waiting:
        failures.append("阶段B 没有可改申报的等待运动员")
        return
    target = waiting[0]
    aid, base = target["athlete_id"], int(target["weight"])
    n = 16
    barrier = threading.Barrier(n)
    accepted: List[int] = []
    acc_lock = threading.Lock()
    outcomes: List[Dict[str, Any]] = []
    out_lock = threading.Lock()

    def worker(i: int) -> None:
        w = base + i
        barrier.wait()
        try:
            resp = client.declare(mid, aid, w)
            rec.note_update(True, bool(resp.get("changed")))
            with acc_lock:
                accepted.append(w)
            with out_lock:
                outcomes.append({"w": w, "ok": True})
        except ApiError as exc:
            rec.note_update(False, err=exc)
            with out_lock:
                outcomes.append({"w": w, "ok": False, "code": exc.code})

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, n + 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    st2 = client.state(mid)
    a = next(x for x in st2["athletes"] if x["id"] == aid)
    no = len(a["attempts"][st2["phase"]]) + 1
    final_w = a["declarations"][st2["phase"]][no - 1]
    expected_max = base + n
    if final_w != expected_max:
        failures.append(
            f"阶段B 同一运动员并发加重后最终重量 {final_w} != 所有提交最大值 {expected_max}")
    if not accepted:
        failures.append("阶段B 没有任何并发申报被受理")
    codes = {}
    for o in outcomes:
        if not o["ok"]:
            codes[o.get("code")] = codes.get(o.get("code"), 0) + 1
    print(f"[B] 同一运动员 {aid} 16 线程并发加重 {base+1}..{base+16}："
          f"受理 {len(accepted)}，拒绝 {n-len(accepted)}（{codes}），"
          f"最终前沿={final_w}（=最大值 {expected_max}）✓")


def phase_drive_with_storm(client: Client, mid: str, rec: Recorder,
                           failures: List[str], n_athletes: int) -> None:
    """阶段 C：裁判推进整场 + 8 教练线程持续并发改报 + 监控唯一呼叫。"""
    stop = threading.Event()
    rng = random.Random(4242)

    def referee() -> None:
        while not stop.is_set():
            try:
                st = client.state(mid)
            except ApiError as exc:
                rec.server_errors.append(f"裁判轮询失败: {exc}")
                time.sleep(0.05)
                continue
            if st["status"] == "finished":
                stop.set()
                return
            cur = st.get("current")
            if not cur:
                time.sleep(0.02)
                continue
            time.sleep(0.01)
            try:
                result = "success" if rng.random() < 0.7 else "failure"
                client.judge(mid, cur["id"], result, referee="并发测试裁判")
                rec.note_judge(True)
            except ApiError as exc:
                rec.note_judge(False, err=exc)
                if exc.code not in ("CALL_ALREADY_JUDGED",):
                    time.sleep(0.02)

    coach_rng = [random.Random(100 + i) for i in range(8)]

    def coach(idx: int) -> None:
        r = coach_rng[idx]
        while not stop.is_set():
            try:
                st = client.state(mid)
            except ApiError as exc:
                rec.note_update(False, err=exc)
                time.sleep(0.02)
                continue
            waiting = [e for e in st.get("order", []) if not e["is_calling"]]
            if not waiting:
                time.sleep(0.005)
                continue
            e = r.choice(waiting)
            base_w = int(e["weight"])
            if base_w >= STORM_WEIGHT_CEILING:
                time.sleep(0.005)
                continue
            new_w = min(base_w + r.randint(1, 6), STORM_WEIGHT_CEILING)
            try:
                resp = client.declare(mid, e["athlete_id"], new_w)
                rec.note_update(True, bool(resp.get("changed")))
            except ApiError as exc:
                rec.note_update(False, err=exc)
            # 故意不留长睡，制造高并发
            if r.random() < 0.3:
                time.sleep(0.002)

    def monitor() -> None:
        while not stop.is_set():
            try:
                st = client.state(mid)
                with rec.lock:
                    rec.poll_count += 1
                active = [c for c in st.get("calls", []) if c["status"] == "active"]
                if len(active) > 1:
                    rec.monitor_violations.append(
                        f"轮询发现 {len(active)} 个活跃呼叫: "
                        f"{[c['id'] for c in active]}")
                cur = st.get("current")
                if cur is not None and len(active) == 1 and active[0]["id"] != cur["id"]:
                    rec.monitor_violations.append("current 与活跃呼叫不一致")
            except ApiError:
                pass
            time.sleep(0.02)

    t_ref = threading.Thread(target=referee, name="referee", daemon=True)
    t_mon = threading.Thread(target=monitor, name="monitor", daemon=True)
    coach_threads = [threading.Thread(target=coach, args=(i,), name=f"coach{i}",
                                      daemon=True) for i in range(8)]
    t_ref.start()
    t_mon.start()
    for t in coach_threads:
        t.start()

    st = wait_meet_finished(client, mid, timeout=120)
    stop.set()
    t_ref.join(timeout=10)
    t_mon.join(timeout=5)
    for t in coach_threads:
        t.join(timeout=10)

    if rec.monitor_violations:
        failures.extend(rec.monitor_violations[:5])

    # 槽位完整性：每个运动员每个项目 3 次呼叫，且 (人,项目,次) 唯一
    slots = [(c["athlete_id"], c["lift"], c["attempt_no"]) for c in st["calls"]]
    if len(slots) != len(set(slots)):
        failures.append("阶段C 呼叫记录存在重复的 (运动员,项目,试举次数) 槽位")
    expected_slots = n_athletes * 6
    if len(st["calls"]) != expected_slots:
        failures.append(f"阶段C 呼叫总数 {len(st['calls'])} != {expected_slots}")
    judged = [c for c in st["calls"] if c["status"] == "judged"]
    if len(judged) != expected_slots:
        failures.append(f"阶段C 已结算呼叫 {len(judged)} != {expected_slots}")
    print(f"[C] 整场并发驱动完成：{len(st['calls'])} 次呼叫全部结算；"
          f"申报受理 {rec.ok_updates} 次（实际改重 {rec.changed_updates}）；"
          f"裁判判定成功 {rec.judge_ok} 次；监控轮询 {rec.poll_count} 次无双人同叫 ✓")


def phase_judge_race(client: Client, rec: Recorder, failures: List[str]) -> None:
    """阶段 D：新建 3 人小赛，两个裁判同时判定同一呼叫。"""
    athletes = build_athletes(n=3, seed=99, light_repeat=False)
    created = client.create_meet(
        name="并发判定竞态小赛", athletes=strip_internal(athletes),
        config={"clock_normal_seconds": 600, "clock_consecutive_seconds": 900,
                "declaration_window_seconds": 3600})
    mid = created["meet_id"]
    client.start(mid)
    st = client.state(mid)
    cid = st["current"]["id"]
    barrier = threading.Barrier(2)
    outcomes: List[Dict[str, Any]] = []
    lock = threading.Lock()

    def judge_worker(result: str) -> None:
        barrier.wait()
        try:
            client.judge(mid, cid, result, referee="竞态裁判")
            rec.note_judge(True)
            with lock:
                outcomes.append({"ok": True})
        except ApiError as exc:
            rec.note_judge(False, err=exc)
            with lock:
                outcomes.append({"ok": False, "code": exc.code,
                                 "status": exc.status})

    t1 = threading.Thread(target=judge_worker, args=("success",))
    t2 = threading.Thread(target=judge_worker, args=("failure",))
    t1.start(); t2.start(); t1.join(15); t2.join(15)

    oks = [o for o in outcomes if o["ok"]]
    dups = [o for o in outcomes if not o["ok"] and o.get("code") == "CALL_ALREADY_JUDGED"]
    other = [o for o in outcomes if not o["ok"] and o.get("code") != "CALL_ALREADY_JUDGED"]
    if len(oks) != 1 or len(dups) != 1:
        failures.append(f"阶段D 同呼叫并发判定结果异常: {outcomes}")
    if other:
        failures.append(f"阶段D 出现非预期判定错误: {other}")
    print(f"[D] 同一呼叫 {cid} 双裁判并发判定：1 个受理、1 个 409 重复判定 ✓")

    # 把小赛跑完（顺序驱动），避免留下运行中的比赛
    deadline = time.time() + 60
    while time.time() < deadline:
        st = client.state(mid)
        if st["status"] == "finished":
            break
        cur = st.get("current")
        if cur:
            try:
                client.judge(mid, cur["id"], "success", referee="收尾裁判")
            except ApiError:
                pass
        time.sleep(0.01)
    st = client.state(mid)
    if st["status"] != "finished":
        failures.append("阶段D 小赛未能收尾")


def main() -> int:
    parser = argparse.ArgumentParser(description="并发改申报专项测试")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--athletes", type=int, default=12)
    args = parser.parse_args()

    client, _proc = start_server(args.base_url, args.port)
    print(f"[concurrent] 服务就绪：{client.base_url}")

    rec = Recorder()
    failures: List[str] = []
    t0 = time.time()

    athletes = build_athletes(n=args.athletes, seed=777, light_repeat=True)
    created = client.create_meet(
        name=f"并发改申报测试赛（{args.athletes}人）",
        athletes=strip_internal(athletes),
        config={"clock_normal_seconds": 600, "clock_consecutive_seconds": 900,
                "declaration_window_seconds": 3600})
    mid = created["meet_id"]
    client.start(mid)
    print(f"[concurrent] 主测试比赛 {mid} 已开始，{args.athletes} 名运动员\n")

    phase_barrier_burst(client, mid, rec, failures)
    phase_same_athlete_race(client, mid, rec, failures)
    phase_drive_with_storm(client, mid, rec, failures, args.athletes)
    phase_judge_race(client, rec, failures)

    # ---- 主比赛独立审计 --------------------------------------------------
    final_state = client.state(mid)
    events = client.events(mid, limit=100000)
    verify_call_chain(final_state, events, failures)
    verify_final_rankings(final_state, failures)

    # ---- 并发质量断言 ----------------------------------------------------
    if rec.server_errors:
        failures.append(f"服务端 5xx/异常 {len(rec.server_errors)} 次: "
                        + "; ".join(rec.server_errors[:3]))
    if rec.transport_errors:
        failures.append(f"传输错误 {len(rec.transport_errors)} 次: "
                        + "; ".join(rec.transport_errors[:3]))
    if rec.ok_updates < 50:
        failures.append(f"并发申报受理次数过少: {rec.ok_updates}（<50）")
    for code in rec.reject_codes:
        if code not in EXPECTED_REJECT_CODES:
            failures.append(f"出现未预期的申报拒绝码: {code} ({rec.reject_codes[code]} 次)")

    print("\n" + "=" * 78)
    print("并发测试汇总")
    print("=" * 78)
    print(f"  并发申报受理: {rec.ok_updates}（其中实际改重 {rec.changed_updates}）")
    print(f"  申报拒绝分布: {json.dumps(rec.reject_codes, ensure_ascii=False)}")
    print(f"  裁判判定受理: {rec.judge_ok}；重复判定被拒: {rec.judge_dup}")
    print(f"  监控轮询: {rec.poll_count} 次；双人同叫违规: {len(rec.monitor_violations)}")
    print(f"  服务端错误: {len(rec.server_errors)}；传输错误: {len(rec.transport_errors)}")
    print(f"  耗时: {time.time() - t0:.1f}s")

    report = {
        "meet_id": mid, "base_url": client.base_url,
        "recorder": {
            "ok_updates": rec.ok_updates,
            "changed_updates": rec.changed_updates,
            "reject_codes": rec.reject_codes,
            "judge_ok": rec.judge_ok,
            "judge_dup": rec.judge_dup,
            "poll_count": rec.poll_count,
            "monitor_violations": rec.monitor_violations,
            "server_errors": rec.server_errors,
            "transport_errors": rec.transport_errors,
        },
        "failures": failures,
        "final_rankings": final_state["rankings"]["total"],
    }
    path = write_report("concurrent_report.json", report)
    print(f"  报告: {path}")

    if failures:
        print("\n❌ 并发测试失败：")
        for f in failures:
            print("  - " + f)
        return 1
    print("\n✅ 并发测试全部通过：并发改报即时重排、单调加重与串行化正确、"
          "全程无双人同叫、同呼叫并发判定只有一个生效、排名复核一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
