# 省举重锦标赛 · 赛场编排服务（Python 标准库 + HTTP）

一个零第三方依赖的举重比赛编排后端：裁判台、教练申报台、现场大屏都通过 HTTP/JSON
与它交互。服务内置完整的比赛状态机、规则排序、并发串行化、计时放宽、超时扫尾与
名次裁定，并附带**模拟整场比赛**和**并发改申报**两个可直接运行的测试/演示脚本。

- 运行环境：Python 3.9+（开发验证用 Python 3.15，仅用标准库）
- 启动：`python3 run_server.py`（默认 `http://127.0.0.1:8000`）
- 大屏：<http://127.0.0.1:8000/>　操作台：<http://127.0.0.1:8000/console>

---

## 1. 需求与规则的实现对照

| 需求 | 实现 |
| --- | --- |
| 裁判台 / 教练申报台 / 大屏经接口交互 | 全部为 HTTP/JSON 接口；另附 `wl/web/screen.html` 大屏与 `wl/web/console.html` 操作台（原生 JS 轮询） |
| 抓举、挺举各 3 次试举 | 每名运动员每项目 3 个试举槽位；全场 `N×6` 次呼叫，全部结算后比赛结束 |
| 下一位：重量从轻到重 | 排序键第一维 `declared_weight` 升序（`wl/rules.py: order_key`） |
| 同重量按试举次数 | 第二维 `attempt_no`（第 1/2/3 次）升序，次数少者先 |
| 再按抽签号 | 第三维 `draw_no` 升序，抽签号唯一 |
| 规定时限内可加重、不能减重 | 每个申报槽位有激活时限 `declaration_window_seconds`；提交重量必须 `≥ 当前申报`，否则 `409 WEIGHT_DECREASE_FORBIDDEN`；超时 `409 DECLARATION_WINDOW_EXPIRED` |
| 同一人连续上场计时放宽 | 若本次队首与上一次呼叫是同一运动员，计时 `60s → 180s`（均可配置）；项目切换（抓举→挺举）视为正式间歇，连续性重置 |
| 多教练同时改申报，顺序立刻重排 | 所有状态变更在同一把可重入锁内完成；每次申报后即时 `_build_queue` 重算，响应直接带回最新 `order`；大屏每秒轮询 |
| 不能两人同时被叫 | 同一临界区内“结算上一次 → 选队首 → 建呼叫”，任意时刻最多一个 `current` 活跃呼叫；重复判定同一呼叫返回 `409 CALL_ALREADY_JUDGED` |
| 判定后马上算出下一位和计时 | `POST .../judge` 在同一事务内结算并创建下一个 `Call`（含 `clock_seconds`、`deadline_at`、`remaining_seconds`），响应里即带 `next_call` |
| 总成绩相同先举起的名次靠前 | 每次判定有全局单调事件序号 `seq`；记录每个最佳成绩的**最早成功序号**；总成绩同分按“总成绩最终确定的事件序号”（两项最佳达成序号的较大值）升序，再按抽签号 |
| 边界情况 | 全失败/无总成绩排 DNF 末位；同重量同次数按抽签；重复判定；并发同判；超时未举自动按失败推进；申报越界/增量/非整数；重复 id/抽签号；目录穿越等，均有测试覆盖 |

> 说明：真实 IWF 规则中总成绩同分先比体重、再比达成先后。题目明确要求
> “总成绩相同时先举起的名次靠前”，因此本服务**只按达成先后（逻辑事件序号）
> 裁定**，体重字段仍采集并在页面展示，但不参与名次。所有规则参数（计时、申报
> 时限、重量范围/增量）都可在创建比赛的 `config` 中覆盖，便于对齐具体赛事规程。

## 2. 目录结构

