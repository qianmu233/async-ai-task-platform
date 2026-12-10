# 实验与演示手册

## 启动与隔离

项目根目录执行下列命令。基础模式可以在不启用 Docker 的机器上演示任务与结果。完整模式的 MySQL 和 Redis 不发布宿主端口，Rabbit 管理端口和应用仅映射到 `127.0.0.1`。两个 Worker、API 及 Mock 端口分别为 18082、18083、18081、18085，Rabbit 管理为 18673。Compose 独立命名卷和网络以 `p1-ai-task-upgrade` 为前缀，应用 schema 为 `ai_task_platform`，队列前缀为 `p1.upgrade.lab`，Redis 限流键前缀为 `p1:ai-task:upgrade:submit:v1`。用 `-Project p1-ai-task-upgrade-<suffix>` 加端口环境变量可建立独立对照栈。

```powershell
.\start-demo.bat
.\stop-demo.bat
.\start-lab.bat
.\stop-lab.bat
```

如果已经构建指定 JAR，可传 `-SkipBuild`。`LAB_JAR` 可在进程环境里选择预构建 JAR，Compose 文件中的路径相对于 `infra/`。`LAB_LISTENER_CONCURRENCY` 每实例默认 4，`LAB_DB_POOL_SIZE` 每进程默认 12，两个 Worker 的消费者总数为 8。`LAB_RATE_ENABLED` 默认开启，`LAB_RATE_MAX` 默认 100000，`LAB_RATE_WINDOW_MS` 默认 1000。需要看到 429 时可改为每秒 100 或更少，并使用专用实验栈。启用或关闭限流要重建相应 API 进程。Broker、Redis 和 MySQL 保留其命名卷。

Actuator 默认仅暴露 `/actuator/health`，实验 Compose 同时暴露 `/actuator/metrics` 与 `/actuator/prometheus`。在 Worker 端口查看各自的 `task.model.duration`、`task.worker.deliveries` 和 `task.executions`；在 API 端口查看 `task.submissions`、`task.outbox` 和 `http.server.requests`。共同指标包含 JVM 内存、GC、存活线程和 Hikari 池。Outbox 发送日志附带任务与事件 ID，Worker 的异常诊断在 `task.id` MDC 下记录。浏览器卡片直接读取 `/api/operations`，RabbitMQ 数字为 ready 消息及实际消费者数，最近一分钟吞吐按 60 秒窗口计算。

## 浏览器演示

1. 打开 `http://127.0.0.1:18080/` 或 `http://127.0.0.1:18081/`，选择“文本摘要”，提交后查看任务 ID、排队时间和结果。
2. 保持输入与幂等键，再按“提交任务”。页面显示“幂等复用原任务”。改输入而保留键会得到冲突并保留原任务。
3. 生成新键，选择“模型响应异常”。历史筛选为“失败”，可以复查稳定错误码。完整模式通过真实 HTTP 处理无效的 Mock 响应。
4. 完整模式查看当前运行任务、RabbitMQ 消费者、待发 Outbox 与近一分钟成功率。可在展示时暂停两个专用 Worker，提交少量任务，观察 ready 增长，再恢复消费。完整自动化用例见下方。

## 复现性能与故障

需要 Python 3.12、Docker CLI。压力和故障脚本检查当前端口所属的 Compose API 和 Mock 容器，以及 Worker 的模型目的地。稳定性、故障、纯吞吐应按批次执行，以便逐条对账。所有脚本都只接受回环地址和专用 Compose 项目。

```powershell
mvn -B verify
python benchmarks/middleware/load.py --label warmup --requests 200 --concurrency 10
python benchmarks/middleware/load.py --label multi-c10 --requests 1000 --concurrency 10
python benchmarks/middleware/load.py --label multi-c50 --requests 1000 --concurrency 50
python benchmarks/middleware/load.py --label multi-c100 --requests 10000 --concurrency 100
python benchmarks/middleware/load.py --label burst-c500 --requests 1000 --concurrency 500
python benchmarks/middleware/load.py --label stability-30min --concurrency 50 --rate 8 --duration-seconds 1800
python benchmarks/middleware/load.py --label multi-paced-50k --requests 50000 --concurrency 100 --rate 65 --drain-timeout 900
python benchmarks/middleware/k6_lab.py
python benchmarks/middleware/faults.py
python benchmarks/middleware/mysql_plans.py --rows 50000
python benchmarks/middleware/mysql_plans.py --observe-outbox
mvn -B '-Dplatform.build.directory=target/upgrade/comparison-build' verify
python benchmarks/middleware/compare_modes.py
```

`load.py` 写入每次 POST 的时间与结果、MySQL 任务与事件、抽样结果摘要、Mock 请求计数和定时采集的指标。未收敛、未关联、版本异常、重复外部模型请求、未允许的错误或 HTTP 状态会使脚本失败。`k6_lab.py` 使用 k6 容器的开放到达模型，在 70 秒内提升到目标 150 请求/秒后降载，记录掉队迭代、HTTP 结果及数据库核对。`mysql_plans.py` 仅新增带唯一命名空间的合成历史记录并执行查询计划，批量更新在本轮记录上演练后回滚。新索引需单独批准并人工执行 `database/004_task_history_index.sql`。

