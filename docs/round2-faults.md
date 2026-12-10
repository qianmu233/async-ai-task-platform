# 第二轮故障注入与启动验收

2026 年 12 月 6–7 日在独立的 `p1-ai-task-upgrade-round2fault` 完整拓扑运行正式 C 组 JAR。使用真实 MySQL、RabbitMQ、Redis 和远端协议一致的本地 Mock。全部十个故障场景和两会话执行租约回归通过。恢复时长从脚本中相应的重启、恢复命令或故障动作起点计时。它们包含轮询和服务启动开销。

| 场景 | 实际结果 |
| --- | --- |
| 80 个相同键请求，含 40 个不同输入；随后 4 次重复投递 | HTTP 202 ×1、200 ×39、409 ×40；仅 1 条数据库任务、1 次模型调用 |
| Broker 下线后 API 重启，已受理任务等待 Outbox 补偿 | 12/12 成功，事件各尝试 2 次，Broker 重启到完成 59.03 s；前一次也通过，恢复 26.94 s |
| Worker 停止导致 RabbitMQ 积压 | ready 峰值 250，恢复后 250/250 成功，清空用时 15.03 s |
| Worker 模型调用过程中被结束 | 1 次模型调用；任务收敛为 `FAILED/TASK_TIMEOUT`，用时 29.33 s |
| Redis 暂停 | HTTP 503，期间 0 条受理；恢复至下一任务成功 3.30 s |
| 模型超时、协议解析失败及服务端错误 | 每类 1 条正常结束为受控失败，分别为 `MODEL_TIMEOUT`、`MODEL_RESPONSE_INVALID`、`MODEL_UPSTREAM_UNAVAILABLE`，各 1 次调用 |
| 模型已响应，数据库暂停阻止结果写回 | 1 次外部调用；恢复后 5.28 s 内收敛为 `FAILED/TASK_TIMEOUT` |
| 领取前数据库不可用 | 暂停期间 0 次调用；恢复后 0.38 s 完成，合计 1 次调用 |
| 业务结果写入后 Broker 仍离线，模拟 ACK 边界 | 离线期间已确认业务终态；恢复后 15.23 s 清空，合计 1 次调用 |
| 发布不可路由消息 | 12 次尝试后事件 ISOLATED，任务仅版本 1，模型 0 次；随后正常路由任务成功，整个核对耗时约 39.17 s |
| 两数据库会话争抢执行权，截止前后校验 token | 仅 1 位领取成功，错误 token、期限已过但扫描尚未执行时的写回、扫描后的迟到写回均被拒绝，终态 FAILED/TASK_TIMEOUT，版本 2 |

本轮还在另一专用栈停用 API 派发器构造 **1,500 条 Outbox PENDING**。恢复派发的命令执行后 31.29 s，最后一条任务完成。1,500 条均成功、事件均 SENT、Mock 调用次数恰为 1,500，重复调用增量为 0。开始计时包含 API 重建和启动。复原前没有模型调用。该场景与 Worker 停止造成的 RabbitMQ backlog 分别保存原始证据。

Outbox 窗口专项使用两个真实 MySQL 会话同时读取同一组 16 条候选，仅一方取得执行权。测试让其中一条在收到 Confirm 后暂不写 SENT，单独将该事件的租约改为过期。另一会话重新领取及发布成功，原有 token 的写回被拒绝。合计 17 次 RabbitMQ 发布确认，16/16 任务和事件完成，Mock 仅执行 16 次。早期探针因外层执行超时及暂停 API 后复用旧 HTTP 连接中止，已调整测试 JVM 资源和超时，并改用 Broker 实时 ready 与 unacknowledged 对账。

加入数据库计数后的独立复验观测到 InnoDB 行锁等待增加 1 次，累计行锁等待时间以毫秒统计仍为 0。全部结果、确认和去重断言再次通过。原始计数保存在 `faults/outbox-window-3bab089febd7/outbox-window.json`。

完整故障组每个场景内部检查业务记录、Outbox、实际调用计数和投递状态，无未收敛断言。恢复可能使任务成功，也可能在失去安全写回条件时按设计终止失败。本地事务持久化派发意图，未确认消息可补偿再投，业务终态使用状态、版本或令牌校验。同一外部请求在客户端发生超时或应答中断时可能已经执行或计费，日志和用量记录用于排查该边界。

## 两种 BAT 模式与浏览器

`start-demo.bat -Port 19280 -JarPath ... -SkipBuild` 启动内存线程池模式，`start-lab.bat -Project p1-ai-task-upgrade-round2fault -SkipBuild` 启动真实中间件模式。两种模式均通过 Headless Chrome 验收。测试提交、结果展示、同内容同键复用、改内容同键冲突、模型失败、刷新历史后匹配失败任务，以及直接从后端读到的状态和成功率。真实中间件模式使用实际 RabbitMQ 和 MySQL，并检查 Worker 连接。两种模式均有桌面和移动截图。停机通过 BAT 完成，专用数据卷继续保留。

原始文件位于证据包的 `faults/fault-9aaedf1e7d54/`、`faults/lease-e3afe2004b80/`、`faults/outbox-window-30a289d77d54/`、`faults/controlled-outbox/`、`browser/memory-a07ecac2/` 和 `browser/rabbit-ed19e07b/`。[操作手册](upgrade-lab.md) · [性能与容量报告](round2-results.md)
