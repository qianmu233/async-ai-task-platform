# 第二轮 MySQL 索引验收

迁移 `004` 只在用户批准的新实验环境 `p1-ai-task-upgrade-index2` 执行。库内写入 50,000 条合成终态任务及对应 Outbox 事件，全部属于本轮唯一命名空间。其中 47,000 条成功、3,000 条失败。A、B、C 公平性能对照使用独立库和相同的原有索引结构。

| 查询 | 迁移前计划及读取行 | 迁移后计划及读取行 | 三轮完成耗时中位数 |
| --- | --- | --- | --- |
| 全状态历史首页，按创建时间和 UUID 降序取 30 条 | 全表扫描及排序，50,000 行 | 时间索引逆向扫描，30 行 | 29.8 → 0.157 ms |
| 固定时间边界后的 60 秒内完成统计 | 全表扫描，50,000 行 | `(completed_at,status)` 覆盖范围扫描，60 行 | 12.2 → 0.093 ms |

迁移用时约 3.45 秒，包含 Docker 执行和数据库连接开销。前后核对了查询输出，30 条记录与计数结果一致。`idx_task_history_created` 的索引顺序匹配无状态筛选时的 cursor 顺序，`idx_task_recent_completion` 先按完成时间定位，再从索引读取状态完成计数。部分 SQL 版本中的 `information_schema.TABLES` 大小估算受统计刷新影响，本轮证据只使用实际扫描行及计划耗时。

上一轮 Outbox 26.8 → 1.24 ms 来自将 OR 候选扫描改为分状态的现有索引分支。本轮 `004` 的两个索引作用于 `ai_text_task`，收益对应本页两个查询。Outbox 窗口领取继续按 `idx_outbox_due` 和 `idx_outbox_expired` 选候选，用事件主键、版本及到期条件更新。

迁移前需要核对实际 schema、备份和可用磁盘，选择长事务较少的窗口，并在复制环境评估 DDL 及副本负载。采用 `ALGORITHM=INPLACE, LOCK=NONE`，要求 MySQL 8/InnoDB 支持该在线 DDL；开始与提交阶段仍需 metadata lock。本轮将会话 metadata lock 等待上限设为 5 秒。回滚删除本次新增的两个二级索引，需要单独审批，源码提供 SQL。

相关文件 [迁移 SQL](../database/004_task_history_index.sql)、[回滚 SQL](../database/004_task_history_index.rollback.sql)、[对照脚本](../benchmarks/middleware/index_design.py)。关于 MySQL 写锁与 `SKIP LOCKED` 适用条件，见 [MySQL 8.0 手册](https://dev.mysql.com/doc/refman/8.0/en/innodb-locking-reads.html)。