六类任务均由本项目编写短文本样例，通过任务名称、可变长度和唯一运行标识形成 AI 业务仿真输入，未使用外部语料或个人数据。Mock 模型请求通过正式 OpenAI-compatible HTTP 适配器送出。Mock 服务基于输入哈希确定延迟和异常命中，`LAB_MOCK_DELAY_MS`、`LAB_MOCK_JITTER_MS`、`LAB_MOCK_ERROR_PCT` 可调整。Mock 输出用于核对整个链路，内容是确定性的请求摘要标记。历史同步对照与线程池对照在 `benchmark/async-acceptance-latency` 分支使用原有 `scripts/benchmark-async-acceptance.ps1` 复现；升级分支的 10、50、100 档使用 `compare_modes.py`。`verify_lease.py --project <独立对照栈名>` 会暂时暂停该栈 API 的扫描器，在两个真实 JDBC 会话上检查迟到写回，再恢复 API。

若执行小规模真实模型调用，在单独的实验部署进程中明确填写 HTTPS `LAB_MODEL_BASE_URL`、`LAB_MODEL_NAME`、`LAB_PROVIDER_API_KEY`，设 `LAB_MODEL_HTTP=false`，并按提供方超时预算相应调整 `LAB_MODEL_TIMEOUT_MS` 和 `LAB_EXECUTION_TIMEOUT_MS`。凭据只放在本地进程环境中。完成后停止该实验栈，并使用新的 Mock 环境运行压测。工具逐条校验任务和模型调用，任何外部 API 的额度、计费和认证由提供方配置决定。

相关说明：[升级前审计](upgrade-baseline.md)、[架构与状态机](upgrade-architecture.md)、[技术选型与面试](upgrade-interview.md)。

## 第二轮对照与专项复现

按 A、B、C 顺序运行，避免共用测试端口或同时进行高负载测试。A、B 需要报告中记录的原始构建产物，C 可从本分支重建。每组采用独立 Compose 项目。核心脚本先预热，再运行三轮 1,000 条、万级及五万级。C 的 `Remaining` 选项使用独立项目重跑 30 分钟及扩展矩阵，保留此前核心证据。也可用 `Extended` 一次运行全部实验，或通过 `Stability`、`HighLoad` 与 `Topology` 分批复验。稳定性复测为每次 POST 建立新 HTTP 连接，保留每个连接失败的类型及严格对账。

```powershell
.\scripts\benchmark-round2.ps1 -Variant A -Jar target/upgrade/final/ai-task-platform-0.1.0-SNAPSHOT.jar
.\scripts\benchmark-round2.ps1 -Variant B -Jar target/round2/build-b/ai-task-platform-0.1.0-SNAPSHOT.jar
mvn -B '-Dplatform.build.directory=target/round2/build-c' verify
.\scripts\benchmark-round2.ps1 -Variant C -Jar target/round2/build-c/ai-task-platform-0.1.0-SNAPSHOT.jar -Suite Extended
python benchmarks/middleware/evaluate_round2.py
```

在另一独立栈验收故障和并发窗口。窗口专项使用两个真实数据库会话对齐候选读取，仅操作本轮生成的任务及事件。账务或真实模型环境应另起部署。

```powershell
$env:LAB_JAR=(Resolve-Path 'target/round2/build-c/ai-task-platform-0.1.0-SNAPSHOT.jar').Path
.\start-lab.bat -Project p1-ai-task-upgrade-r2fault -SkipBuild
python benchmarks/middleware/faults.py --project p1-ai-task-upgrade-r2fault --build target/round2/build-c --output target/round2/faults
python benchmarks/middleware/verify_lease.py --project p1-ai-task-upgrade-r2fault --build target/round2/build-c --output target/round2/faults
python benchmarks/middleware/verify_outbox_window.py --project p1-ai-task-upgrade-r2fault --api http://127.0.0.1:18081 --mock http://127.0.0.1:18085
python benchmarks/middleware/browser_smoke.py --mode rabbit --project p1-ai-task-upgrade-r2fault --url http://127.0.0.1:18081/ --mock http://127.0.0.1:18085 --output target/round2/browser
.\stop-lab.bat -Project p1-ai-task-upgrade-r2fault
```

专项观察 Outbox 时，设置 `LAB_OUTBOX_POLLER_ENABLED=false` 启动另一个专用 Mock 栈。使用 `outbox_backlog.py prepare` 提交唯一命名任务及保存执行计划。设置该变量为 `true`，在同一栈重启 API，再用 `outbox_backlog.py verify` 对账。两阶段传相同的 `--project`、`--api`、`--mock`、`--output`。该配置用于受控注入测试。

完整 Compose 模式以 `$env:LAB_TRACE_LEVEL='DEBUG'` 启动，可按任务 UUID 关联 `TASK_PHASE` 记录。直接启动 JAR 时相应的 Spring 环境变量为 `LOGGING_LEVEL_COM_EXAMPLE_AITASK_TRACE=DEBUG`。在 API 与 Worker 端分别访问 `/actuator/prometheus`，聚合 `task_stage_duration_seconds` 直方图。任务和事件 ID 留在结构化日志中。阶段标签是固定集合，避免时间序列基数随任务数增长。Rabbit 消费线程的在途情况用监听并行度、ready、unacknowledged 与 Worker 阶段统计交叉检查。本地模式可直接观察 executor 活跃数和排队数。
