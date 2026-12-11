# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 停泵备用缸预订动作

所有动作仍走 `POST /v1/actions/{action}`，错误码沿用全局约定。自然键（班次号、
预订号、签发号、回执号）本身保证重复提交不重复占缸或占水路。

| 动作 | 关键字段 | 说明 |
| --- | --- | --- |
| `open-maintenance-shift` | `shift_id`、`stream` | 绑定当前实测帧开一个检修班 |
| `record-count-sheet` | `shift_id`、`round`、`tank`、`cohort`、`count` | 同缸两单同群同数为 `verified`，对不上为 `disputed` |
| `resolve-count-dispute` | `shift_id`、`tank`、`cohort`、`count`、`note` | 馆员权威读数，状态置 `resolved` |
| `freeze-maintenance-shift` | `scenarios`、`cohorts`、`rent_budget`、`time_budget`、`frozen_at`、`arrival_deadline` | 冻结班表；点数须与实测帧一致 |
| `book-backup-tanks` | `booking_id`、`travel_minutes[]` | 生成预订，返回 `rented_tanks`、`rent`、`weighted_minutes`、`pareto_front` 和每种停法的 `arrangements` |
| `start-maintenance-shift` | `shift_id`、`started_at` | 开工后才能处理散客与停泵回执 |
| `sign-walk-in-dispatch` | `dispatch_no`、`circuits`、`signed_at` | 准签返回新计划版本与 `refunded_tanks`，拒签保留上一版 |
| `record-pump-outcome` | `outcome_id`、`scenario`、`reported_at` | 凭原预订号返回最近有效版本里的搬法 |
| `inspect-backup-booking` | `booking_id` | 查看当前安排、计划版本历史和散客签发记录 |

`book-backup-tanks` 的预算口径：`rent` 是各租用缸一班租金之和（同缸多停法只计一次），
`weighted_minutes` 把每种停法的搬运鱼分钟按其班次数加权；两者分别与 `rent_budget`、
`time_budget` 比较，任一超出即 `409 budget_exceeded`。`pareto_front` 同时给出“省房租”
与“少走路”两类互不支配的订法，服务默认取两笔预算内租金最低者。

典型预订请求：

```json
{
  "booking_id": "booking-1",
  "shift_id": "shift-1",
  "booked_at": 1700000150,
  "travel_minutes": [
    {"from_tank": "east-1", "to_tank": "near-red", "minutes": 1},
    {"from_tank": "north-1", "to_tank": "near-blue", "minutes": 1}
  ]
}
```