```
weightlifting/
├── run_server.py                 # 服务启动入口
├── wl/
│   ├── __init__.py
│   ├── errors.py                 # 统一 ApiError（含 HTTP 状态码/错误码）
│   ├── rules.py                  # 规则纯函数：排序键、计时、最佳成绩、名次键、校验
│   ├── engine.py                 # 线程安全比赛状态机（锁、呼叫、判定、超时、排名、快照）
│   ├── server.py                 # ThreadingHTTPServer 路由与 JSON 接口、静态页面
│   └── web/
│       ├── screen.html           # 现场大屏（当前呼叫/倒计时/实时队列/三项排名/事件流）
│       └── console.html          # 裁判台 + 教练申报台浏览器操作台
├── scripts/
│   ├── demo_common.py            # HTTP 客户端、自动拉起服务、示例数据、规则独立复核
│   ├── simulate_meet.py          # 模拟整场比赛（8 人 × 抓/挺各 3 次 + 并发改申报）
│   └── test_concurrent.py        # 并发改申报专项测试（屏障齐发/同运动员竞态/整场风暴/同判竞态）
├── tests/
│   └── test_service.py           # 16 个 unittest：规则边界 + 引擎流程 + HTTP 集成
└── reports/                      # 脚本运行后写出的 JSON 报告（sim_report.json 等）
```

## 3. 快速开始

### 方式 A：一条命令看完整演示（脚本会自动拉起服务）

```bash
cd weightlifting
python3 scripts/simulate_meet.py            # 8 名运动员完整模拟，约 5~10 秒
python3 scripts/test_concurrent.py          # 并发专项测试，约 2~5 秒
python3 -m unittest discover -s tests -v     # 16 个规则/接口测试
```

两个脚本默认会在空闲端口自动启动 `run_server.py` 子进程（用 `python3 -I`
隔离模式），结束时自动关闭；也可以连到你自己启动的服务：

```bash
python3 run_server.py --port 8000 &
python3 scripts/simulate_meet.py --base-url http://127.0.0.1:8000
python3 scripts/test_concurrent.py --base-url http://127.0.0.1:8000
```

常用参数：`simulate_meet.py --quick`（6 人快速）、`--athletes 10 --seed 7`、
`--keep-server`（脚本退出后保留服务，便于打开大屏观看）。

### 方式 B：手动启动 + curl / 浏览器

```bash
python3 run_server.py            # 监听 127.0.0.1:8000
# 浏览器打开 http://127.0.0.1:8000/ （大屏）或 /console（操作台）
```

操作台页内置“创建 8 人示例赛”按钮，可手动完成：创建 → 开始 →
裁判判定成功/失败/超时 → 教练改重量，大屏同步刷新。

## 4. HTTP 接口

所有接口收发 JSON；错误响应统一为：

```json
{"error": {"code": "WEIGHT_DECREASE_FORBIDDEN",
           "message": "教练申报只能加重不能减重：当前申报 100kg，请求 95kg",
           "details": {"current_weight": 100, "requested_weight": 95}}}
```

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/health` | 通用 | 健康检查 |
| GET | `/api/meets` | 通用 | 比赛列表 |
| POST | `/api/meets` | 编排 | 创建比赛 |
| GET | `/api/meets/{mid}/state` | 大屏/各端 | 完整状态快照（会顺带扫尾超时呼叫） |
| POST | `/api/meets/{mid}/start` | 编排 | 开始（幂等） |
| POST | `/api/meets/{mid}/declarations` | 教练申报台 | `{athlete_id, weight}` 改当前待试举申报 |
| POST | `/api/meets/{mid}/calls/{cid}/judge` | 裁判台 | `{result:"success"\|"failure", referee?, note?}` |
| POST | `/api/meets/{mid}/calls/{cid}/timeout` | 裁判台/计时 | 宣布超时（按失败并立即推进） |
| GET | `/api/meets/{mid}/events?limit=N` | 大屏 | 事件审计流（含每次呼叫的排序快照） |
| GET | `/api/meets/{mid}/rankings` | 大屏 | 总成绩/抓举/挺举排名 |
| GET | `/`、`/screen`、`/console` | 浏览器 | 大屏 / 操作台页面 |

### 创建比赛

```bash
curl -X POST http://127.0.0.1:8000/api/meets \
  -H 'Content-Type: application/json' -d '{
    "name": "省锦标赛甲组",
    "config": {"clock_normal_seconds": 60,
               "clock_consecutive_seconds": 180,
               "declaration_window_seconds": 300,
               "min_weight_kg": 1, "max_weight_kg": 300,
               "min_increment_kg": 1},
    "athletes": [
      {"id": "A1", "name": "张三", "draw_no": 3, "bodyweight_kg": 73.0,
       "coach": "王教练", "snatch_open": 90, "cj_open": 115},
      {"id": "A2", "name": "李四", "draw_no": 1, "bodyweight_kg": 73.5,
       "coach": "刘教练", "snatch_open": 100, "cj_open": 125}
    ]
  }'
