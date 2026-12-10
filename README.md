# Asynchronous AI Task Processing Platform

**大模型异步任务处理平台**

基于 Java 17、Spring Boot、MySQL、RabbitMQ 和 Redis 构建的高可靠异步 AI 任务处理平台，面向大模型调用耗时较长、任务重复提交、后台并发执行及可靠消息投递等场景。

通过 Transactional Outbox、消息确认机制、CAS 条件更新、执行令牌及 Redis Lua 限流，实现任务提交、后台执行和结果查询的解耦，并针对五万级任务负载下的 Outbox 消息积压进行性能优化。

`Java 17` `Spring Boot` `MySQL` `RabbitMQ` `Redis` `Lua` `Transactional Outbox` `CAS` `Docker`

## 1. 项目展示

<img width="2518" height="1217" alt="image" src="https://github.com/user-attachments/assets/0951b30a-41cb-4ab4-8845-593727161ae8" />


前端基于 [Shadcn Admin](https://github.com/satnaing/shadcn-admin) 开源项目进行二次开发，提供任务提交、运行状态、任务记录、执行时间线、队列投递及历史性能评测等功能。

## 2. 核心功能

| 功能 | 实现说明 |
|---|---|
| 异步任务处理 | 解耦 HTTP 任务受理、后台模型执行与结果查询 |
| 幂等提交 | 基于 MySQL 唯一约束处理并发重复请求 |
| 可靠消息投递 | Transactional Outbox、Publisher Confirm、Mandatory Return 和退避重试 |
| 可靠消息消费 | RabbitMQ 消费者手动 ACK 及异常分类处理 |
| 并发执行控制 | 使用 CAS 条件更新竞争任务执行权 |
| 任务状态保护 | 通过执行令牌、截止时间及状态校验拒绝异常结果覆盖 |
| 入口限流 | 使用 Redis Lua 实现原子固定窗口限流 |
| 性能优化 | 批量领取、逐条发布确认及批量状态写回 |
| 模型适配 | 支持 Mock 和 OpenAI-compatible HTTP 模型服务 |
| 任务监控 | 支持任务列表、执行时间线及历史压测结果展示 |

## 3. 应用场景

在企业 AI 助手、文本摘要、内容生成和长时间模型调用等场景中，同步请求需要等待模型执行完成，容易受到请求超时、重复提交及并发负载的影响。

本项目将模型调用封装为后台异步任务：

1. 客户端提交任务并获取任务 ID。
2. 后端持久化任务及待投递事件。
3. Outbox Dispatcher 将任务消息发送至 RabbitMQ。
4. Worker 领取任务并执行模型调用。
5. 客户端通过独立接口查询任务进度及最终结果。

系统通过可靠投递、幂等处理和状态保护机制，提高异步任务执行的可靠性。

## 4. 系统架构

```mermaid
flowchart TD
    U["客户端 / Shadcn Admin Frontend"] --> API["Spring Boot REST API"]
    API --> LIMIT["Redis Lua 入口限流"]
    LIMIT --> IDEM{"参数与幂等校验"}

    IDEM -->|相同幂等键与输入| OLD["返回已有任务 ID"]
    IDEM -->|参数异常或冲突| ERR["返回对应错误"]
    IDEM -->|新任务| TX["MySQL 本地事务"]

    TX --> TASK[("Task 表")]
    TX --> OUT[("Outbox 表")]
    TX --> ACCEPT["HTTP 202 / Task ID"]

    OUT --> CLAIM["Dispatcher 批量领取事件"]
    CLAIM --> PUB["逐条发布与 Confirm / Return"]
    PUB --> WRITEBACK["批量状态写回"]
    WRITEBACK --> OUT
    PUB -->|发布成功| MQ[("RabbitMQ")]
    WRITEBACK -->|失败事件退避重试| CLAIM

    MQ --> CON["RabbitTaskConsumer"]
    CON --> CAS{"CAS 条件领取"}

    CAS -->|领取成功| WORKER["TaskWorker"]
    CAS -->|重复消息或领取失败| SKIP["跳过重复执行"]

    WORKER --> MODEL["Mock / HTTP Model"]
    MODEL --> CHECK{"状态、令牌与截止时间校验"}
    CHECK -->|满足条件| SAVE["持久化执行结果"]
    CHECK -->|条件不满足| IGNORE["拒绝异常结果写回"]

    SAVE --> TASK
    SAVE --> ACK["消费者手动 ACK"]
    SKIP --> ACK
    IGNORE --> ACK

    TIMER["定时超时扫描"] --> TASK
    U --> QUERY["任务状态与结果查询"]
    QUERY --> TASK
```

### 4.1 三种任务执行模式

| 模式 | 执行方式 | 适用场景 |
|---|---|---|
| 本地模式 | 内存或任务存储 + 有界线程池 | 快速开发、离线演示与功能验证 |
| RabbitMQ 模式 | 消息发布 + RabbitMQ + Worker | 消息队列驱动的异步执行 |
| Outbox + RabbitMQ 模式 | MySQL 本地事务 + Outbox + RabbitMQ | 持久化任务、可靠消息投递与性能评测 |

默认使用 `memory/local/mock` 模式，便于无外部中间件环境下进行功能演示。

完整可靠消息链路通过 MySQL、RabbitMQ 和 Outbox 模式实现。

### 4.2 任务状态流转

```mermaid
stateDiagram-v2
    [*] --> PENDING: 创建任务
    PENDING --> RUNNING: Worker 条件领取成功
    PENDING --> FAILED: 排队拒绝等受控异常
    RUNNING --> SUCCESS: 执行成功且写回条件满足
    RUNNING --> FAILED: 模型异常或执行超时
    SUCCESS --> [*]
    FAILED --> [*]
```

任务超时后进入失败终态。迟到的模型响应不能覆盖已有终态。

## 5. 核心技术实现

### 5.1 幂等提交

通过幂等键和规范化任务输入识别重复请求。

- 首次提交：创建任务并返回任务 ID。
- 相同幂等键、相同输入：复用已有任务。
- 相同幂等键、不同输入：返回 HTTP 409 冲突。

MySQL 模式使用数据库唯一约束处理并发插入，避免多个请求重复创建相同任务。

### 5.2 Transactional Outbox 可靠消息投递

在同一个 MySQL 本地事务中写入任务记录及 Outbox 待投递事件，解决数据库任务创建与消息发送之间的双写一致性问题。

Outbox Dispatcher 通过版本号和认领令牌竞争事件处理权。

结合 RabbitMQ Publisher Confirm 和 Mandatory Return 区分消息发布成功、不可路由及其他异常情况。

对于发布失败的事件，保留持久化记录并根据退避策略进行重试。

该机制提供至少一次派发语义，并结合消费者幂等处理降低重复执行风险。

### 5.3 手动 ACK 与 CAS 条件更新

RabbitMQ Consumer 在完成相应业务处理后进行手动消息确认。

当消息重复投递或多个 Worker 同时竞争任务时，通过 MySQL 条件更新竞争执行权。

仅当任务仍处于允许领取的状态，并且条件更新成功时，Worker 才执行模型调用。

通过消息确认与条件更新相互配合，降低消息丢失和并发重复执行风险。

### 5.4 执行令牌与迟到结果保护

Worker 领取任务时建立执行令牌及截止时间。

模型结果写回时，同时校验：

- 任务是否仍处于 RUNNING 状态。
- 当前执行令牌是否匹配。
- 是否仍处于允许执行的时间范围内。

定时扫描组件负责处理超时任务。

如果模型在超时后返回结果，条件更新将拒绝该结果覆盖已有任务终态。

### 5.5 Redis Lua 原子限流

通过 Redis Lua 脚本实现基于请求来源的固定窗口限流，在一次原子执行中完成计数、过期时间设置及额度判断。

超过额度时返回 HTTP 429，Redis 不可用时按照配置进行受控异常处理。

限流用于控制任务提交速率，数据库唯一约束及条件更新负责幂等与状态一致性。

### 5.6 Outbox 性能瓶颈定位与优化

在五万级持续任务负载下，通过分阶段统计定位系统瓶颈：

- HTTP 任务受理。
- Outbox 事件等待与领取。
- RabbitMQ 消息发布确认。
- 消息队列等待。
- Worker 模型执行。
- 任务结果持久化。

原有逐条领取、发布确认和逐条状态写回模式产生较多数据库交互，导致消息派发能力无法持续满足任务提交速率。

优化方案：

```mermaid
flowchart LR
    subgraph BEFORE["优化前"]
        A1["逐条领取"] --> A2["发布确认"]
        A2 --> A3["逐条写回"]
        A3 --> A1
    end

    subgraph AFTER["优化后"]
        B1["批量领取"] --> B2["逐条发布确认"]
        B2 --> B3["批量状态写回"]
        B3 --> B1
    end
```

通过批量领取和批量写回减少数据库往返及事务开销，同时保留逐条消息确认、事件处理权校验和异常重试机制。

批量写回根据每条事件的实际确认结果执行，不将整个批次无条件标记为成功。

### 5.7 模型适配与错误处理

通过统一 ModelClient 接口支持：

- Mock Provider：确定性响应、可配置延迟及异常注入。
- OpenAI-compatible HTTP Provider：支持兼容模型接口调用。

对连接超时、请求异常、HTTP 状态码、响应体大小及格式异常进行受控处理。

模型调用与任务状态持久化分阶段执行。

## 6. 实验与工程成果

### 6.1 五万级任务性能优化实验

在真实 MySQL、RabbitMQ、Redis 环境下开展优化前后的同配置对照压测。

| 实验配置 | 参数 |
|---|---|
| 任务数量 | 每组50,000条 |
| 任务提交速率 | 65任务/s |
| Worker 数量 | 2 |
| 模型调用方式 | HTTP Mock |
| 模拟模型延迟 | 20–50 ms |
| 对照方案 | 逐条派发 vs. 批量领取与批量写回 |

实验结果：

| 指标 | 优化前 | 优化后 |
|---|---:|---:|
| 成功完成任务 | 50,000 | 50,000 |
| HTTP 受理 P95 | 18.56 ms | 18.82 ms |
| 端到端 P95 | 189.80 s | **190.32 ms** |
| 任务完成吞吐量 | 51.26任务/s | **64.99任务/s** |
| Outbox 待投递事件采样峰值 | 9,503 | **8** |

主要成果：

- 任务完成吞吐量提升 **26.8%**。
- Outbox 待投递事件采样峰值下降约 **99.92%**。
- 端到端 P95 降低约 **99.90%**。

优化前的系统处理能力低于持续输入速率，导致大量任务等待派发。优化后，消息派发与任务处理能力基本追上输入速率，显著减少任务排队等待。

上述端到端延迟改善主要来自 Outbox 积压缓解，并非模型推理速度提升。

### 6.2 并发幂等与可靠性验证

| 验证场景 | 实际结果 |
|---|---|
| 80个同幂等键并发请求 | 仅创建1条任务 |
| 消息重复投递验证 | 对应4次重投测试仅触发1次模型调用 |
| 发布失败及重试 | 验证事件保留与恢复派发 |
| Worker 并发领取 | 验证条件更新及执行权控制 |
| 执行超时 | 按预期进入失败终态 |
| 迟到模型结果 | 拒绝覆盖已有终态 |
| 自动化回归测试 | **151项通过** |

上述测试验证了相应故障场景中的可靠性机制，不代表任意外部模型调用都能保证严格 Exactly-once。

### 6.3 真实模型功能验证

通过独立的真实 DeepSeek 模型任务验证模型接口适配、异步执行及结果查询能力。

真实模型功能验证与 HTTP Mock 性能压测分别进行，不将 Mock 压测结果描述为真实模型推理性能。

### 6.4 历史同步与异步受理对照

早期实验使用固定1,000ms Mock 模型延迟、2个 Worker、8并发，同步与异步各测量240次请求。

| 计时范围 | P95 |
|---|---:|
| 同步接口等待模型后返回 | 1,019.125 ms |
| 异步 POST 返回任务 ID | **2.245 ms** |
| 异步提交至观察到任务完成并取回结果 | 4,059.827 ms |

异步受理接口响应时间下降约99.78%。

该实验用于说明任务受理与模型执行解耦的价值，不能将异步受理时间直接解释为完整任务执行时间。

本实验与五万级任务性能优化实验采用不同配置及统计口径。

## 7. 技术栈

| 技术 | 用途 |
|---|---|
| Java 17 / Spring Boot | 后端服务与 REST API |
| Spring JDBC / MySQL 8 | 任务持久化、唯一约束及 CAS 条件更新 |
| Transactional Outbox | 任务创建与消息投递的可靠协调 |
| Spring AMQP / RabbitMQ | 异步消息派发、发布确认及手动 ACK |
| Redis / Lua | 原子固定窗口限流 |
| Java HttpClient | OpenAI-compatible 模型接口适配 |
| Shadcn Admin | 开源任务监控前端二次开发 |
| Docker / Docker Compose | 本地依赖及实验环境 |
| JUnit 5 / Maven | 自动化测试及项目构建 |

具体依赖版本见 [pom.xml](pom.xml) 及前端依赖配置。

## 8. HTTP API

| 接口 | 功能 | 主要响应 |
|---|---|---|
| `POST /api/tasks` | 创建或复用任务 | 新任务202；幂等复用200 |
| `GET /api/tasks/{id}` | 查询任务状态 | 成功200；不存在404 |
| `GET /api/tasks/{id}/result` | 查询任务执行结果 | 处理中202；成功200；失败409 |

### 任务提交示例

```powershell
$body = @{
    idempotencyKey = "demo-001"
    input = "请对这段文本进行摘要"
} | ConvertTo-Json

$task = Invoke-RestMethod `
    -Method Post `
    -Uri "http://127.0.0.1:8081/api/tasks" `
    -ContentType "application/json; charset=utf-8" `
    -Body ([Text.Encoding]::UTF8.GetBytes($body))

Invoke-RestMethod `
    "http://127.0.0.1:8081/api/tasks/$($task.taskId)"

Invoke-RestMethod `
    "http://127.0.0.1:8081/api/tasks/$($task.taskId)/result"
```

## 9. 快速启动

### 9.1 环境要求

- JDK 17
- Maven
- Node.js
- Docker Desktop / Docker Compose（使用完整中间件模式时）
- MySQL 8、RabbitMQ、Redis（使用对应功能时）
- OpenAI-compatible 模型服务及 API Key（真实模型模式）

### 9.2 克隆项目

```bash
git clone https://github.com/qianmu233/async-ai-task-platform.git
cd async-ai-task-platform
```

### 9.3 Windows 一键启动

完成必要的环境配置后，执行项目提供的启动脚本：

```text
启动异步任务平台.bat
```

默认前端访问地址：

```text
http://127.0.0.1:5173
```

默认后端访问地址：

```text
http://127.0.0.1:8081
```

支持本地 Mock 模式以及配置 MySQL、RabbitMQ 和 Redis 的完整异步任务模式。

具体运行模式和中间件启动参数以项目实际配置为准。

### 9.4 后端独立启动

```powershell
mvn -B -ntp verify

java -jar target/ai-task-platform-0.1.0-SNAPSHOT.jar --debug=false
```

默认使用 `memory/local/mock` 模式。

完整中间件模式配置参见 [启动与部署指南](docs/demo-guide.md)。

### 9.5 主要配置

| 配置类型 | 环境变量 |
|---|---|
| 存储与派发 | `TASK_STORAGE_MODE`、`TASK_MESSAGING_MODE`、`TASK_OUTBOX_ENABLED` |
| MySQL | `AI_TASK_DB_HOST`、`AI_TASK_DB_PORT`、`AI_TASK_DB_USERNAME`、`AI_TASK_DB_PASSWORD` |
| RabbitMQ | `RABBITMQ_HOST`、`RABBITMQ_PORT`、`RABBITMQ_USERNAME`、`RABBITMQ_PASSWORD` |
| Redis 限流 | `TASK_RATE_LIMIT_ENABLED`、`REDIS_HOST`、`REDIS_PORT`、`REDIS_PASSWORD` |
| Worker | `TASK_WORKERS`、`TASK_QUEUE_CAPACITY` |
| 执行期限 | `TASK_EXECUTION_TIMEOUT_ENABLED`、`TASK_EXECUTION_TIMEOUT_MS` |
| 模型服务 | `MODEL_MODE`、`MODEL_BASE_URL`、`MODEL_API_KEY`、`MODEL_NAME` |

完整配置见 [application.yml](src/main/resources/application.yml)。

敏感信息通过本地环境配置传入，公开仓库不包含实际认证凭据。

## 10. 项目目录

| 目录 | 主要职责 |
|---|---|
| `src/main/` | 后端业务源码及运行配置 |
| `src/test/` | 自动化测试 |
| `frontend/` | 独立任务监控前端 |
| `database/` | 数据库建表与迁移脚本 |
| `config/` | 运行配置示例 |
| `scripts/` | 功能验证、性能测试及复现脚本 |
| `docs/` | 系统设计、实验记录及部署说明 |


## 11. 技术文档

- [启动与部署指南](docs/demo-guide.md)
- [系统设计与源码导读](docs/project-review.md)
- [MySQL 持久化设计](docs/persistence-design.md)
- [RabbitMQ 派发设计](docs/rabbitmq-design.md)
- [Outbox 迁移与实现](docs/outbox-migration-review.md)
- [Worker 执行权管理](docs/worker-lease-migration-review.md)
- [Redis 限流验证](docs/phase3b-verification.md)
- [模型 HTTP 接口适配](docs/phase4c-verification.md)
- [故障及性能验证](docs/phase5-verification.md)

## 12. 开源来源与许可证

项目自有源码采用 Apache License 2.0，完整许可条款见 [LICENSE](LICENSE)。

前端基于 [Shadcn Admin](https://github.com/satnaing/shadcn-admin) 开源项目进行二次开发，保留上游许可证及版权声明。

第三方组件及依赖许可信息见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

本项目的主要开发工作集中在异步任务调度、可靠消息投递、并发状态控制、任务幂等、超时保护、性能瓶颈定位及批处理优化。

欢迎通过 Issues 交流问题与改进建议。
