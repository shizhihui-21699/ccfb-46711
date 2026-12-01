"""比赛编排引擎：线程安全的内存状态机。

所有公开方法都在同一把可重入锁内完成“读状态 -> 改状态 -> 产生事件”，
HTTP 层多线程并发调用时，申报修改与裁判判定天然串行化：
- 申报并发修改只会按锁内顺序应用单调加重规则，队列每次即时重算；
- 判定与下一位呼叫在同一个临界区内完成，因此不可能出现两个活跃呼叫。

时间说明：
- 计时截止时间使用 time.monotonic()，不受系统时钟回调影响；
- 事件展示时间使用 time.time()（wall clock）。
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from . import rules
from .errors import ApiError  # re-export：server/测试仍可从 wl.engine 导入


@dataclass
class Attempt:
    """一次已结算的试举记录（判定或超时）。"""
    no: int
    weight: int
    result: str
    seq: int
    at_wall: float
    reason: Optional[str] = None
    referee: Optional[str] = None
    note: Optional[str] = None


@dataclass
class Call:
    """一次“呼叫上场”：呼叫时重量锁定，随后等待裁判判定。"""
    id: str
    ordinal: int                 # 全场呼叫序号（从 1 开始）
    athlete_id: str
    lift: str
    attempt_no: int
    weight: int                 # 呼叫时冻结的申报重量
    issued_monotonic: float      # monotonic 计时起点
    issued_wall: float           # wall clock 展示起点
    clock_seconds: int
    deadline_monotonic: float
    consecutive: bool
    status: str = "active"       # active | judged
    result: Optional[str] = None
    reason: Optional[str] = None
    judged_monotonic: Optional[float] = None
    judged_wall: Optional[float] = None
    judge_seq: Optional[int] = None
    referee: Optional[str] = None
    note: Optional[str] = None


@dataclass
class Athlete:
    id: str
    name: str
    draw_no: int
    bodyweight_kg: Optional[float]
    coach: Optional[str]
    # 每个项目三个申报槽位的当前重量；None 表示该槽位尚未激活
    declarations: Dict[str, List[Optional[int]]]
    # 每个槽位的申报时限截止（monotonic）；None 表示不限
    window_deadline: Dict[str, List[Optional[float]]]
    # 已结算试举（按发生顺序）
    attempts: Dict[str, List[Attempt]]


@dataclass
class Meet:
    id: str
    name: str
    config: Dict[str, Any]
    athletes: Dict[str, Athlete]
    athlete_order: List[str]
    status: str = "created"          # created | running | finished
    phase: str = rules.SNATCH       # snatch | clean_jerk
    current: Optional[Call] = None
    calls: List[Call] = field(default_factory=list)
    events: List[Dict[str, Any]] = field(default_factory=list)
    seq: int = 0                    # 全局事件序号，兼作“达成先后”的逻辑时钟
    last_call_athlete_id: Optional[str] = None
    created_wall: float = field(default_factory=time.time)
    started_wall: Optional[float] = None
    finished_wall: Optional[float] = None


class MeetEngine:
    """持有多场比赛的内存注册表；一个引擎实例对应一个 HTTP 服务。"""

    def __init__(self) -> None:
        self._meets: Dict[str, Meet] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # 比赛创建与查询
    # ------------------------------------------------------------------ #
    def create_meet(self, payload: Dict[str, Any]) -> Meet:
        if not isinstance(payload, dict):
            raise ApiError(400, "BAD_REQUEST", "请求体必须是 JSON 对象")
        name = str(payload.get("name") or "省举重锦标赛").strip() or "省举重锦标赛"
        config = rules.merge_config(payload.get("config"))
        raw_athletes = payload.get("athletes")
        if not isinstance(raw_athletes, list) or not raw_athletes:
            raise ApiError(400, "NO_ATHLETES", "至少需要一名运动员")

        athletes: Dict[str, Athlete] = {}
        order: List[str] = []
        draw_numbers = set()
        for idx, raw in enumerate(raw_athletes, start=1):
            if not isinstance(raw, dict):
                raise ApiError(400, "BAD_ATHLETE", f"第 {idx} 名运动员数据格式错误")
            aid = str(raw.get("id") or "").strip()
            aname = str(raw.get("name") or "").strip()
            if not aid:
                raise ApiError(400, "BAD_ATHLETE", f"第 {idx} 名运动员缺少 id")
            if not aname:
                raise ApiError(400, "BAD_ATHLETE", f"运动员 {aid} 缺少 name")
            if aid in athletes:
                raise ApiError(400, "DUP_ATHLETE_ID", f"运动员 id 重复: {aid}")
            draw = raw.get("draw_no", idx)
            if isinstance(draw, bool) or not isinstance(draw, int) or draw <= 0:
                raise ApiError(400, "BAD_DRAW_NO",
                               f"运动员 {aid} 的抽签号必须是正整数")
            if draw in draw_numbers:
                raise ApiError(400, "DUP_DRAW_NO", f"抽签号重复: {draw}")
            draw_numbers.add(draw)

            bodyweight = raw.get("bodyweight_kg")
            if bodyweight is not None:
                if isinstance(bodyweight, bool) or not isinstance(
                        bodyweight, (int, float)) or bodyweight <= 0:
                    raise ApiError(400, "BAD_BODYWEIGHT",
                                   f"运动员 {aname} 体重无效")
                bodyweight = float(bodyweight)

            snatch_open = rules.coerce_weight(
                raw.get("snatch_open"), config, f"{aname} 抓举开场重量")
            cj_open = rules.coerce_weight(
                raw.get("cj_open"), config, f"{aname} 挺举开场重量")

            coach = raw.get("coach")
            coach = str(coach).strip() if coach else None

            athletes[aid] = Athlete(
                id=aid,
                name=aname,
                draw_no=draw,
                bodyweight_kg=bodyweight,
                coach=coach,
                declarations={
                    rules.SNATCH: [snatch_open, None, None],
                    rules.CLEAN_JERK: [cj_open, None, None],
                },
                window_deadline={
                    rules.SNATCH: [None, None, None],
                    rules.CLEAN_JERK: [None, None, None],
                },
                attempts={rules.SNATCH: [], rules.CLEAN_JERK: []},
            )
            order.append(aid)

        meet_id = "M" + uuid.uuid4().hex[:8].upper()
        meet = Meet(id=meet_id, name=name, config=config,
                    athletes=athletes, athlete_order=order)
        with self._lock:
            self._meets[meet_id] = meet
            self._event(meet, "meet_created",
                        f"比赛《{name}》已创建，{len(order)} 名运动员",
                        {"athlete_count": len(order)})
        return meet

    def list_meets(self) -> List[Dict[str, Any]]:
        with self._lock:
            result = []
            for m in self._meets.values():
                result.append({
                    "meet_id": m.id,
                    "name": m.name,
                    "status": m.status,
                    "phase": m.phase,
                    "phase_label": rules.LIFT_LABEL[m.phase],
                    "athlete_count": len(m.athlete_order),
                    "call_count": len(m.calls),
                    "current_call_id": m.current.id if m.current else None,
                    "created_at": m.created_wall,
                    "started_at": m.started_wall,
                    "finished_at": m.finished_wall,
                })
            result.sort(key=lambda x: x["created_at"], reverse=True)
            return result

    def get_meet(self, meet_id: str) -> Meet:
        with self._lock:
            return self._require(meet_id)

    # ------------------------------------------------------------------ #
    # 比赛流程
    # ------------------------------------------------------------------ #
    def start(self, meet_id: str) -> Meet:
        with self._lock:
            m = self._require(meet_id)
            if m.status == "finished":
                raise ApiError(409, "MEET_FINISHED", "比赛已结束，不能开始")
            if m.status == "running":
                return m  # 幂等
            m.status = "running"
            m.started_wall = time.time()
            now = time.monotonic()
            # 抓举第 1 次申报槽位在开赛时激活，申报时限开始计算
            for aid in m.athlete_order:
                self._activate_slot_locked(
                    m, m.athletes[aid], rules.SNATCH, 1, now)
            self._event(m, "meet_started",
                        f"《{m.name}》开始，首先进行抓举比赛", {})
            self._issue_next_call(m, now)
            return m

    def update_declaration(self, meet_id: str, athlete_id: str,
                           weight: Any) -> Dict[str, Any]:
        """教练申报台：修改某运动员当前待试举槽位的重量（只允许加重）。"""
        with self._lock:
            m = self._require(meet_id)
            if m.status != "running":
                raise ApiError(409, "MEET_NOT_RUNNING",
                               "比赛未在进行中，无法修改申报",
                               {"status": m.status})
            a = m.athletes.get(athlete_id)
            if a is None:
                raise ApiError(404, "ATHLETE_NOT_FOUND",
                               f"运动员不存在: {athlete_id}")

            lift = m.phase
            attempt_no = len(a.attempts[lift]) + 1
            if attempt_no > rules.ATTEMPTS_PER_LIFT:
                raise ApiError(409, "NO_PENDING_ATTEMPT",
                               f"{a.name} 的{rules.LIFT_LABEL[lift]}三次试举已全部结束")

            new_weight = rules.coerce_weight(weight, m.config, "申报重量")
            slot = attempt_no - 1

            # 该槽位已经被呼叫 -> 重量冻结，不能再改
            if (m.current is not None and m.current.athlete_id == a.id
                    and m.current.lift == lift
                    and m.current.attempt_no == attempt_no):
                raise ApiError(409, "CALL_WEIGHT_LOCKED",
                               f"{a.name} 本次{rules.LIFT_LABEL[lift]}第{attempt_no}次"
                               f"试举已呼叫，重量 {m.current.weight}kg 已锁定",
                               {"call_id": m.current.id,
                                "locked_weight": m.current.weight})

            current_weight = a.declarations[lift][slot]
            if current_weight is None:
                # 理论上不会发生：槽位在结算上一次试举时已播种
                raise ApiError(500, "SLOT_NOT_READY", "申报槽位尚未就绪")

            deadline = a.window_deadline[lift][slot]
            if deadline is not None and time.monotonic() > deadline:
                window = m.config["declaration_window_seconds"]
                raise ApiError(
                    409, "DECLARATION_WINDOW_EXPIRED",
                    f"{a.name} 第{attempt_no}次申报的规定时限"
                    f"({window:g}秒)已过，申报重量锁定为 {current_weight}kg",
                    {"current_weight": current_weight,
                     "window_seconds": window})

            if new_weight < int(current_weight):
                raise ApiError(
                    409, "WEIGHT_DECREASE_FORBIDDEN",
                    f"教练申报只能加重不能减重：当前申报 {current_weight}kg，"
                    f"请求 {new_weight}kg",
                    {"current_weight": int(current_weight),
                     "requested_weight": new_weight})

            changed = new_weight != int(current_weight)
            if changed:
                a.declarations[lift][slot] = new_weight
                self._event(
                    m, "declaration_updated",
                    f"教练改申报：{a.name}（抽签{a.draw_no}号）"
                    f"{rules.LIFT_LABEL[lift]}第{attempt_no}次 "
                    f"{current_weight}→{new_weight}kg，出场顺序已即时重排",
                    {"athlete_id": a.id, "athlete_name": a.name,
                     "lift": lift, "attempt_no": attempt_no,
                     "old_weight": int(current_weight),
                     "new_weight": new_weight})

            order = self._build_queue(m, lift)
            return {
                "ok": True,
                "changed": changed,
                "declaration": {
                    "athlete_id": a.id,
                    "athlete_name": a.name,
                    "lift": lift,
                    "lift_label": rules.LIFT_LABEL[lift],
                    "attempt_no": attempt_no,
                    "weight": new_weight,
                },
                "order": order,
            }

    def judge(self, meet_id: str, call_id: str, result: str,
              referee: Optional[str] = None, note: Optional[str] = None
              ) -> Dict[str, Any]:
        """裁判台：对一次呼叫判定成功/失败；随后立即结算并呼叫下一位。"""
        with self._lock:
            m = self._require(meet_id)
            if m.status != "running":
                raise ApiError(409, "MEET_NOT_RUNNING",
                               "比赛未在进行中，不能判定",
                               {"status": m.status})
            call = self._find_call(m, call_id)
            if call is None:
                raise ApiError(404, "CALL_NOT_FOUND", f"呼叫记录不存在: {call_id}")
            if call.status != "active":
                raise ApiError(409, "CALL_ALREADY_JUDGED",
                               f"{call_id} 已判定为 {rules.RESULT_LABEL.get(
                                   call.result, call.result)}，不能重复判定",
                               {"call_id": call_id, "result": call.result})
            if result not in rules.RESULTS:
                raise ApiError(400, "BAD_RESULT",
                               f"result 必须是 {rules.SUCCESS} 或 {rules.FAILURE}")

            self._settle_call(m, call, result=result, referee=referee, note=note)
            return {
                "ok": True,
                "call": self._call_dict(call),
                "next_call": self._call_dict(m.current) if m.current else None,
                "phase": m.phase,
                "phase_label": rules.LIFT_LABEL[m.phase],
                "status": m.status,
                "state": self.snapshot_locked(m),
            }

    def force_timeout(self, meet_id: str, call_id: str) -> Dict[str, Any]:
        """裁判台/系统：宣布一次呼叫超时（按失败处理并立即推进）。"""
        with self._lock:
            m = self._require(meet_id)
            if m.status != "running":
                raise ApiError(409, "MEET_NOT_RUNNING", "比赛未在进行中")
            call = self._find_call(m, call_id)
            if call is None:
                raise ApiError(404, "CALL_NOT_FOUND", f"呼叫记录不存在: {call_id}")
            if call.status != "active":
                raise ApiError(409, "CALL_ALREADY_JUDGED",
                               f"{call_id} 已结算")
            self._settle_call(m, call, result=rules.FAILURE,
                             reason=rules.REASON_TIMEOUT,
                             referee="系统计时")
            return {
                "ok": True,
                "call": self._call_dict(call),
                "next_call": self._call_dict(m.current) if m.current else None,
                "state": self.snapshot_locked(m),
            }

    def state(self, meet_id: str) -> Dict[str, Any]:
        """大屏/各角色轮询：返回完整快照；顺带扫尾超时呼叫。"""
        with self._lock:
            m = self._require(meet_id)
            self._sweep_timeouts_locked(m)
            return self.snapshot_locked(m)

    def events(self, meet_id: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        with self._lock:
            m = self._require(meet_id)
            evs = list(m.events)
            if limit and limit > 0:
                evs = evs[-limit:]
            return evs

    def rankings(self, meet_id: str) -> Dict[str, Any]:
        with self._lock:
            m = self._require(meet_id)
            self._sweep_timeouts_locked(m)
            return self._rankings_locked(m)

    # ------------------------------------------------------------------ #
    # 内部：核心编排（调用时持有 self._lock）
    # ------------------------------------------------------------------ #
    def _require(self, meet_id: str) -> Meet:
        m = self._meets.get(meet_id)
        if m is None:
            raise ApiError(404, "MEET_NOT_FOUND", f"比赛不存在: {meet_id}")
        return m

    @staticmethod
    def _find_call(m: Meet, call_id: str) -> Optional[Call]:
        if m.current is not None and m.current.id == call_id:
            return m.current
        for c in m.calls:
            if c.id == call_id:
                return c
        return None

    def _event(self, m: Meet, event_type: str, message: str,
               data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        m.seq += 1
        ev = {
            "seq": m.seq,
            "type": event_type,
            "message": message,
            "at_wall": time.time(),
            "data": data or {},
        }
        m.events.append(ev)
        return ev

    def _build_queue(self, m: Meet, lift: str) -> List[Dict[str, Any]]:
        """计算某项目当前所有待试举槽位的有序队列（规则排序键）。"""
        entries: List[Dict[str, Any]] = []
        for aid in m.athlete_order:
            a = m.athletes[aid]
            attempt_no = len(a.attempts[lift]) + 1
            if attempt_no > rules.ATTEMPTS_PER_LIFT:
                continue
            weight = a.declarations[lift][attempt_no - 1]
            if weight is None:
                continue
            entries.append({
                "athlete_id": a.id,
                "name": a.name,
                "draw_no": a.draw_no,
                "coach": a.coach,
                "lift": lift,
                "lift_label": rules.LIFT_LABEL[lift],
                "attempt_no": attempt_no,
                "weight": int(weight),
            })
        return rules.sort_queue(entries)

    def _issue_next_call(self, m: Meet, now_monotonic: float) -> Optional[Call]:
        """按当前申报重算队列并呼叫队首；同一临界区内完成。"""
        queue = self._build_queue(m, m.phase)
        if not queue:
            return None
        head = queue[0]

        consecutive = (
            m.last_call_athlete_id is not None
            and m.last_call_athlete_id == head["athlete_id"]
        )
        clock_seconds = rules.clock_allowance_seconds(consecutive, m.config)
        issued_wall = time.time()
        call = Call(
            id=f"C{len(m.calls) + 1:04d}",
            ordinal=len(m.calls) + 1,
            athlete_id=head["athlete_id"],
            lift=m.phase,
            attempt_no=head["attempt_no"],
            weight=head["weight"],
            issued_monotonic=now_monotonic,
            issued_wall=issued_wall,
            clock_seconds=clock_seconds,
            deadline_monotonic=now_monotonic + clock_seconds,
            consecutive=consecutive,
        )
        a = m.athletes[call.athlete_id]
        m.current = call
        m.calls.append(call)
        m.last_call_athlete_id = call.athlete_id

        badge = "（同一人连续上场，计时放宽至%d秒）" % clock_seconds if consecutive else ""
        self._event(
            m, "call_issued",
            f"呼叫 {a.name}（抽签{a.draw_no}号）上场："
            f"{rules.LIFT_LABEL[m.phase]}第{call.attempt_no}次 "
            f"{call.weight}kg，计时 {clock_seconds} 秒{badge}",
            {
                "call_id": call.id,
                "ordinal": call.ordinal,
                "athlete_id": call.athlete_id,
                "athlete_name": a.name,
                "draw_no": a.draw_no,
                "lift": call.lift,
                "attempt_no": call.attempt_no,
                "weight": call.weight,
                "clock_seconds": clock_seconds,
                "consecutive": consecutive,
                "deadline_wall": call.issued_wall + clock_seconds,
                # 呼叫瞬间的完整排序快照，供测试独立复核“判定后立刻按规则选人”
                "order_snapshot": queue,
            })
        return call

    def _settle_call(self, m: Meet, call: Call, result: str,
                     reason: Optional[str] = None,
                     referee: Optional[str] = None,
                     note: Optional[str] = None) -> None:
        """结算一次呼叫并推进比赛（调用方持锁）。"""
        now_mono = time.monotonic()
        now_wall = time.time()

        call.status = "judged"
        call.result = result
        call.reason = reason
        call.judged_monotonic = now_mono
        call.judged_wall = now_wall
        call.referee = referee
        call.note = note
        m.seq += 1
        call.judge_seq = m.seq

        a = m.athletes[call.athlete_id]
        a.attempts[call.lift].append(Attempt(
            no=call.attempt_no,
            weight=call.weight,
            result=result,
            seq=m.seq,
            at_wall=now_wall,
            reason=reason,
            referee=referee,
            note=note,
        ))

        outcome = rules.RESULT_LABEL[result]
        if reason == rules.REASON_TIMEOUT:
            outcome = "超时未举（判失败）"
        self._event(
            m, "attempt_judged",
            f"判定 {a.name} {rules.LIFT_LABEL[call.lift]}第{call.attempt_no}次 "
            f"{call.weight}kg：{outcome}",
            {"call_id": call.id, "athlete_id": a.id,
             "athlete_name": a.name, "lift": call.lift,
             "attempt_no": call.attempt_no, "weight": call.weight,
             "result": result, "reason": reason, "seq": m.seq})

        m.current = None

        # 为该运动员播种下一个试举槽位：默认按本次重量重复申报，
        # 教练之后只能在此基础上加重（不能减重）。
        next_no = call.attempt_no + 1
        if next_no <= rules.ATTEMPTS_PER_LIFT:
            slot = next_no - 1
            a.declarations[call.lift][slot] = call.weight
            self._activate_slot_locked(m, a, call.lift, next_no, now_mono)

        # 项目是否全部结束（每人 3 次都已结算）
        done_count = sum(len(x.attempts[m.phase]) for x in m.athletes.values())
        if done_count == len(m.athletes) * rules.ATTEMPTS_PER_LIFT:
            if m.phase == rules.SNATCH:
                # 抓举结束 -> 挺举。两个项目之间有正式间歇，
                # “连续上场放宽”的连续性在此重置。
                m.phase = rules.CLEAN_JERK
                m.last_call_athlete_id = None
                phase_now = time.monotonic()
                for aid in m.athlete_order:
                    self._activate_slot_locked(
                        m, m.athletes[aid], rules.CLEAN_JERK, 1, phase_now)
                self._event(m, "phase_changed",
                            "抓举三次试举全部结束，进入挺举比赛",
                            {"phase": rules.CLEAN_JERK})
                self._issue_next_call(m, time.monotonic())
            else:
                m.status = "finished"
                m.finished_wall = time.time()
                self._event(m, "meet_finished",
                            f"《{m.name}》全部比赛结束，名次已按规则裁定", {})
        else:
            self._issue_next_call(m, time.monotonic())

    def _activate_slot_locked(self, m: Meet, a: Athlete, lift: str, no: int,
                               now_monotonic: float) -> None:
        window = m.config.get("declaration_window_seconds")
        if window is None or float(window) <= 0:
            a.window_deadline[lift][no - 1] = None
        else:
            a.window_deadline[lift][no - 1] = now_monotonic + float(window)

    def _sweep_timeouts_locked(self, m: Meet) -> None:
        """把已超过计时截止仍未判定的呼叫按超时失败结算并推进。"""
        while (m.status == "running" and m.current is not None
               and time.monotonic() >= m.current.deadline_monotonic):
            call = m.current
            self._settle_call(m, call, result=rules.FAILURE,
                              reason=rules.REASON_TIMEOUT,
                              referee="系统计时")

    # ------------------------------------------------------------------ #
    # 快照与排名
    # ------------------------------------------------------------------ #
    def _call_dict(self, c: Call) -> Dict[str, Any]:
        remaining = None
        if c.status == "active":
            remaining = max(0.0, c.deadline_monotonic - time.monotonic())
        return {
            "id": c.id,
            "ordinal": c.ordinal,
            "athlete_id": c.athlete_id,
            "lift": c.lift,
            "lift_label": rules.LIFT_LABEL[c.lift],
            "attempt_no": c.attempt_no,
            "weight": c.weight,
            "clock_seconds": c.clock_seconds,
            "consecutive": c.consecutive,
            "status": c.status,
            "result": c.result,
            "reason": c.reason,
            "issued_at": c.issued_wall,
            "deadline_at": c.issued_wall + c.clock_seconds,
            "remaining_seconds": round(remaining, 3) if remaining is not None else None,
            "judged_at": c.judged_wall,
            "referee": c.referee,
            "note": c.note,
        }

    def _athlete_dict(self, a: Athlete) -> Dict[str, Any]:
        attempts_out: Dict[str, List[Dict[str, Any]]] = {}
        best: Dict[str, Optional[Dict[str, Any]]] = {}
        for lift in rules.LIFTS:
            atts = [
                {"no": at.no, "weight": at.weight, "result": at.result,
                 "reason": at.reason, "seq": at.seq, "at": at.at_wall,
                 "referee": at.referee}
                for at in a.attempts[lift]
            ]
            attempts_out[lift] = atts
            best[lift] = rules.best_successful(atts)
        bs = best[rules.SNATCH]
        bc = best[rules.CLEAN_JERK]
        total = (bs["weight"] + bc["weight"]) if (bs and bc) else None
        secured_seq = None
        if bs and bc:
            # 总成绩（两个最佳之和）在较晚达成的那个最佳成功时刻才最终确定
            secured_seq = max(bs["seq"], bc["seq"])
        return {
            "id": a.id,
            "name": a.name,
            "draw_no": a.draw_no,
            "bodyweight_kg": a.bodyweight_kg,
            "coach": a.coach,
            "declarations": {
                lift: list(a.declarations[lift]) for lift in rules.LIFTS
            },
            "attempts": attempts_out,
            "best": {
                rules.SNATCH: bs["weight"] if bs else None,
                rules.CLEAN_JERK: bc["weight"] if bc else None,
            },
            "best_seq": {
                rules.SNATCH: bs["seq"] if bs else None,
                rules.CLEAN_JERK: bc["seq"] if bc else None,
            },
            "total": total,
            "total_secured_seq": secured_seq,
            # 排名由 _rankings_locked 填充
            "rank_total": None,
            "rank_snatch": None,
            "rank_clean_jerk": None,
        }

    def _rankings_locked(self, m: Meet) -> Dict[str, Any]:
        athletes = [self._athlete_dict(m.athletes[aid])
                    for aid in m.athlete_order]

        total_rows = sorted(athletes, key=rules.total_tie_key)

        # 单项排名需要各自的达成序号
        def lift_ranking(lift: str) -> List[Dict[str, Any]]:
            rows = sorted(athletes, key=lambda r: rules.lift_tie_key({
                "best_weight": r["best"][lift],
                "best_seq": r["best_seq"][lift],
                "draw_no": r["draw_no"]}))
            out = []
            prev_w = object()
            for i, r in enumerate(rows, start=1):
                w = r["best"][lift]
                r[f"rank_{lift}"] = i
                out.append({
                    "rank": i,
                    "athlete_id": r["id"],
                    "name": r["name"],
                    "draw_no": r["draw_no"],
                    "best_weight": w,
                    "achieved_seq": r["best_seq"][lift],
                    "tied_with_previous": w is not None and w == prev_w,
                })
                prev_w = w
            return out

        total_out = []
        prev_total = object()
        for i, r in enumerate(total_rows, start=1):
            r["rank_total"] = i
            total_out.append({
                "rank": i,
                "athlete_id": r["id"],
                "name": r["name"],
                "draw_no": r["draw_no"],
                "snatch_best": r["best"][rules.SNATCH],
                "clean_jerk_best": r["best"][rules.CLEAN_JERK],
                "total": r["total"],
                "total_secured_seq": r["total_secured_seq"],
                "tied_with_previous": r["total"] is not None
                                      and r["total"] == prev_total,
            })
            prev_total = r["total"]

        snatch_out = lift_ranking(rules.SNATCH)
        cj_out = lift_ranking(rules.CLEAN_JERK)

        return {
            "total": total_out,
            "snatch": snatch_out,
            "clean_jerk": cj_out,
            "rule": ("总成绩降序；同分按率先达成总成绩的事件先后裁定"
                     "（先举起者靠前），再同分按抽签号升序"),
        }

    def snapshot_locked(self, m: Meet) -> Dict[str, Any]:
        rankings = self._rankings_locked(m)
        athletes = [self._athlete_dict(m.athletes[aid])
                    for aid in m.athlete_order]
        rank_by_id = {
            "total": {r["athlete_id"]: r["rank"] for r in rankings["total"]},
            "snatch": {r["athlete_id"]: r["rank"] for r in rankings["snatch"]},
            "clean_jerk": {r["athlete_id"]: r["rank"]
                           for r in rankings["clean_jerk"]},
        }
        for a in athletes:
            a["rank_total"] = rank_by_id["total"][a["id"]]
            a["rank_snatch"] = rank_by_id["snatch"][a["id"]]
            a["rank_clean_jerk"] = rank_by_id["clean_jerk"][a["id"]]

        queue = self._build_queue(m, m.phase) if m.status == "running" else []
        current_id = m.current.id if m.current else None
        for pos, entry in enumerate(queue, start=1):
            entry["position"] = pos
            entry["is_calling"] = (
                current_id is not None
                and m.current is not None
                and entry["athlete_id"] == m.current.athlete_id
                and entry["lift"] == m.current.lift
                and entry["attempt_no"] == m.current.attempt_no)

        return {
            "meet_id": m.id,
            "name": m.name,
            "status": m.status,
            "phase": m.phase,
            "phase_label": rules.LIFT_LABEL[m.phase],
            "config": m.config,
            "server_time": time.time(),
            "created_at": m.created_wall,
            "started_at": m.started_wall,
            "finished_at": m.finished_wall,
            "current": self._call_dict(m.current) if m.current else None,
            "order": queue,
            "athletes": athletes,
            "rankings": rankings,
            "calls": [self._call_dict(c) for c in m.calls],
            "event_count": len(m.events),
        }
