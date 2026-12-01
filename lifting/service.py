"""赛场编排核心服务。

线程模型：所有读写都在一把可重入锁内完成，保证几个教练同时改申报时
排序与叫号是原子的——任意时刻最多一人在台上，不会出现两人同时被叫。

上场顺序排序键（实时重排）：
    1. 申报重量轻的先上；
    2. 同重量时，该项目已试举次数少的先上（第 1 次 → 第 2 次 → 第 3 次）；
    3. 再相同，抽签号小的先上。

计时规则：
    - 普通试举 NORMAL_LIMIT_SECONDS 秒；
    - 同一运动员连续上场（上一位被叫的也是他）放宽到
      CONSECUTIVE_LIMIT_SECONDS 秒；换项目时“连续”关系清零。

加重规则：
    - 教练只能在当前试举被“叫号锁定”之前改重量，且只能加重不能减重；
    - 成功后系统自动生成下一次申报（至少 +MIN_INCREMENT），教练仍可继续加重；
    - 杠铃已上场的重量只增不减，改申报不得低于当前杠铃重量。
"""

from __future__ import annotations

import threading
import time
from collections import deque

from .models import (
    ATTEMPTS_PER_LIFT,
    CONSECUTIVE_LIMIT_SECONDS,
    MIN_INCREMENT,
    NORMAL_LIMIT_SECONDS,
    Athlete,
    Attempt,
    Lift,
    Phase,
    Result,
)


