"""演示/测试脚本公共工具：HTTP 客户端、子进程拉起服务、示例数据与规则复核。

仅使用 Python 标准库，便于在任意环境直接运行：
    python3 scripts/simulate_meet.py
    python3 scripts/test_concurrent.py
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = ROOT / "reports"
LOGS_DIR = ROOT / "logs"


# ---------------------------------------------------------------------------
# HTTP 客户端
# ---------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, body: Any = None):
        super().__init__(f"[{status}/{code}] {message}")
        self.status = status
        self.code = code
        self.message = message
        self.body = body


class Client:
    def __init__(self, base_url: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, method: str, path: str, payload: Any = None,
                timeout: Optional[float] = None) -> Any:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"raw": raw}
            err = (body or {}).get("error", {}) if isinstance(body, dict) else {}
            raise ApiError(exc.code, err.get("code", "HTTP_ERROR"),
                           err.get("message", raw[:200]), body) from exc
        except urllib.error.URLError as exc:
            raise ApiError(0, "CONNECTION_ERROR", str(exc.reason)) from exc

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, payload: Any = None) -> Any:
        return self.request("POST", path, payload or {})

    # 语义化封装
    def health(self) -> bool:
        try:
            return bool(self.get("/api/health").get("ok"))
        except Exception:
            return False

    def create_meet(self, name: str, athletes: List[Dict[str, Any]],
                     config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name, "athletes": athletes}
        if config:
            body["config"] = config
        return self.post("/api/meets", body)

    def start(self, mid: str) -> Dict[str, Any]:
        return self.post(f"/api/meets/{mid}/start")

    def state(self, mid: str) -> Dict[str, Any]:
        return self.get(f"/api/meets/{mid}/state")["state"]

    def declare(self, mid: str, athlete_id: str, weight: int) -> Dict[str, Any]:
        return self.post(f"/api/meets/{mid}/declarations",
                         {"athlete_id": athlete_id, "weight": weight})

    def judge(self, mid: str, call_id: str, result: str,
              referee: str = "裁判台") -> Dict[str, Any]:
        return self.post(f"/api/meets/{mid}/calls/{call_id}/judge",
                         {"result": result, "referee": referee})

    def timeout_call(self, mid: str, call_id: str) -> Dict[str, Any]:
        return self.post(f"/api/meets/{mid}/calls/{call_id}/timeout")

    def events(self, mid: str, limit: int = 500) -> List[Dict[str, Any]]:
        return self.get(f"/api/meets/{mid}/events?limit={limit}")["events"]


# ---------------------------------------------------------------------------
# 服务进程管理
# ---------------------------------------------------------------------------
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start_server(base_url: Optional[str] = None, port: Optional[int] = None,
                 keep: bool = False) -> Tuple[Client, Optional[subprocess.Popen]]:
    """如果给了 base_url 就直接用；否则在空闲端口拉起 run_server.py。"""
    if base_url:
        client = Client(base_url)
        deadline = time.time() + 5
        while time.time() < deadline and not client.health():
            time.sleep(0.2)
        if not client.health():
            raise RuntimeError(f"服务不可用: {base_url}")
        return client, None

    LOGS_DIR.mkdir(exist_ok=True)
    port = port or free_port()
    log_path = LOGS_DIR / f"server_{port}.log"
    log_f = open(log_path, "wb")  # noqa: SIM115 - 子进程生命周期内保持
    proc = subprocess.Popen(
        [sys.executable, "-I", str(ROOT / "run_server.py"),
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), stdout=log_f, stderr=subprocess.STDOUT,
        start_new_session=True)

    client = Client(f"http://127.0.0.1:{port}")
    deadline = time.time() + 15
    last_err = None
    while time.time() < deadline:
        if proc.poll() is not None:
            log_f.close()
            tail = log_path.read_text(errors="replace")[-2000:] if log_path.exists() else ""
            raise RuntimeError(f"服务进程提前退出(code={proc.returncode})，日志:\n{tail}")
        if client.health():
            break
        last_err = "health 未通过"
        time.sleep(0.25)
    else:
        proc.terminate()
        raise RuntimeError(f"等待服务启动超时: {last_err}；日志见 {log_path}")

    if not keep:
        import atexit
        def _cleanup() -> None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                log_f.close()
            except Exception:
                pass
        atexit.register(_cleanup)
    print(f"[demo] 已自动拉起服务进程 pid={proc.pid} port={port}，日志 {log_path.relative_to(ROOT)}")
    return client, proc


# ---------------------------------------------------------------------------
# 示例运动员
# ---------------------------------------------------------------------------
NAMES = ["林小强", "王海涛", "赵一鸣", "刘子昂", "陈立群", "黄振华",
         "周凯旋", "吴建国", "郑天成", "孙博文", "马俊杰", "朱明轩",
         "胡永刚", "郭晓峰", "何大力", "高志远"]
COACHES = ["陈指导", "李指导", "周指导", "吴指导", "郑指导", "孙指导",
           "马指导", "朱指导", "胡指导", "郭指导"]
WEIGHT_CLASSES = [55, 61, 67, 73, 81, 89, 96, 102, 109, 115, 120, 130]


def build_athletes(n: int = 8, seed: int = 20261202,
                    light_repeat: bool = True) -> List[Dict[str, Any]]:
    """生成 n 名数据合理的虚构运动员。

    light_repeat=True 时，A01 是明显的最轻量级且开场 48kg，
    用于自然产生“同一人连续三次上场 + 计时放宽”的场景。
    """
    import random
    rng = random.Random(seed)
    names = rng.sample(NAMES, n)
    draws = rng.sample(range(1, n * 3 + 1), n)
    draws.sort()  # 抽签号仅要求互不相同；排序后便于阅读
    athletes: List[Dict[str, Any]] = []
    for i in range(n):
        wc = WEIGHT_CLASSES[i % len(WEIGHT_CLASSES)]
        if light_repeat and i == 0:
            snatch_open, cj_open = 48, 62
            bw = 55.0
        else:
            snatch_open = max(40, wc - 5 + rng.randint(-3, 4))
            cj_open = snatch_open + rng.randint(18, 32)
            bw = float(wc + rng.randint(-2, 2))
        athletes.append({
            "id": f"A{i + 1:02d}",
            "name": names[i],
            "draw_no": draws[i],
            "bodyweight_kg": bw,
            "coach": COACHES[i % len(COACHES)],
            "snatch_open": snatch_open,
            "cj_open": cj_open,
            # 仿真用的能力参数（不会发送给服务）
            "_snatch_cap": snatch_open + rng.randint(6, 22),
            "_cj_cap": cj_open + rng.randint(8, 26),
            "_repeat_light": bool(light_repeat and i == 0),
        })
    return athletes


def strip_internal(athletes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """发送给服务前去掉下划线开头的仿真私有字段。"""
    return [{k: v for k, v in a.items() if not k.startswith("_")} for a in athletes]


# ---------------------------------------------------------------------------
# 规则独立复核（测试脚本用同一套规则，但独立从事件/呼叫记录重算）
# ---------------------------------------------------------------------------
def expected_order_key(weight: int, attempt_no: int, draw_no: int) -> Tuple[int, int, int]:
    return (weight, attempt_no, draw_no)


def verify_call_chain(state: Dict[str, Any], events: List[Dict[str, Any]],
                      failures: List[str]) -> None:
    """用事件流里的 call_issued 快照复核：每次呼叫都是当时队列的规则队首，
    且呼叫键与快照排序一致。发现问题向 failures 追加描述。"""
    issued = [e for e in events if e["type"] == "call_issued"]
    for ev in issued:
        data = ev.get("data", {})
        snap = data.get("order_snapshot") or []
        if not snap:
            failures.append(f"事件 #{ev['seq']} 缺少 order_snapshot")
            continue
        keys = [expected_order_key(e["weight"], e["attempt_no"], e["draw_no"])
                for e in snap]
        if keys != sorted(keys):
            failures.append(f"事件 #{ev['seq']} 的 order_snapshot 未按规则排序")
        head = snap[0]
        call_key = expected_order_key(data["weight"], data["attempt_no"],
                                      data["draw_no"])
        head_key = expected_order_key(head["weight"], head["attempt_no"],
                                      head["draw_no"])
        if call_key != head_key:
            failures.append(
                f"事件 #{ev['seq']} 呼叫 {data.get('call_id')} 的键 {call_key} "
                f"不等于快照队首 {head_key}")
        # 快照中不应出现重复的运动员-槽位
        slots = [(e["athlete_id"], e["lift"], e["attempt_no"]) for e in snap]
        if len(slots) != len(set(slots)):
            failures.append(f"事件 #{ev['seq']} 快照存在重复试举槽位")

    # 任意时刻状态里最多一个活跃呼叫（快照层面）
    cur = state.get("current")
    active = [c for c in state.get("calls", []) if c["status"] == "active"]
    if len(active) > 1:
        failures.append(f"存在 {len(active)} 个活跃呼叫，违反“不能两人同时被叫”")
    if cur is not None and len(active) == 1 and active[0]["id"] != cur["id"]:
        failures.append("current 与 calls 中的活跃记录不一致")


def verify_final_rankings(state: Dict[str, Any], failures: List[str]) -> None:
    """独立根据 calls 重算总成绩排名并与服务 rankings 对比。"""
    athletes = {a["id"]: a for a in state["athletes"]}
    # 收集每个运动员每个项目的成功最佳及其最早达成 seq（直接用 state 中
    # 已带 seq 的试举记录重算，与服务端排名逻辑相互独立）
    best: Dict[str, Dict[str, Optional[Dict[str, int]]]] = {
        aid: {"snatch": None, "clean_jerk": None} for aid in athletes}
    for a in state["athletes"]:
        for lift in ("snatch", "clean_jerk"):
            best_w = None
            best_seq = None
            for att in a["attempts"][lift]:
                if att["result"] != "success":
                    continue
                if best_w is None or att["weight"] > best_w or (
                        att["weight"] == best_w and att["seq"] < best_seq):
                    best_w = att["weight"]
                    best_seq = att["seq"]
            best[a["id"]][lift] = ({"weight": best_w, "seq": best_seq}
                                   if best_w is not None else None)

    rows = []
    for aid, a in athletes.items():
        bs, bc = best[aid]["snatch"], best[aid]["clean_jerk"]
        if bs and bc:
            total = bs["weight"] + bc["weight"]
            secured = max(bs["seq"], bc["seq"])
            rows.append((0, -total, secured, a["draw_no"], aid, total))
        else:
            rows.append((1, 0, 0, a["draw_no"], aid, None))
    rows.sort(key=lambda r: r[:4])
    expected_order = [r[4] for r in rows]
    actual_order = [r["athlete_id"] for r in state["rankings"]["total"]]
    if expected_order != actual_order:
        failures.append(
            f"总成绩排名不一致\n  期望: {expected_order}\n  实际: {actual_order}")

    # 每个运动员的 rank 字段与排名表一致
    for r in state["rankings"]["total"]:
        a = athletes[r["athlete_id"]]
        if a["rank_total"] != r["rank"]:
            failures.append(f"运动员 {r['athlete_id']} 的 rank_total 与排名表不一致")


def write_report(name: str, report: Dict[str, Any]) -> Path:
    REPORTS_DIR.mkdir(exist_ok=True)
    path = REPORTS_DIR / name
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
