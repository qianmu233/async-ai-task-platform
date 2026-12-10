# P1-1 opt-in 本地 HTTP 对照

本目录仅包含独立 benchmark 的说明、统计脚本和报告，不改变正式接口或模型适配器。

实验基线为 `8f5ddf39c9a192037ec7150915543ef41fbe8ba5`。当前归档允许该基线之后仅包含本目录、benchmark 脚本与夹具的提交；只在 `benchmark/async-acceptance-latency` 分支运行。

需要现有 JDK 17、Maven 3.9.x 及已缓存依赖、Python 3.10+ 标准库。先将 `JAVA_HOME` 或 `P1_JAVA_HOME` 指向已安装的 JDK 17；也可显式传入通用参数 `-JavaHome <JDK17目录>`。

从项目根目录运行完整实验（本次归档核验没有重跑此命令）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/benchmark-async-acceptance.ps1 -RequestsPerRound 80 -WarmupPerRound 8 -Rounds 3
```

脚本先完整 offline Maven verify，再从本次可执行 JAR 提取现有运行依赖，启动本地负载驱动、共享 HTTP Provider、同步和异步服务共四个独立 JVM。所有 HTTP 限定 IPv4 loopback，子服务环境剔除外部模型/数据库/MQ/Redis配置。不安装软件、不调用外部模型、不操作Docker。参数默认每轮正式80次、预热8次、3轮；计数必须为8的倍数，轮数至少3。

每个并发批次完成后才发送下一批，避免异步队列积压污染后续组。HTTP批次吞吐与完整任务吞吐分别统计。保留默认2个Worker，不能将HTTP立即受理表述为模型推理或完整任务提速。

每轮原始数据与日志保存在 `target/async-acceptance-runs/<run>/`；通过后在 `results/<run>/` 留存报告、汇总和原始证据ZIP及SHA256。原始压缩包、日志和含本机绝对路径的元数据由本目录 `.gitignore` 排除，保留在本地。仓库仅归档脱敏环境、汇总、核验结果及真实请求摘录。新环境完整复现会生成新的run目录和原始数据，不能重建历史请求的逐条数值。

现有成果见 [工程报告](results/20261029T022311Z-7d3fe6de/REPORT.md)、[核验记录](results/20261029T022311Z-7d3fe6de/verification.json) 和 [简历版本](RESUME.md)。摘录用于展示数据结构，不能代替全量样本计算分位数。

只核验本地原始归档，不运行压测、JVM 或 HTTP：

```powershell
python benchmarks/async-acceptance-latency/verify.py --evidence "benchmarks/async-acceptance-latency/results/20261029T022311Z-7d3fe6de/raw-evidence.zip"
```

上述ZIP是本地可选文件，不随Git提交。若持有未压缩原始run目录，可将 `--evidence` 指向该目录；若只有Git中的材料，可查看已提交的核验记录和摘录，或按完整实验命令采集新的全量证据。`verify.py` 逐字段比较CSV与JSONL，从纳秒时间戳重算HTTP指标，并与合并/逐轮汇总交叉检查。

同步夹具位于 `src/test/java/benchmark/acceptance/AsyncAcceptanceBenchmark.java`，仅显式命令运行，包名不在正式组件扫描路径中；普通JUnit不自动执行benchmark。生产构建及已有测试断言不变。
