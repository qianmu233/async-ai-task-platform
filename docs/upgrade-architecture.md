# 异步任务处理与恢复

## 部署架构

```mermaid
flowchart LR
    C[浏览器或压测客户端] --> A[Spring Boot API]
    A -->|Lua 固定窗口| R[(Redis)]
    A -->|提交及历史查询| D[(MySQL 任务与 Outbox)]
    P[Outbox 定时派发] --> D
    P -->|持久消息及 Confirm| Q[(RabbitMQ 工作队列)]
    Q --> W1[Worker JVM A]
    Q --> W2[Worker JVM B 至 D]
    W1 --> M[模型 HTTP]
    W2 --> M
    W1 --> D
    W2 --> D
    W1 -->|确认后 ACK| Q
    W2 -->|确认后 ACK| Q
    W1 -->|确认停车发布| X[(停车队列)]
    W2 -->|确认停车发布| X
    T[超时扫描] --> D
```

实验中 API 与 Worker 使用同一 JAR。API 启用提交限流、定时派发和超时扫描，关闭 Rabbit 监听器。每个 Worker 默认启用四个消费线程、预取 1，关闭派发与扫描。Compose 支持单、双、四 Worker。模型并发的第一上限是本地线程或 Rabbit 消费线程数。模型适配器限制连接、整次 HTTP 请求和响应字节数。实验配置为请求上限 2.5 秒、执行期限 20 秒，留出存储写回和扫描时间。进程退出后，执行中的任务由数据库时钟驱动收敛。本地默认保留原有限线程池及内置模型 Mock。

## 状态机

```mermaid
stateDiagram-v2
    [*] --> PENDING: 创建任务及 Outbox
    PENDING --> RUNNING: 原子领取与执行令牌
    PENDING --> FAILED: 本地容量拒绝或已启用投递耗尽收敛
    RUNNING --> SUCCESS: 期限内持令牌保存输出
    RUNNING --> FAILED: 模型调用失败或执行超时
    SUCCESS --> [*]
    FAILED --> [*]
```

幂等键唯一约束决定并发写入的获胜者。等价输入返回已有任务，冲突输入返回 409。常规任务只有领取与终态两次版本递增。超时扫描先无锁选定候选，再按主键带状态和期限更新，避免先锁整段状态索引。晚到写回需同时匹配任务状态和执行令牌，并以获得数据库行锁后的语句时间判断是否逾期。

## 消息投递

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant D as MySQL
    participant P as Outbox Poller
    participant Q as RabbitMQ
    participant W as Worker
    participant M as Model
    C->>A: POST /api/tasks
    A->>D: 单事务写任务与 Outbox
    D-->>A: Commit
    A-->>C: 202 + taskId
    P->>D: 候选窗口，按主键、版本和到期条件领取并提交
    P->>Q: 同通道逐事件发布持久消息，每条独立 correlation
    par 发布确认与写回
        Q-->>P: 单事件 Confirm / Return
        P->>D: 按令牌批量标记 SENT，失败事件限次退避
    and 业务执行
        Q->>W: 投递消息
        W->>D: 短事务领取执行权
        W->>M: 有限期模型调用
        W->>D: 按令牌写终态
        W-->>Q: 手动 ACK
    end
```

Confirm 和 Return 共同决定发布成功。Broker 已接收但数据库尚未标记 SENT 时，租约到期可能重投。Worker 对已终态记录直接 ACK，运行中重复消息停车并由现有执行或超时扫描收敛。领取阶段的数据库错误可快速重试；实验启用了暂停冷却和恢复以归还未 ACK 消息。结果写回异常可能发生在提交前或提交后的响应丢失，Consumer 将其归为 `COMPLETION_UNKNOWN`，停车后不再次调用模型。消息交付采用至少一次策略，业务终态由 CAS 守护，外部服务是否已经执行和计费需要独立追踪。

Outbox 隔离代表投递尝试预算耗尽。实验部署可在同一个事务里将仍为 `PENDING` 的任务置为 `FAILED/DISPATCH_EXHAUSTED`，已经领取或结束的任务保留实际结果。早先发布确认若丢失，排队中的迟到消息可能遇到这个终态。已有部署的默认策略保留 `PENDING` 待人工核对与恢复。停车队列保留诊断消息，运维处理时要检查业务任务是否已有完成结果。传输侧业务标识只含 UUID，输入与输出从 MySQL 查询。单实验 Broker 和本机多 JVM 只覆盖当前拓扑的故障模式。

## 表结构和保留策略

| 表／索引 | 用途 |
| --- | --- |
| `ai_text_task.task_id` | ASCII UUID 主键，按 ID 领取、读状态和更新结果。 |
| `uk_task_idempotency_key` | 约束一个键只对应一个规范化输入。 |
| `idx_task_status_created` | 状态及创建时间筛选，InnoDB 二级索引含主键，可用于分页顺序。 |
| `idx_task_execution_deadline` | 按 `status`、`execution_deadline`、`task_id` 寻找过期执行者。 |
| `execution_token`、`execution_deadline` | 受保护 RUNNING 期间成对存在，完成后清除。 |
| `ai_task_outbox` | 事件 ID、任务外键、尝试次数、下一次尝试时间、认领令牌、租约、版本及结束元数据。 |
| `uk_outbox_task_type` | 每任务同类型事件唯一。 |
| `idx_outbox_due`、`idx_outbox_expired` | 待发与重试走 `next_attempt_at`，过期租约走 `locked_until`。每个状态分支先读有界候选，再按最早可处理时间合并。窗口 CAS 后只发布本次已领取的行。 |
| `004_task_history_index.sql` | 人工审批的可选迁移。按时间与 UUID 优化无状态筛选列表，按完成时间和状态优化近一分钟概览。 |

列表以 `(created_at, task_id)` 反向排序并以 cursor 继续读取。键保证同一时间戳下的稳定顺序，分页跨请求采用读取已提交视图，期间状态变化可能影响状态筛选后的集合。列表不返回输入或输出。实验部署的浏览器入口绑定回环地址。

建议上线前根据业务约定明确结果和幂等键保留期，例如结果 30 日，幂等记录至少覆盖客户端允许重试的期限。先做终态存量审计，并分批归档已核验的 `SUCCESS/FAILED` 和对应 `SENT` Outbox，保存必要的幂等映射。隔离事件及停车记录保留到人工处理完成；`PENDING`、`RUNNING`、待重试和已认领事件排除在清理范围之外。回收时由单独授权的维护角色按主键批次处理，先子表后父表，逐批验证外键、重复提交及查询影响。当前应用账号只需 SELECT/INSERT/UPDATE，实验保留数据以便复核。

相关实现：[任务仓库](../src/main/java/com/example/aitask/repository/JdbcTaskRepository.java)、[Outbox 仓库](../src/main/java/com/example/aitask/outbox/JdbcOutboxRepository.java)、[Rabbit Consumer](../src/main/java/com/example/aitask/messaging/RabbitTaskConsumer.java)。
