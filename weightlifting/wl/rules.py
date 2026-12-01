"""举重编排规则：常量、校验与纯函数。

本模块不依赖任何状态，便于单元测试，也便于测试脚本用同一套规则
独立复核服务端的排序与名次。

实现的规则（题目要求 + 本服务明确的细则）：
1. 每个运动员抓举、挺举各 3 次试举。
2. 下一位上场者的排序键：申报重量升序 -> 试举次数(第几次)升序 -> 抽签号升序。
3. 教练在申报时限内只能把申报重量调高（单调不减），不能调低。
4. 同一运动员连续两次上场（上一个呼叫就是他本人）时，试举计时放宽：
   常规 60 秒，连续 180 秒（均可在赛事配置中覆盖）。
5. 裁判判定成功/失败后，同一把锁内立刻结算并选出下一位、启动计时，
   任意时刻最多只有一个“已呼叫未判定”的试举，杜绝两人同时被叫。
6. 总成绩相同者，按“率先举起该总成绩”的逻辑事件先后裁定名次
   （服务用全局单调事件序号记录每次成功试举的达成时刻，先达成者靠前），
   再相同则抽签号小者靠前。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from .errors import ApiError

# ---- 举重项目 -------------------------------------------------------------
SNATCH = "snatch"          # 抓举
CLEAN_JERK = "clean_jerk"  # 挺举
LIFTS: Tuple[str, ...] = (SNATCH, CLEAN_JERK)
LIFT_LABEL: Dict[str, str] = {SNATCH: "抓举", CLEAN_JERK: "挺举"}

# ---- 判定结果 -------------------------------------------------------------
SUCCESS = "success"
FAILURE = "failure"
RESULTS: Tuple[str, ...] = (SUCCESS, FAILURE)
RESULT_LABEL: Dict[str, str] = {SUCCESS: "成功", FAILURE: "失败"}

# 超时未判定按失败处理（记录原因 timeout）
REASON_TIMEOUT = "timeout"

# ---- 默认赛事配置（秒 / 千克） ---------------------------------------------
DEFAULT_CONFIG: Dict[str, Any] = {
    # 普通试举计时（从呼叫到开始试举的允许时间）
    "clock_normal_seconds": 60,
    # 同一人连续上场时放宽后的计时
    "clock_consecutive_seconds": 180,
    # 教练修改某一申报槽位的时限：槽位激活（上一次试举结算/开赛）后多少秒内可改。
    # 0 或 None 表示不限制。
    "declaration_window_seconds": 300,
    # 申报重量允许范围与最小增量（千克，整数）
    "min_weight_kg": 1,
    "max_weight_kg": 300,
    "min_increment_kg": 1,
}

# 一次比赛每个项目的试举次数
ATTEMPTS_PER_LIFT = 3


class RuleError(ApiError):
    """规则/输入校验错误（ApiError 子类），携带 HTTP 状态码与错误码。"""


def merge_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """把客户端传入的配置与默认值合并，并做基本校验。"""
    cfg = dict(DEFAULT_CONFIG)
    if raw:
        if not isinstance(raw, dict):
            raise RuleError(400, "BAD_CONFIG", "config 必须是对象")
        for key, value in raw.items():
            if key not in DEFAULT_CONFIG:
                raise RuleError(400, "BAD_CONFIG", f"未知配置项: {key}")
            cfg[key] = value

    for key in ("clock_normal_seconds", "clock_consecutive_seconds"):
        val = cfg[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
            raise RuleError(400, "BAD_CONFIG", f"{key} 必须是正数（秒）")
        cfg[key] = int(val)

    win = cfg["declaration_window_seconds"]
    if win is not None:
        if isinstance(win, bool) or not isinstance(win, (int, float)) or win < 0:
            raise RuleError(400, "BAD_CONFIG",
                            "declaration_window_seconds 必须是非负秒数或 null")
        cfg["declaration_window_seconds"] = float(win)

    for key in ("min_weight_kg", "max_weight_kg", "min_increment_kg"):
        val = cfg[key]
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise RuleError(400, "BAD_CONFIG", f"{key} 必须是正整数")
    if cfg["min_weight_kg"] >= cfg["max_weight_kg"]:
        raise RuleError(400, "BAD_CONFIG", "min_weight_kg 必须小于 max_weight_kg")
    if cfg["min_increment_kg"] > cfg["max_weight_kg"]:
        raise RuleError(400, "BAD_CONFIG", "min_increment_kg 过大")
    return cfg


def coerce_weight(value: Any, cfg: Dict[str, Any], field: str = "weight") -> int:
    """把申报重量规范化为整数千克并校验范围/增量。

    允许 JSON 里的 100.0 这类整数值浮点；拒绝布尔、字符串、小数。
    """
    if isinstance(value, bool):
        raise RuleError(400, "INVALID_WEIGHT", f"{field} 不能是布尔值")
    if isinstance(value, int):
        weight = value
    elif isinstance(value, float) and value.is_integer():
        weight = int(value)
    else:
        raise RuleError(400, "INVALID_WEIGHT",
                        f"{field} 必须是整数千克，收到: {value!r}")

    if weight < cfg["min_weight_kg"] or weight > cfg["max_weight_kg"]:
        raise RuleError(
            400, "WEIGHT_OUT_OF_RANGE",
            f"{field}={weight}kg 超出允许范围 "
            f"[{cfg['min_weight_kg']}, {cfg['max_weight_kg']}]",
            {"min": cfg["min_weight_kg"], "max": cfg["max_weight_kg"]})
    increment = cfg["min_increment_kg"]
    if (weight - cfg["min_weight_kg"]) % increment != 0:
        raise RuleError(
            400, "BAD_WEIGHT_INCREMENT",
            f"{field}={weight}kg 不符合最小增量 {increment}kg")
    return weight


def order_key(entry: Dict[str, Any]) -> Tuple[int, int, int]:
    """上场顺序排序键：重量 asc、试举次数 asc、抽签号 asc。"""
    return (int(entry["weight"]), int(entry["attempt_no"]), int(entry["draw_no"]))


def sort_queue(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按规则返回排序后的候试队列（不修改原列表）。"""
    return sorted(entries, key=order_key)


