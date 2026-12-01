#!/usr/bin/env python3
"""模拟整场省举重锦标赛（通过 HTTP 接口驱动三个角色）。

流程：
  1. 自动在空闲端口拉起 wl 编排服务（或用 --base-url 连已有服务）；
  2. 创建 8 名虚构运动员的比赛（含一名 48kg 轻量级“钉子户”，
     用于自然触发同一人连续上场、计时放宽）；
  3. 裁判台循环：读取当前呼叫 -> 模拟试举 -> 按能力概率判定成功/失败；
  4. 每轮由多个教练线程并发修改“等待中”运动员的申报重量（只加重），
     观察上场顺序即时重排；
  5. 整场 抓举3次×N + 挺举3次×N 结束后，用事件快照独立复核：
     每次呼叫都是当时规则队首、无重复呼叫、排名与规则一致；
  6. 打印时间线与最终名次，写入 reports/sim_report.json。

用法：
  python3 scripts/simulate_meet.py                 # 自动拉起服务，完整模拟
  python3 scripts/simulate_meet.py --quick          # 更快
  python3 scripts/simulate_meet.py --base-url http://127.0.0.1:8000
  python3 scripts/simulate_meet.py --athletes 10 --seed 7
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))

from demo_common import (  # noqa: E402
    ApiError, Client, build_athletes, strip_internal, start_server,
    verify_call_chain, verify_final_rankings, write_report,
)

LIFT_CN = {"snatch": "抓", "clean_jerk": "挺"}


def decide_result(cur: Dict[str, Any], caps: Dict[str, Dict[str, float]],
                  rng: random.Random) -> str:
    """根据重量与运动员能力模拟一次试举结果（仅用于演示，不影响规则）。"""
    cap = caps[cur["athlete_id"]][cur["lift"]]
    w = cur["weight"]
    if w <= cap - 4:
        p = 0.95
    elif w <= cap:
        p = 0.80
    elif w <= cap + 4:
        p = 0.45
    else:
        p = 0.15
    p -= 0.06 * (cur["attempt_no"] - 1)  # 越往后越难
    return "success" if rng.random() < max(0.05, p) else "failure"


def coach_burst(client: Client, state: Dict[str, Any], rng: random.Random,
                stats: Dict[str, Any], raise_budget: Dict[str, int]) -> None:
    """几名教练同时改申报：对当前等待队列中的运动员并发小幅加重。

    每名教练对自己运动员的申报调整次数有限（演示“规定时限内加重”），
    每次只加 1~3kg；多个教练线程仍在同一轮里并发提交，制造重排竞争。
    """
    waiting = [e for e in state.get("order", []) if not e["is_calling"]]
    candidates = []
    for e in waiting:
        used = raise_budget.get(e["athlete_id"], 0)
        if used < 5 and rng.random() < 0.30:
            candidates.append(e)
    if not candidates:
        return
    k = rng.randint(1, min(3, len(candidates)))
    picks = rng.sample(candidates, k)
    tasks = []
    for e in picks:
        # 小步上调 1~3kg；新值必然 >= 队列里的当前申报
        new_w = e["weight"] + rng.randint(1, 3)
        tasks.append((e["athlete_id"], new_w, e["name"], e["weight"]))

    def one(task: tuple) -> Dict[str, Any]:
        aid, new_w, name, old_w = task
        try:
            resp = client.declare(MEET_ID[0], aid, new_w)
            return {"ok": True, "aid": aid, "name": name, "old": old_w,
                    "new": new_w, "changed": resp.get("changed", True)}
        except ApiError as exc:
            return {"ok": False, "aid": aid, "name": name, "new": new_w,
                    "code": exc.code, "message": exc.message}

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        results = list(pool.map(one, tasks))
    for r in results:
        stats["declaration_attempts"] += 1
        if r["ok"]:
            stats["declaration_accepted"] += 1
            raise_budget[r["aid"]] = raise_budget.get(r["aid"], 0) + 1
            if r["changed"]:
                stats["declaration_changed"] += 1
                print(f"    👟 教练改申报：{r['name']} {r['old']}→{r['new']}kg "
                      f"（并发提交，队列即时重排）")
        else:
            stats["declaration_rejected"] += 1
            # 演示中窗口很大且各人选不同人，正常不应出现拒绝；记录但不算失败
            print(f"    ⚠ 申报被拒：{r['name']} -> {r['new']}kg "
                  f"[{r['code']}] {r['message']}")


MEET_ID: List[str] = [""]  # 供 coach_burst 闭包使用的当前比赛 id


def main() -> int:
    parser = argparse.ArgumentParser(description="模拟整场举重比赛")
    parser.add_argument("--base-url", default=None,
                        help="已运行的服务地址；不填则自动拉起一个")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--athletes", type=int, default=8)
    parser.add_argument("--seed", type=int, default=20261202)
    parser.add_argument("--speed", type=float, default=0.6,
                        help="试举前等待时长系数（越小越快）")
    parser.add_argument("--quick", action="store_true",
                        help="快捷模式：6 名运动员、极短等待")
    parser.add_argument("--keep-server", action="store_true",
                        help="自动拉起的服务在脚本结束后保持运行")
    args = parser.parse_args()

    if args.quick:
        args.athletes = 6
        args.speed = 0.15

    rng = random.Random(args.seed + 1)
    client, proc = start_server(args.base_url, args.port, keep=args.keep_server)
    print(f"[sim] 服务就绪：{client.base_url}")

    athletes = build_athletes(n=args.athletes, seed=args.seed, light_repeat=True)
    caps = {a["id"]: {"snatch": a["_snatch_cap"], "clean_jerk": a["_cj_cap"]}
            for a in athletes}

    t0 = time.time()
    created = client.create_meet(
        name=f"省举重锦标赛·模拟赛（{args.athletes}人）",
        athletes=strip_internal(athletes),
        config={
            "clock_normal_seconds": 60,
            "clock_consecutive_seconds": 180,
            "declaration_window_seconds": 3600,
        })
    mid = created["meet_id"]
    MEET_ID[0] = mid
    client.start(mid)
    print(f"[sim] 比赛已创建并开始：{mid}，运动员 {args.athletes} 名，"
          f"总试举 {args.athletes * 6} 次\n")

    stats = {"calls": 0, "consecutive_calls": 0, "relaxed_clock_calls": 0,
             "declaration_attempts": 0, "declaration_accepted": 0,
             "declaration_changed": 0, "declaration_rejected": 0,
             "success": 0, "failure": 0}
    raise_budget: Dict[str, int] = {}
    timeline: List[Dict[str, Any]] = []
    failures: List[str] = []

    max_rounds = args.athletes * 6 + 20
    for round_i in range(1, max_rounds + 1):
        state = client.state(mid)
        if state["status"] == "finished":
            break
        cur = state.get("current")
        if cur is None:
            failures.append(f"第 {round_i} 轮：比赛运行中但没有当前呼叫")
            time.sleep(0.05)
            continue

        # 教练们在运动员上台前并发调整后续申报
        coach_burst(client, state, rng, stats, raise_budget)

        # 模拟运动员走到台前、试举（真实系统里这段由裁判台在结束时判定）
        time.sleep(rng.uniform(0.05, 0.22) * args.speed)

        result = decide_result(cur, caps, rng)
        resp = client.judge(mid, cur["id"], result, referee="裁判台-01")
        judged = resp["call"]
        nxt = resp.get("next_call")

        stats["calls"] += 1
        stats[result] += 1
        if cur["consecutive"]:
            stats["consecutive_calls"] += 1
        if cur["clock_seconds"] >= 180:
            stats["relaxed_clock_calls"] += 1

        line = (f"  {cur['id']} #{cur['ordinal']:02d} {cur['athlete_id']} "
                f"{LIFT_CN[cur['lift']]}第{cur['attempt_no']}次 "
                f"{cur['weight']:>3}kg "
                f"{'【连续·计时'+str(cur['clock_seconds'])+'s】' if cur['consecutive'] else ''}"
                f" -> {'成功 ✓' if result == 'success' else '失败 ✗'}")
        if nxt:
            line += f"   下一位: {nxt['id']} {nxt['athlete_id']} " \
                     f"{LIFT_CN[nxt['lift']]}第{nxt['attempt_no']}次 " \
                     f"{nxt['weight']}kg"
        print(line)
        timeline.append({
            "call_id": cur["id"], "ordinal": cur["ordinal"],
            "athlete_id": cur["athlete_id"], "lift": cur["lift"],
            "attempt_no": cur["attempt_no"], "weight": cur["weight"],
            "consecutive": cur["consecutive"],
            "clock_seconds": cur["clock_seconds"], "result": result,
            "next_call_id": nxt["id"] if nxt else None,
        })

        # 即时一致性：判定响应里的 next_call 必须等于快照 current
        st2 = resp.get("state", {})
        if nxt and (not st2.get("current") or st2["current"]["id"] != nxt["id"]):
            failures.append(f"{cur['id']} 判定后 next_call 与 state.current 不一致")

    # ---- 结束后独立审计 --------------------------------------------------
    final_state = client.state(mid)
    events = client.events(mid)
    verify_call_chain(final_state, events, failures)
    verify_final_rankings(final_state, failures)

    if final_state["status"] != "finished":
        failures.append(f"比赛未正常结束，status={final_state['status']}")
    expected_calls = args.athletes * 6
    if stats["calls"] != expected_calls:
        failures.append(f"呼叫次数 {stats['calls']} != 预期 {expected_calls}")
    if stats["consecutive_calls"] < 2:
        failures.append(
            f"连续上场呼叫仅 {stats['consecutive_calls']} 次，"
            "未观察到同一人连续上场的计时放宽场景")
    if stats["relaxed_clock_calls"] != stats["consecutive_calls"]:
        failures.append("连续呼叫与放宽计时（180s）数量不一致")

    # ---- 打印最终名次 ----------------------------------------------------
    print("\n" + "=" * 78)
    print(f"最终总成绩排名（{final_state['name']}）")
    print("-" * 78)
    print(f"{'名次':<4}{'抽签':<6}{'运动员':<10}{'抓举':<8}{'挺举':<8}{'总成绩':<8}{'同分裁定'}")
    for row in final_state["rankings"]["total"]:
        note = ("同分·先举起者靠前(seq=%s)" % row["total_secured_seq"]
                if row["tied_with_previous"] else "")
        print(f"{row['rank']:<6}{row['draw_no']:<8}{row['name']:<10}"
              f"{(str(row['snatch_best']) + 'kg') if row['snatch_best'] is not None else '—':<8}"
              f"{(str(row['clean_jerk_best']) + 'kg') if row['clean_jerk_best'] is not None else '—':<8}"
              f"{(str(row['total']) + 'kg') if row['total'] is not None else 'DNF':<8}{note}")
    print("=" * 78)
    print(f"统计：呼叫 {stats['calls']} 次（成功 {stats['success']} / "
          f"失败 {stats['failure']}）；连续上场 {stats['consecutive_calls']} 次，"
          f"均按 180s 放宽计时；"
          f"并发申报提交 {stats['declaration_attempts']} 次、"
          f"受理 {stats['declaration_accepted']}、实际改重 "
          f"{stats['declaration_changed']}、拒绝 {stats['declaration_rejected']}；"
          f"耗时 {time.time() - t0:.1f}s")

    report = {
        "meet_id": mid, "base_url": client.base_url,
        "args": vars(args), "stats": stats,
        "timeline": timeline,
        "rankings": final_state["rankings"],
        "failures": failures,
        "server_log_hint": "logs/server_*.log",
    }
    report_path = write_report("sim_report.json", report)
    print(f"[sim] 报告已写入 {report_path}")

    if failures:
        print("\n❌ 复核发现问题：")
        for f in failures:
            print("  - " + f)
        return 1
    print("\n✅ 整场模拟通过：排序规则、即时重排、唯一呼叫、计时放宽、"
          "判定后立刻推进、同分名次全部复核一致。")
    if proc is not None and not args.keep_server:
        print("[sim] 自动拉起的服务将在脚本退出后关闭；加 --keep-server 可保留。")
    elif proc is not None:
        print(f"[sim] 服务仍在运行：{client.base_url}（可打开 / 看大屏、/console 手动操作）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