class ServiceError(Exception):
    """业务错误基类，携带稳定的错误码，HTTP 层据此映射状态码。"""

    code = "service_error"
    http_status = 400

    def __init__(self, message: str, *, code: str | None = None, http_status: int | None = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if http_status:
            self.http_status = http_status

    def to_dto(self) -> dict:
        return {"error": self.code, "message": self.message}


class NotFoundError(ServiceError):
    code = "not_found"
    http_status = 404


class ValidationError(ServiceError):
    code = "invalid_request"
    http_status = 400


class ConflictError(ServiceError):
    code = "conflict"
    http_status = 409


class MarshallingService:
    def __init__(
        self,
        *,
        clock=time.monotonic,
        normal_limit: int = NORMAL_LIMIT_SECONDS,
        consecutive_limit: int = CONSECUTIVE_LIMIT_SECONDS,
        event_cap: int = 500,
    ):
        self._lock = threading.RLock()
        self._clock = clock
        self.normal_limit = normal_limit
        self.consecutive_limit = consecutive_limit

        self.session_id: str | None = None
        self.name: str = ""
        self.athletes: dict[str, Athlete] = {}
        self.phase: str = Phase.SNATCH
        # 杠铃当前重量：一个项目内只增不减；换项目时重置为 None
        self.bar_weight: int | None = None
        # 上一位被叫号的运动员，用于“连续上场”计时判定
        self._last_called_athlete_id: str | None = None
        # 正在台上的一次试举（已叫号、未判定）；为 None 表示当前无人在台上
        self.current_attempt: dict | None = None
        self._success_counter = 0
        self._events: deque[dict] = deque(maxlen=event_cap)

    # ------------------------------------------------------------------ 工具
    def _log(self, message: str, **extra) -> None:
        self._events.append({"seq": len(self._events), "message": message, **extra})

    def _athlete(self, athlete_id: str) -> Athlete:
        athlete = self.athletes.get(athlete_id)
        if athlete is None:
            raise NotFoundError(f"运动员不存在: {athlete_id}", code="athlete_not_found")
        return athlete

    @staticmethod
    def _as_positive_int(value, field_name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(f"{field_name} 必须是正整数（kg）")
        if value <= 0:
            raise ValidationError(f"{field_name} 必须为正数")
        return value

    def _pending_attempt(self, athlete: Athlete) -> Attempt:
        """运动员在当前项目的待上场试举；项目已结束/整场结束则报错。"""
        if self.phase == Phase.FINISHED:
            raise ConflictError("比赛已结束", code="session_finished")
        attempt = athlete.current(self.phase)
        if attempt is None:
            raise ConflictError(
                f"{athlete.name} 的{self._lift_cn(self.phase)}试举已全部结束",
                code="attempts_exhausted",
            )
        return attempt

    @staticmethod
    def _lift_cn(lift: str) -> str:
        return "抓举" if lift == Lift.SNATCH else "挺举"

    # ------------------------------------------------------------ 会话与人员
    def create_session(self, name: str, athletes: list[dict]) -> dict:
        with self._lock:
            if self.session_id is not None:
                raise ConflictError("会话已存在，请先重置", code="session_exists")
            if not name or not isinstance(name, str):
                raise ValidationError("session.name 必填")
            if not isinstance(athletes, list) or len(athletes) < 1:
                raise ValidationError("至少需要一名运动员")

            lots: list[int] = []
            built: list[Athlete] = []
            for idx, item in enumerate(athletes):
                if not isinstance(item, dict):
                    raise ValidationError(f"运动员 #{idx} 数据格式错误")
                athlete_name = item.get("name")
                if not athlete_name or not isinstance(athlete_name, str):
                    raise ValidationError(f"运动员 #{idx} 缺少 name")
                lot = item.get("lot")
                if isinstance(lot, bool) or not isinstance(lot, int) or lot < 0:
                    raise ValidationError(f"{athlete_name} 的 lot 必须是非负整数")
                lots.append(lot)

                opener = item.get("opener_weight", 40)
                opener = self._as_positive_int(opener, "opener_weight")
                bw = item.get("body_weight")
                if bw is not None and not isinstance(bw, (int, float)):
                    raise ValidationError(f"{athlete_name} 的 body_weight 必须是数字")

                athlete = Athlete(
                    id=item.get("id") or f"A{idx + 1:03d}",
                    name=athlete_name,
                    lot=lot,
                    body_weight=bw,
                )
                for lift in Lift.all():
                    athlete.attempts[lift] = [
                        Attempt(lift=lift, number=1, weight=opener),
                        Attempt(lift=lift, number=2, weight=0),
                        Attempt(lift=lift, number=3, weight=0),
                    ]
                    athlete.success_seq[lift] = []
                built.append(athlete)

            if len(set(lots)) != len(lots):
                raise ValidationError("抽签号 lot 必须唯一")
            if len({a.id for a in built}) != len(built):
                raise ValidationError("运动员 id 必须唯一")

            self.session_id = "S-1"
            self.name = name
            for athlete in built:
                self.athletes[athlete.id] = athlete
            self.phase = Phase.SNATCH
            self.bar_weight = None
            self._last_called_athlete_id = None
            self._log(f"创建比赛「{name}」，共 {len(built)} 名运动员，进入抓举阶段")
            return self.get_session()

    # --------------------------------------------------------------- 排序核心
    def _queue_entries(self) -> list[tuple[int, int, int, str]]:
        """当前项目所有待叫号试举的候选条目。

        返回 (weight, used_attempts, lot, athlete_id)；已叫号锁定的不在队列中。
        """
        entries: list[tuple[int, int, int, str]] = []
        if self.phase == Phase.FINISHED:
            return entries
        for athlete in self.athletes.values():
            attempt = athlete.current(self.phase)
            if attempt is None or attempt.called:
                continue
            entries.append((attempt.weight, attempt.number - 1, athlete.lot, athlete.id))
        entries.sort()
        return entries

    def _queue_dto(self) -> list[dict]:
        queue = []
        for position, (weight, used, lot, athlete_id) in enumerate(self._queue_entries(), start=1):
            athlete = self.athletes[athlete_id]
            attempt = athlete.current(self.phase)
            queue.append({
                "position": position,
                "athlete_id": athlete_id,
                "name": athlete.name,
                "lot": lot,
                "lift": self.phase,
                "attempt_number": attempt.number,
                "weight": weight,
            })
        return queue

    def _start_clean_jerk_if_snatch_done(self) -> None:
        """抓举全部结束则自动转入挺举，并按规则生成每人的挺举开把申报。"""
        if self.phase != Phase.SNATCH:
            return
        if any(a.current(Lift.SNATCH) is not None for a in self.athletes.values()):
            return

        self.phase = Phase.CLEAN_JERK
        # 新项目：杠铃重量与“连续上场”关系全部重置
        self.bar_weight = None
        self._last_called_athlete_id = None
        for athlete in self.athletes.values():
            last_snatch = athlete.attempts[Lift.SNATCH][-1]
            opener = max(MIN_INCREMENT, last_snatch.weight + MIN_INCREMENT)
            athlete.attempts[Lift.CLEAN_JERK][0].weight = opener
        self._log("抓举阶段结束，转入挺举阶段，已生成挺举开把申报")

    def _finish_if_all_done(self) -> None:
        if self.phase != Phase.CLEAN_JERK:
            return
        if all(a.current(Lift.CLEAN_JERK) is None for a in self.athletes.values()):
            self.phase = Phase.FINISHED
            self.bar_weight = None
            self._log("全部试举结束，比赛完成")

    # ------------------------------------------------------------ 教练申报台
    def update_declaration(self, athlete_id: str, weight: int) -> dict:
        """教练改申报：只允许加重，叫号锁定后不可改。成功后立即重排队列。"""
        weight = self._as_positive_int(weight, "weight")
        with self._lock:
            athlete = self._athlete(athlete_id)
            attempt = self._pending_attempt(athlete)
            if attempt.called:
                raise ConflictError(
                    f"{athlete.name} 已被叫号，试举锁定，不能改申报",
                    code="attempt_locked",
                )
            if weight < attempt.weight:
                raise ConflictError(
                    f"不能减重：当前申报 {attempt.weight}kg，请求 {weight}kg",
                    code="weight_decrease_forbidden",
                )
            if weight == attempt.weight:
                # 幂等：相同重量视为成功的空操作，不产生事件
                return self.get_session()
            # 杠铃已上场的重量只增不减
            if self.bar_weight is not None and weight < self.bar_weight:
                raise ConflictError(
                    f"申报重量不能低于当前杠铃重量 {self.bar_weight}kg",
                    code="below_bar_weight",
                )
            old = attempt.weight
            attempt.weight = weight
            self._log(
                f"{athlete.name} 第{attempt.number}次{self._lift_cn(self.phase)}申报 "
                f"{old}kg → {weight}kg，队列已重排",
                athlete_id=athlete_id,
                weight=weight,
            )
            return self.get_session()

    # --------------------------------------------------------------- 裁判台
    def call_next(self) -> dict:
        """叫下一位上场。同一时刻只允许一个叫号（原子检查+占位）。"""
        with self._lock:
            self._start_clean_jerk_if_snatch_done()
            if self.phase == Phase.FINISHED:
                raise ConflictError("比赛已结束，无人可叫", code="session_finished")
            if self.current_attempt is not None:
                raise ConflictError(
                    "已有运动员在台上，必须先完成判定",
                    code="athlete_already_on_platform",
                )

            entries = self._queue_entries()
            if not entries:
                # 理论上不会发生：无候选时阶段应已推进
                self._finish_if_all_done()
                raise ConflictError("当前没有可叫号的试举", code="queue_empty")

            weight, _used, _lot, athlete_id = entries[0]
            athlete = self.athletes[athlete_id]
            attempt = athlete.current(self.phase)
            attempt.called = True

            consecutive = self._last_called_athlete_id == athlete_id
            limit = self.consecutive_limit if consecutive else self.normal_limit
            now = self._clock()
            self.current_attempt = {
                "athlete_id": athlete_id,
                "lift": self.phase,
                "attempt_number": attempt.number,
                "weight": weight,
                "consecutive": consecutive,
                "time_limit": limit,
                "called_at": now,
                "deadline": now + limit,
            }
            # 杠铃装载为本次重量；排序保证队列头部重量不低于历史杠铃重量
            self.bar_weight = weight
            self._last_called_athlete_id = athlete_id
            self._log(
                f"叫号：{athlete.name} 第{attempt.number}次{self._lift_cn(self.phase)} "
                f"{weight}kg（{'连续上场' if consecutive else '普通上场'}，限时 {limit}s）",
                athlete_id=athlete_id,
            )
            return self.get_session()

    def _open_next_attempt(self, athlete: Athlete, done: Attempt) -> None:
        """判定后生成同一项目下一次试举的申报重量（失败可保重量，成功至少 +1）。"""
        group = athlete.attempts[self.phase]
        idx = done.number - 1
        if idx + 1 >= ATTEMPTS_PER_LIFT:
            return
        if done.result == Result.SUCCESS:
            next_weight = done.weight + MIN_INCREMENT
        else:
            next_weight = done.weight
        # 不低于杠铃当前重量（杠铃只增不减）
        if self.bar_weight is not None:
            next_weight = max(next_weight, self.bar_weight)
        group[idx + 1].weight = next_weight

    def judge(self, athlete_id: str, result: str) -> dict:
        """裁判台录入成功/失败，立即释放台上位置并算出下一位与计时。"""
        if not Result.valid(result):
            raise ValidationError("result 只能是 success 或 failure")
        with self._lock:
            athlete = self._athlete(athlete_id)
            if self.current_attempt is None:
                raise ConflictError("当前没有进行中的试举", code="no_active_attempt")
            if self.current_attempt["athlete_id"] != athlete_id:
                raise ConflictError(
                    f"当前在台上的是 {self._athlete(self.current_attempt['athlete_id']).name}，"
                    f"不能给 {athlete.name} 判定",
                    code="not_on_platform",
                )

            attempt = athlete.current(self.phase)
            attempt.called = True
            attempt.result = result
            if result == Result.SUCCESS:
                self._success_counter += 1
                athlete.success_seq[self.phase].append(self._success_counter)

            self.current_attempt = None
            self._log(
                f"判定：{athlete.name} 第{attempt.number}次{self._lift_cn(self.phase)} "
                f"{attempt.weight}kg {'成功' if result == Result.SUCCESS else '失败'}",
                athlete_id=athlete_id,
                result=result,
            )

            self._open_next_attempt(athlete, attempt)
            self._start_clean_jerk_if_snatch_done()
            self._finish_if_all_done()
            return self.get_session()

    def check_timeout(self) -> dict | None:
        """超时检查：台上试举超过时限自动记失败，并返回更新后的会话快照。"""
        with self._lock:
            active = self.current_attempt
            if active is None or self._clock() < active["deadline"]:
                return None
            athlete = self._athlete(active["athlete_id"])
            self._log(
                f"超时：{athlete.name} 未在 {active['time_limit']}s 内完成试举，自动记失败",
                athlete_id=active["athlete_id"],
                event="timeout",
            )
            return self.judge(active["athlete_id"], Result.FAILURE)

    # ----------------------------------------------------------------- 排名
    def rankings(self) -> dict:
        """总成绩排名。

        - 无总成绩（任一项目零成功）者排在有成绩者之后；
        - 总成绩相同，先举起该总成绩者名次靠前：取其挺举最后一次成功试举的
          完成序号（成功判定的全局先后），序号小者靠前；
        - 完全同序（理论上不会出现）再以抽签号兜底。
        """
        rows = []
        for athlete in self.athletes.values():
            total = athlete.total()
            if total is None:
                # 无总成绩者统一排在有成绩者之后，内部按抽签号
                key = (1, 0, 0, athlete.lot)
                rank_seq = None
            else:
                cj_seq = athlete.success_seq[Lift.CLEAN_JERK]
                rank_seq = cj_seq[-1] if cj_seq else None
                # 总成绩降序；同总成绩时挺举最后一次成功的完成序号升序（先举起靠前）
                key = (0, -total, rank_seq, athlete.lot)
            rows.append((key, {
                "athlete_id": athlete.id,
                "name": athlete.name,
                "lot": athlete.lot,
                "best_snatch": athlete.best(Lift.SNATCH),
                "best_clean_jerk": athlete.best(Lift.CLEAN_JERK),
                "total": total,
                "tie_break_seq": rank_seq,
            }))
        rows.sort(key=lambda item: item[0])
        standings = []
        for rank, (_key, row) in enumerate(rows, start=1):
            row["rank"] = rank
            standings.append(row)
        return {"phase": self.phase, "standings": standings}

    # ----------------------------------------------------------------- 快照
    def _current_dto(self) -> dict | None:
        if self.current_attempt is None:
            return None
        active = dict(self.current_attempt)
        now = self._clock()
        remaining = max(0.0, active["deadline"] - now)
        active["remaining_seconds"] = round(remaining, 3)
        active["timed_out"] = now >= active["deadline"]
        active["name"] = self.athletes[active["athlete_id"]].name
        return active

    def _athlete_dtos(self) -> list[dict]:
        return [a.to_dto() for a in sorted(self.athletes.values(), key=lambda x: x.lot)]

    def get_session(self) -> dict:
        with self._lock:
            return {
                "session_id": self.session_id,
                "name": self.name,
                "phase": self.phase,
                "bar_weight": self.bar_weight,
                "current_attempt": self._current_dto(),
                "queue": self._queue_dto(),
                "athletes": self._athlete_dtos(),
                "events": list(self._events),
                "limits": {
                    "normal_seconds": self.normal_limit,
                    "consecutive_seconds": self.consecutive_limit,
                },
            }

    def get_screen(self) -> dict:
        """大屏视图：台上信息 + 后续上场序列 + 排名。"""
        with self._lock:
            return {
                "session_id": self.session_id,
                "name": self.name,
                "phase": self.phase,
                "bar_weight": self.bar_weight,
                "current_attempt": self._current_dto(),
                "up_next": self._queue_dto()[:5],
                "rankings": self.rankings()["standings"],
            }