def clock_allowance_seconds(consecutive: bool, cfg: Dict[str, Any]) -> int:
    """连续上场放宽计时；否则常规计时。"""
    return int(cfg["clock_consecutive_seconds"] if consecutive
               else cfg["clock_normal_seconds"])


def best_successful(attempts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """从一次项目的试举记录中取最佳成功成绩。

    返回 {"weight": int, "seq": int}；同重量多次成功时，以第一次成功的
    事件序号作为“率先举起”的达成时刻。
    """
    best_weight: Optional[int] = None
    best_seq: Optional[int] = None
    for att in sorted(attempts, key=lambda a: a.get("seq", 0)):
        if att.get("result") != SUCCESS:
            continue
        w = int(att["weight"])
        seq = int(att.get("seq", 0))
        if best_weight is None or w > best_weight:
            best_weight = w
            best_seq = seq
        elif w == best_weight and best_seq is not None and seq < best_seq:
            best_seq = seq
    if best_weight is None:
        return None
    return {"weight": best_weight, "seq": best_seq or 0}


def total_tie_key(row: Dict[str, Any]) -> Tuple[Any, ...]:
    """总成绩排名键：总成绩降序；同分按率先达成总成绩的事件序号升序；
    再按抽签号升序。无总成绩（三项全失败等）排在最后。"""
    total = row.get("total")
    if total is None:
        return (1, 0, 0, int(row["draw_no"]))
    secured_seq = row.get("total_secured_seq") or 0
    return (0, -int(total), int(secured_seq), int(row["draw_no"]))


def lift_tie_key(row: Dict[str, Any]) -> Tuple[Any, ...]:
    """单项（抓举/挺举）排名键：最佳重量降序，同分先达成者靠前。"""
    best = row.get("best_weight")
    if best is None:
        return (1, 0, 0, int(row["draw_no"]))
    return (0, -int(best), int(row.get("best_seq") or 0), int(row["draw_no"]))
