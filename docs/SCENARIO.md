# 水族馆隔离缸占用记录和水路污染限制的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`recall-quarantine-tanks` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-aquarium-holding-inventory` | `accepted` |
| 2 | `publish-holding-capacity` | `version` |
| 3 | `measure-aquarium-circuit-status` | `revision`、`incident_count` |
| 4 | `recall-quarantine-tanks` | `status`、`revision` |
| 5 | `measure-aquarium-circuit-status` | `revision`、`opened` |
| 6 | `diagnose-incidents` | `incident_count` |
| 7 | `release-holding-list` | HTTP 409 |
| 8 | `recall-quarantine-tanks` | `status`、`options` |
| 9 | `measure-aquarium-circuit-status` | `revision`、`closed` |
| 10 | `compare-invariant-residuals` | `changed_rule_count` |
| 11 | `recall-quarantine-tanks` | `status`、`revision` |
| 12 | `release-holding-list` | `status`、`revision` |
| 13 | `inspect-release` | `current_validity` |
| 14 | `diagnose-incidents` | `incident_count` |
