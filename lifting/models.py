"""领域模型：试举记录与运动员。

规则要点（抓举/挺举通用）：
- 每名运动员每个项目各有 3 次试举。
- 同重量下，已试举次数少的先上；再相同则抽签号小的先上。
- 每次试举重量均为正整数（单位 kg）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 每个项目的试举次数
ATTEMPTS_PER_LIFT = 3

# 普通试举与连续试举的计时上限（秒），实际规则中为 60s / 120s
NORMAL_LIMIT_SECONDS = 60
CONSECUTIVE_LIMIT_SECONDS = 120

# 单次加重最小增量（kg）；成功后下一次至少加重 1kg
MIN_INCREMENT = 1


class Lift:
    SNATCH = "snatch"       # 抓举
    CLEAN_JERK = "clean_jerk"  # 挺举

    @classmethod
    def all(cls) -> list[str]:
        return [cls.SNATCH, cls.CLEAN_JERK]


class Result:
    SUCCESS = "success"
    FAILURE = "failure"

    @classmethod
    def valid(cls, value: str) -> bool:
        return value in (cls.SUCCESS, cls.FAILURE)


class Phase:
    SNATCH = Lift.SNATCH
    CLEAN_JERK = Lift.CLEAN_JERK
    FINISHED = "finished"


@dataclass
class Attempt:
    """一次试举。called=True 表示已被裁判台叫号（杠铃已装载/锁定）。"""

    lift: str
    number: int                 # 第几次（1..3）
    weight: int
    result: str | None = None   # None=待上场，success/failure=已判定
    called: bool = False

    @property
    def pending(self) -> bool:
        return self.result is None

    def to_dto(self) -> dict:
        return {
            "lift": self.lift,
            "number": self.number,
            "weight": self.weight,
            "result": self.result,
            "called": self.called,
            "pending": self.pending,
        }


@dataclass
class Athlete:
    id: str
    name: str
    lot: int                    # 抽签号（唯一，越小越靠前）
    body_weight: float | None = None
    attempts: dict[str, list[Attempt]] = field(default_factory=dict)
    # 成功试举的完成序号（按整场比赛成功判定的先后递增），用于同总成绩排名
    success_seq: dict[str, list[int]] = field(default_factory=dict)

    def current(self, lift: str) -> Attempt | None:
        """该项目当前待上场的一次试举；3 次用完返回 None。"""
        for a in self.attempts[lift]:
            if a.pending:
                return a
        return None

    def best(self, lift: str) -> int | None:
        """该项目最好成绩（成功举起的最大重量），无成功返回 None。"""
        values = [a.weight for a in self.attempts[lift] if a.result == Result.SUCCESS]
        return max(values) if values else None

    def total(self) -> int | None:
        """总成绩：两个项目都至少有一次成功才有总成绩。"""
        s, c = self.best(Lift.SNATCH), self.best(Lift.CLEAN_JERK)
        if s is None or c is None:
            return None
        return s + c

    def to_dto(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "lot": self.lot,
            "body_weight": self.body_weight,
            "attempts": {
                lift: [a.to_dto() for a in group]
                for lift, group in self.attempts.items()
            },
            "best_snatch": self.best(Lift.SNATCH),
            "best_clean_jerk": self.best(Lift.CLEAN_JERK),
            "total": self.total(),
        }
