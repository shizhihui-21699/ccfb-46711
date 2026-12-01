# 省举重锦标赛 · 赛场编排服务

零第三方依赖（仅 Python 标准库）的举重比赛 marshalling 服务。裁判台、教练申报台、
大屏全部通过 HTTP 接口交互，核心编排逻辑线程安全，支持多教练并发改申报后立即重排。

## 目录结构

```
lifting/
  models.py    领域模型：试举 Attempt、运动员 Athlete、常量与枚举
  service.py   编排核心：排序、加重校验、叫号锁定、计时、超时、换项、排名（一把锁保证原子性）
  app.py       HTTP 层（ThreadingHTTPServer），可直接启动
tests/
  http_harness.py      测试夹具：进程内真实 HTTP 服务、可控时钟
  test_rules.py        规则单元测试（14 个，含边界与超时）
  test_full_match_http.py   整场比赛端到端（随机改申报 + 判定 + 大屏不变量）
  test_concurrent_http.py   4 教练并发改申报 + 并发叫号仲裁
demo/
  http_demo.py         命令行演示（对着真实服务跑一段比赛）
```

## 启动

```bash
python3 lifting/app.py                 # 默认 127.0.0.1:8000
PORT=8123 python3 lifting/app.py       # 自定义端口
# 或模块方式
python3 -m lifting.app
```

## 编排规则（实现口径）

### 上场顺序（每次改申报后实时重排）
排序键依次为：
1. **申报重量**轻的先上；
2. 同重量时，该项目**已试举次数少**的先上（第 1 次 → 第 2 次 → 第 3 次）；
3. 再相同，**抽签号**小的先上。

### 改申报（教练申报台）
- 只能**加重不能减重**，重量必须是正整数（kg）；
- 试举一旦被裁判台**叫号即锁定**，不能再改；
- 申报重量不得低于当前杠铃重量（杠铃只增不减）；
- 相同重量重复提交为幂等成功。

### 叫号与计时（裁判台）
- 普通试举限时 **60s**；同一运动员**连续上场**放宽到 **120s**；
- “连续”指上一位被叫号的也是本人；**换项目（抓举→挺举）后连续关系清零**；
- 叫号是原子的：已有运动员在台上时再次叫号返回 `409 athlete_already_on_platform`，
  从机制上保证不会两人同时被叫；
- `POST /tick` 做超时巡检，超时的试举自动记失败并立刻排好下一位。

### 试举推进与换项
- 抓举、挺举各 3 次；成功后下一次申报至少 **+1kg**，失败可保原重量；
- 自动申报若低于当前杠铃重量会被抬到杠铃重量；
- 抓举全部结束自动转入挺举，挺举开把 = 该队员抓举最后申报重量 +1kg
  （抓举三次全失败也照常参加挺举，但无总成绩）；
- 挺举全部结束后 `phase=finished`。

### 排名
- 总成绩 = 抓举最好成绩 + 挺举最好成绩，任一项目无成功则无总成绩、垫底；
- 总成绩相同，**先举起该总成绩者名次靠前**：以挺举最后一次成功试举的完成序号
  （成功判定的全局先后）破同，序号小者靠前；抽签号为最终兜底。

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/sessions` | 创建比赛 `{"name","athletes":[{id,name,lot,opener_weight?}]}` |
| GET | `/session` | 全量快照：阶段、杠铃、台上、队列、每人 6 次试举、事件流 |
| GET | `/screen` | 大屏视图：台上 + 后续 5 人 + 排名 |
| GET | `/rankings` | 排名 |
| POST | `/athletes/<id>/declaration` | 改申报 `{"weight":100}` |
| POST | `/call-next` | 叫下一位（台上有人则 409） |
| POST | `/judge` | 判定 `{"athlete_id","result":"success|failure"}` |
| POST | `/tick` | 超时巡检，超时自动判负 |
| GET | `/healthz` | 健康检查 |

主要错误码（HTTP 409/400/404）：
`weight_decrease_forbidden`、`attempt_locked`、`below_bar_weight`、
`athlete_already_on_platform`、`not_on_platform`、`no_active_attempt`、
`attempts_exhausted`、`session_finished`、`athlete_not_found`、`invalid_request`。

### curl 示例

```bash
curl -s -X POST localhost:8000/sessions -H 'Content-Type: application/json' -d '{
  "name": "省锦标赛男子组",
  "athletes": [
    {"id": "A1", "name": "甲", "lot": 1, "opener_weight": 80},
    {"id": "A2", "name": "乙", "lot": 2, "opener_weight": 75}
  ]}'
curl -s -X POST localhost:8000/call-next
curl -s -X POST localhost:8000/athletes/A1/declaration -H 'Content-Type: application/json' -d '{"weight": 85}'
curl -s -X POST localhost:8000/judge -H 'Content-Type: application/json' \
  -d '{"athlete_id": "A2", "result": "success"}'
curl -s localhost:8000/screen
```

## 测试

```bash
# 一键全套（16 个测试）
python3 -I -m unittest discover -s tests -p 'test_*.py' -v

# 也可各自直接运行
python3 -I tests/test_rules.py
python3 -I tests/test_full_match_http.py
python3 -I tests/test_concurrent_http.py
```

- `test_rules.py`：排序三键、加重/锁定/杠铃下界、普通/连续计时、换项清零、
  可控时钟超时判负、双人叫号互斥、排名破同边界；
- `test_full_match_http.py`：6 人通过真实 HTTP 打满 36 次试举，全程轮询大屏校验
  队列有序性、重量单调、每人试举次数与最终排名；
- `test_concurrent_http.py`：4 个教练线程并发改申报（含故意减重，必须全部被 409 拒绝）、
  大屏高频轮询不变量、每轮 5 线程并发 `/call-next` 断言恰好 1 个成功。

## 演示

```bash
python3 lifting/app.py &
python3 -I demo/http_demo.py 8000
```