# -> 201 {"ok": true, "meet_id": "MXXXXXXXX", "state": {...}}
```

运动员字段：`id`（唯一）、`name`、`draw_no`（正整数且全场唯一）、
`snatch_open`/`cj_open`（整数千克开场申报）、可选 `bodyweight_kg`、`coach`。

### 开始 → 改申报 → 判定

```bash
M=MXXXXXXXX
curl -X POST http://127.0.0.1:8000/api/meets/$M/start

# 教练加重（只能 >= 当前申报；时限内）
curl -X POST http://127.0.0.1:8000/api/meets/$M/declarations \
  -H 'Content-Type: application/json' \
  -d '{"athlete_id":"A2","weight":105}'
# -> {"ok":true,"changed":true,"declaration":{...},"order":[ 最新排序队列 ]}

# 裁判判定当前呼叫（cid 从 state.current.id 获取，形如 C0001）
curl -X POST http://127.0.0.1:8000/api/meets/$M/calls/C0001/judge \
  -H 'Content-Type: application/json' \
  -d '{"result":"success","referee":"裁判台-01"}'
# -> {"ok":true,"call":{已结算},"next_call":{下一位+计时},"state":{完整快照}}
```

### 状态快照关键字段

`GET /state` 返回：

- `status`: `created | running | finished`；`phase`: `snatch | clean_jerk`；
- `current`：当前呼叫，含 `id`、`athlete_id`、`lift_label`、`attempt_no`、
  冻结的 `weight`、`clock_seconds`、`consecutive`、`deadline_at`（wall clock
  秒，供大屏做倒计时）、`remaining_seconds`；
- `order`：按规则排好的全部待试举槽位，每项含 `position`、`is_calling`、
  `(weight, attempt_no, draw_no)`；
- `athletes[]`：每人三次试举记录、各项目最佳、`total`、`total_secured_seq`、
  三个排名；
- `rankings`：`total / snatch / clean_jerk` 三张榜，含 `tied_with_previous`
  与裁定说明；
- `calls[]`：全场呼叫记录；`event_count`。

### 主要错误码

| HTTP | code | 触发场景 |
| --- | --- | --- |
| 400 | `BAD_JSON / BAD_REQUEST / INVALID_WEIGHT / WEIGHT_OUT_OF_RANGE / BAD_WEIGHT_INCREMENT / BAD_CONFIG / BAD_RESULT` | 请求体或参数非法 |
| 404 | `MEET_NOT_FOUND / ATHLETE_NOT_FOUND / CALL_NOT_FOUND / NOT_FOUND` | 资源不存在 |
| 409 | `MEET_NOT_RUNNING / MEET_FINISHED` | 比赛状态不允许该操作 |
| 409 | `WEIGHT_DECREASE_FORBIDDEN` | 教练试图减重 |
| 409 | `DECLARATION_WINDOW_EXPIRED` | 超过申报时限 |
| 409 | `CALL_WEIGHT_LOCKED` | 该次试举已呼叫，重量冻结 |
| 409 | `CALL_ALREADY_JUDGED` | 同一呼叫重复判定（并发竞态下只有一个请求成功） |
| 409 | `NO_PENDING_ATTEMPT / DUP_ATHLETE_ID / DUP_DRAW_NO` | 业务前置不满足 |

## 5. 并发与一致性设计

- `MeetEngine` 内一把 `threading.RLock` 覆盖所有“读-改-写-发事件”临界区；
  HTTP 层是 `ThreadingHTTPServer`，每个请求一个线程，但引擎操作全部串行化。
- 一次裁判判定在**同一个临界区**内完成：结算呼叫、写试举记录、播种下一槽位、
  检查项目/比赛结束、切换阶段或 `_issue_next_call`。因此“判定后立刻算下一位”
  与“不可能两人同时被叫”由构造保证，而不是靠客户端时序。
- 教练并发改报：每个请求在锁内按“当前前沿 ≥ 旧值？”应用单调加重。多个线程
  同时给同一运动员提交不同重量时，最终申报必为所有提交值的最大值（专项测试
  阶段 B 用 16 线程屏障验证）；基于旧快照的较小提交收到
  `WEIGHT_DECREASE_FORBIDDEN`，这是正确的串行化结果而非错误。
- 同一呼叫被两个裁判同时判定：锁内第一个请求把 `active → judged`，第二个拿到
  `CALL_ALREADY_JUDGED`；测试阶段 D 验证恰好 1 个 200 + 1 个 409。
- 计时截止用 `time.monotonic()`；`GET /state` 会顺带把超过截止仍未判定的
  呼叫按 `timeout`（失败）结算并推进，保证大屏倒计时归零后比赛不会卡死。
- 每次 `call_issued` 事件都携带**呼叫瞬间的完整排序快照** `order_snapshot`，
  测试脚本据此独立复核“每次呼叫都是当时规则队首”。

## 6. 测试与演示脚本

### `tests/test_service.py`（16 项，`python3 -m unittest discover -s tests -v`）

- 规则纯函数：排序键四级顺序、计时放宽、重量校验、最佳成绩“最早成功”序号、
  同分总成绩键；
- 引擎流程：最轻开场 + 同重抽签顺序、同一人连续三次触发 180s、减重拒绝/等重
  幂等/加重重排/呼叫锁定、申报时限过期、重复判定拒绝、3 人全场 18 次呼叫、
  超时显式推进与轮询自动扫尾、受控同分数据验证“先举起者靠前”、创建校验；
- HTTP 集成：健康检查与页面、完整 HTTP 比赛与错误码、同呼叫双线程并发判定竞态。

### `scripts/simulate_meet.py`（模拟整场）

自动拉起服务 → 创建 8 名虚构运动员（含一名 48kg 轻量级选手，自然产生连续
上场）→ 裁判循环按能力概率判定 → 每轮多个教练线程并发小幅改报 → 跑完
48 次试举 → 用事件快照与试举记录**独立重算**呼叫链和总成绩排名并与服务端
比对 → 打印时间线和最终名次 → 写 `reports/sim_report.json`。任何复核不一致
都会以退出码 1 失败。

最近一次本机运行结果：`✅ 整场模拟通过`，48 次呼叫全部结算，连续上场
32 次均按 180s 计时，28 次并发申报全部受理，呼叫链与排名复核一致。

### `scripts/test_concurrent.py`（并发专项）

四个阶段：

- A：10 个教练线程用 `Barrier` 同时各改一名不同运动员 → 10/10 成功，队列有序；
- B：16 线程屏障同时给同一运动员提交 `基重+1…+16` → 串行化后最终重量
  恰为最大值；
- C：裁判线程全速推进 12 人 × 6 = 72 次呼叫，8 个教练线程持续并发抢改，
  监控线程每 20ms 轮询活跃呼叫数 → 全程 0 次双人同叫、0 个 5xx；
- D：新建 3 人赛，双裁判屏障同时判定同一呼叫 → 恰好一个受理、一个 409。

结束后同样做全量呼叫链与排名独立审计，写 `reports/concurrent_report.json`。
最近一次运行：`✅ 并发测试全部通过`（609 次申报受理，拒绝仅为并发下预期的
减重竞争/呼叫锁定，监控违规 0）。

## 7. 大屏与操作台

- `/`（`screen.html`）：深色计分板。顶部比赛选择器与阶段/状态徽标；主区为
  当前呼叫（姓名、抽签号、教练、体重、大重量、项目/次数、连续放宽标记、
  毫米级倒计时条）；右侧实时上场顺序（呼叫中高亮、变更行闪烁）；下方
  总成绩/抓举/挺举三个排名页签；底部事件流。每秒轮询状态，倒计时在浏览器端
  用 `deadline_at` 平滑刷新。
- `/console`（`console.html`）：人工演示用操作台。可一键创建 8 人示例赛、
  开始比赛；对当前呼叫点“成功/失败/超时”；选择运动员并提交新重量（错误会
  显示服务端原因）；附带迷你队列与事件流。

## 8. 备注

- 服务为内存态：重启后比赛数据清空（演示/测试用途）；如需持久化可在
  `MeetEngine` 外再加仓储层，状态机与 HTTP 契约无需改动。
- 脚本与页面均为中文界面；接口字段使用英文键，便于对接。
- 仓库根 `.gitignore` 已忽略 `__pycache__/`；本目录 `.gitignore` 额外忽略
  `logs/`（自动拉起服务的 stdout 日志）。`reports/*.json` 为运行证据，保留在
  目录中，可随时删除后由脚本重新生成。
