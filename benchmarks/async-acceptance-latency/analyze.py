"""Standard-library-only environment capture, raw-data validation and report generator."""
import argparse
import csv
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import statistics
import sys
import zipfile


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def capture(path):
    info = {"platform": platform.platform(), "python": sys.version, "logicalProcessors": os.cpu_count()}
    if os.name == "nt":
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            info["cpu"] = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
        class Memory(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong) for name in ["physical", "available", "pagefile", "availablePagefile", "virtual", "availableVirtual", "extended"]]
        memory = Memory()
        memory.length = ctypes.sizeof(memory)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
            raise OSError("GlobalMemoryStatusEx failed")
        info.update(physicalMemoryBytes=memory.physical, availableMemoryBytesAtStart=memory.available)
    write(path, info)


def stats(values):
    values = sorted(values)
    return {"n": len(values), "mean": statistics.mean(values), "p50": values[math.ceil(.5 * len(values)) - 1],
            "p95": values[math.ceil(.95 * len(values)) - 1]}


def analyze(run):
    result, manifest, metadata, machine = [read(run / name) for name in ["result.json", "manifest.json", "run-metadata.json", "machine.json"]]
    assert result["passed"], "Run failed; do not generate success claims"
    assert all(not item["alive"] for item in read(run / "cleanup.json")), "Child JVM still alive"
    records = []
    for path in sorted((run / "raw").glob("*.jsonl")):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        with path.with_suffix(".csv").open(encoding="utf-8", newline="") as stream:
            csv_rows = list(csv.DictReader(stream))
        assert len(rows) == len(csv_rows)
        for row, csv_row in zip(rows, csv_rows):
            assert row["key"] == csv_row["key"] and row["httpMs"] == float(csv_row["httpMs"])
        records.extend(rows)
    assert len(records) == result["expectedProviderCalls"]
    assert len({r["key"] for r in records}) == len(records)
    assert len({r["taskId"] for r in records}) == len(records)
    assert all(r["httpSuccess"] and r["taskSuccess"] and r["error"] == "" for r in records)
    measured = [r for r in records if r["phase"] == "test"]
    provider = [json.loads(line) for line in (run / "provider-requests.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(provider) == len(records) and all(not r["error"] for r in provider)
    assert all(r["actualSleepMs"] >= r["configuredDelayMs"] - 1 for r in provider)
    assert [r["call"] for r in sorted(provider, key=lambda r: r["call"])] == list(range(1, len(provider) + 1))
    groups = [g for g in result["groups"] if g["phase"] == "test"]
    pooled = []
    for delay in [300, 500, 1000]:
        for concurrency in [1, 4, 8]:
            for mode in ["sync", "asyn"]:
                rows = [r for r in measured if (r["delayMs"], r["concurrency"], r["mode"]) == (delay, concurrency, mode)]
                rounds = [g for g in groups if (g["delayMs"], g["concurrency"], g["mode"]) == (delay, concurrency, mode)]
                assert len(rounds) == manifest["rounds"]
                assert len(rows) == manifest["rounds"] * manifest["requestsPerModePerRound"]
                http_ns, task_ns = sum(g["httpWindowNs"] for g in rounds), sum(g["taskWindowNs"] for g in rounds)
                entry = {"delayMs": delay, "concurrency": concurrency, "mode": mode, "requests": len(rows),
                         "httpSuccess": sum(r["httpSuccess"] for r in rows), "httpFailures": sum(not r["httpSuccess"] for r in rows),
                         "taskSuccess": sum(r["taskSuccess"] for r in rows), "taskFailures": sum(not r["taskSuccess"] for r in rows),
                         "httpBatchRps": len(rows) * 1e9 / http_ns, "completeWorkloadRps": len(rows) * 1e9 / task_ns}
                for metric in ["httpMs", "observedCompletionMs", "serverQueueMs", "serverExecutionMs", "serverCompletionMs"]:
                    entry[metric] = stats([r[metric] for r in rows])
                # Cross-check the independently recomputed HTTP percentiles and round sample counts.
                for g in rounds:
                    subset = [r["httpMs"] for r in rows if r["round"] == g["round"]]
                    assert abs(stats(subset)["p95"] - g["httpLatencyMs"]["p95"]) < 1e-8
                pooled.append(entry)
    comparisons = []
    for sync, asynchronous in zip(pooled[::2], pooled[1::2]):
        before, after = sync["httpMs"]["p95"], asynchronous["httpMs"]["p95"]
        comparisons.append({"delayMs": sync["delayMs"], "concurrency": sync["concurrency"],
                            "syncP95Ms": before, "asyncP95Ms": after, "p95DeltaMsAsyncMinusSync": after - before,
                            "p95RelativeChangePercent": (after - before) / before * 100,
                            "p95ReductionMs": before - after, "p95ReductionPercent": (before - after) / before * 100})
    summary = {"run": manifest["run"], "pooled": pooled, "comparisons": comparisons,
               "measuredRequests": len(measured), "warmupRequests": len(records) - len(measured), "failures": [],
               "providerSleepMs": {str(d): stats([r["actualSleepMs"] for r in provider if r["configuredDelayMs"] == d]) for d in [300, 500, 1000]}}
    write(run / "summary.json", summary)
    flat = []
    for row in pooled:
        entry = {k: v for k, v in row.items() if not isinstance(v, dict)}
        for k, values in row.items():
            if isinstance(values, dict):
                entry.update({f"{k}_{stat}": value for stat, value in values.items()})
        flat.append(entry)
    with (run / "summary.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(flat[0]))
        writer.writeheader(); writer.writerows(flat)
    f = lambda v: f"{v:.3f}"
    report = ["# P1-1 异步任务受理 HTTP 对照实验（实测）", "", "本报告由原始逐请求 JSONL 自动计算，CSV 交叉核对通过。", "",
              f"- Git 基线：`{metadata['gitHead']}`；分支：`{metadata['branch']}`。生产源码、pom.xml、已有测试断言与 README 未修改。",
              f"- 时间：{manifest['startedUtc']} 至 {result['finishedUtc']}（UTC；用户时区 Asia/Shanghai）。",
              f"- 机器：{machine.get('cpu', 'unknown')}；{machine['logicalProcessors']} 逻辑处理器；物理内存 {machine.get('physicalMemoryBytes', 0) / 2**30:.2f} GiB；{machine['platform']}。",
              f"- JDK：{manifest['java']}，通过 JAVA_HOME 指定；每个 JVM `-Xms128m -Xmx256m`。Maven 版本保存在本地 maven-version.txt。",
              f"- 固定四个 JVM（负载驱动、Mock HTTP Provider、同步 Spring Boot、异步 Spring Boot），两业务服务始终存活，每次只压一种模式。进程 PID/端口仅保存在本地 manifest.json。",
              f"- 300/500/1000ms × 并发1/4/8 × 两模式；每组 {manifest['rounds']} 轮，每轮预热 {manifest['warmupPerModePerRound']} 次、正式 {manifest['requestsPerModePerRound']} 次；正式 {len(measured)} 次、预热 {len(records)-len(measured)} 次。",
              f"- 所有请求、任务结果及 Provider 调用计数一致：{len(records)} 次；正式 HTTP/任务失败均为0，预热失败0，Provider异常0。失败文件 failures.json 为空数组。",
              "", "## HTTP 响应对照", "", "所有时间单位为 ms；每种模式每格 n=" + str(manifest['rounds'] * manifest['requestsPerModePerRound']) + "。p95变化=异步−同步；相对变化=(异步−同步)/同步，负值表示降低。", "",
              "| Mock延迟 | 并发 | 同步p50 | 同步p95 | 同步均值 | 异步p50 | 异步p95 | 异步均值 | p95变化ms | p95相对变化 | 同步/异步成功数 |",
              "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for s, a, change in zip(pooled[::2], pooled[1::2], comparisons):
        report.append(f"| {s['delayMs']} | {s['concurrency']} | {f(s['httpMs']['p50'])} | {f(s['httpMs']['p95'])} | {f(s['httpMs']['mean'])} | {f(a['httpMs']['p50'])} | {f(a['httpMs']['p95'])} | {f(a['httpMs']['mean'])} | {change['p95DeltaMsAsyncMinusSync']:+.3f} | {change['p95RelativeChangePercent']:+.2f}% | {s['httpSuccess']}/{a['httpSuccess']} |")
    report += ["", "## 批次 HTTP 吞吐与完整任务吞吐", "", "HTTP批次RPS=成功POST数/各批首个POST开始至最后响应完成窗口之和；不计批间等待。完整任务RPS=完成数/批次总时长之和，包含等待任务、状态轮询和结果核验。两者不能互换，HTTP批次RPS不表示持续受理容量。", "",
               "| Mock延迟 | 并发 | 同步HTTP批次RPS | 异步HTTP批次RPS | 同步完整任务RPS | 异步完整任务RPS |",
               "|---:|---:|---:|---:|---:|---:|"]
    for s, a in zip(pooled[::2], pooled[1::2]):
        report.append(f"| {s['delayMs']} | {s['concurrency']} | {f(s['httpBatchRps'])} | {f(a['httpBatchRps'])} | {f(s['completeWorkloadRps'])} | {f(a['completeWorkloadRps'])} |")
    report += ["", "## 异步完整任务完成时间", "", "客户端观察完成=POST开始至首次GET观察到终态；轮询间隔10ms，包含HTTP/轮询及同批协调开销，未包含最终结果GET。服务端完成=completedAt−createdAt，排队=startedAt−createdAt，执行=completedAt−startedAt。服务端字段为wall clock，仅同一服务内相减。同步对应指标亦保存在summary.csv/json。", "",
               "| Mock延迟 | 并发 | 观察完成p50 | 观察完成p95 | 观察完成均值 | 服务端完成p95 | 排队p95 | 执行p95 |",
               "|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for a in pooled[1::2]:
        report.append(f"| {a['delayMs']} | {a['concurrency']} | {f(a['observedCompletionMs']['p50'])} | {f(a['observedCompletionMs']['p95'])} | {f(a['observedCompletionMs']['mean'])} | {f(a['serverCompletionMs']['p95'])} | {f(a['serverQueueMs']['p95'])} | {f(a['serverExecutionMs']['p95'])} |")
    report += ["", "## 公平性、统计与适用范围", "",
               "- 两服务使用同一生产模型适配器和同一个回环Mock HTTP Provider、相同正文/模型输出与响应字段、等长唯一幂等键、相同连接超时及Tomcat配置。HTTP计时使用System.nanoTime，止于完整接收响应体，JSON解析在计时之后。",
               "- 同步夹具调用现有TaskService公开构造器，以直接执行器运行原TaskWorker；然后重读最终任务状态并返回200/SUCCESS。异步调用原POST /api/tasks，返回202及提交时状态。同步有额外的最终状态读取；没有实现真实模型推理，也没有比较同语义的端到端返回结果接口。",
               "- 同步模型调用占用HTTP线程，可同时执行至客户端并发数；异步保留默认2 Worker/64队列。因此并发4/8时异步存在排队，完整任务时间可能更长。结果只说明提交响应与等待完成的差异，不宣称模型推理提速或严格端到端性能提升。",
               "- 每批同时释放C个POST并等待该批全部终态、核验输出，再发下一批；不会将快速提交累积成队列过载。并发指批次POST并发，非持续无限入队负载。",
               "- 每个模式每轮同量预热；固定seed=20261029打乱9格顺序，并交替两模式先后。并非每轮冷启动，未固定CPU频率/系统后台负载。",
               "- nearest-rank百分位按逐请求原始样本合并重算，不平均各轮p95；逐轮结果保存在raw/*-summary.json。样本规模有限，未建立置信区间，不能推导生产容量、HA或线上SLA。",
               "- Mock的固定值是Thread.sleep目标延迟，实际调度延迟另存provider-requests.jsonl；提供300/500/1000ms各自实测均值/p50/p95于summary.json。",
               "- memory/local模式，未连接MySQL、RabbitMQ、Redis或真实/付费模型；无Docker操作。所有本轮子JVM均已退出，见cleanup.json。", "",
               "## 原始证据与复现", "", "```powershell", "powershell -NoProfile -ExecutionPolicy Bypass -File scripts/benchmark-async-acceptance.ps1 -RequestsPerRound 80 -WarmupPerRound 8 -Rounds 3", "```", "",
               "前置：设置JAVA_HOME或P1_JAVA_HOME为现有JDK17；位于benchmark分支，历史基线是HEAD祖先且仅有允许的benchmark变更；Python标准库与Maven缓存齐全。脚本使用offline Maven verify，不安装软件或下载依赖。每次创建新run目录，保留旧记录。以下全量原始证据是本地文件，由.gitignore排除，不随Git提交；新环境可按上述命令重新采集。",
               "", "- raw/*.csv 与 raw/*.jsonl：每个延迟/并发/轮次/模式的预热和正式记录。",
               "- raw/*-summary.json、summary.csv/json、result.json：逐轮和合并统计。",
               "- manifest.json、machine.json、run-metadata.json、artifact-hashes.json：环境、配置、HEAD、源码及产物哈希。",
               "- provider-requests.jsonl、provider.log、sync.log、asyn.log、driver.log、verify.log、tests.json、cleanup.json：调用、异常、构建及生命周期证据。",
               "- raw-evidence.zip 保存完整原始证据与原测试XML（不含构建依赖/JAR）；archive-sha256.txt 可核验归档完整性。", "", "## 简历成果（仅本轮实测范围）", ""]
    target = next(c for c in comparisons if c["delayMs"] == 1000 and c["concurrency"] == 8)
    chosen = next(a for a in pooled if a["delayMs"] == 1000 and a["concurrency"] == 8 and a["mode"] == "asyn")
    report += [f"1. 基于 Java 17、Spring Boot 与有界线程池实现异步任务受理；在本地固定1000ms Mock HTTP、8并发、3轮共{chosen['requests']}次/模式的对照中，HTTP响应p95由{target['syncP95Ms']:.2f}ms降至{target['asyncP95Ms']:.2f}ms，降低{target['p95ReductionPercent']:.2f}%（memory/local模式）。",
               f"2. 构建覆盖3档模型延迟×3档并发的可复现HTTP验收，完成{len(measured)}次正式请求及结果核验、失败0次，分离统计任务受理、排队和最终完成时延，留存逐请求CSV/JSON与环境证据。", ""]
    (run / "REPORT.md").write_text("\n".join(report), encoding="utf-8")
    delivery = Path(__file__).resolve().parent / "results" / metadata["runId"]
    delivery.mkdir(parents=True, exist_ok=False)
    for name in ["REPORT.md", "summary.csv", "summary.json", "manifest.json", "run-metadata.json", "machine.json", "tests.json", "artifact-hashes.json", "failures.json", "cleanup.json"]:
        (delivery / name).write_bytes((run / name).read_bytes())
    archive = delivery / "raw-evidence.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as stream:
        for path in sorted(run.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(run)
            if relative.parts[0] == "build" and (len(relative.parts) < 2 or relative.parts[1] != "surefire-reports"):
                continue
            stream.write(path, relative.as_posix())
    (delivery / "archive-sha256.txt").write_text(hashlib.sha256(archive.read_bytes()).hexdigest() + "  raw-evidence.zip\n", encoding="utf-8")
    print(json.dumps({"delivery": str(delivery), "measuredRequests": len(measured), "failures": 0, "comparisons": comparisons}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("run", nargs="?", type=Path)
    parser.add_argument("--capture-environment", type=Path)
    args = parser.parse_args()
    if args.capture_environment:
        capture(args.capture_environment)
    else:
        analyze(args.run.resolve())
