"""Build a compact evidence archive and verify primary run counts from CSV."""

import argparse
import csv
import gzip
import hashlib
import io
import json
from pathlib import Path
import zipfile


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def max_gauge(samples, service, prefix):
    values = [float(line.rsplit(" ", 1)[1]) for sample in samples
              for line in sample.get("prometheus", {}).get(service, ()) if line.startswith(prefix)]
    return max(values, default=None)


def peak_heap(samples, service):
    heap_snapshots = []
    for sample in samples:
        lines = sample.get("prometheus", {}).get(service, ())
        pools = [float(line.rsplit(" ", 1)[1]) for line in lines
                 if line.startswith("jvm_memory_used_bytes{") and 'area="heap"' in line]
        if pools:
            heap_snapshots.append(sum(pools))
    return round(max(heap_snapshots) / 2**20, 2) if heap_snapshots else None


def difference(samples, name, metric, label=None):
    series = [sample["prometheus"][name] for sample in samples if name in sample.get("prometheus", {})]
    if not series:
        return None

    def value(lines):
        return sum(float(line.rsplit(" ", 1)[1]) for line in lines if line.startswith(metric + "{")
                   and (label is None or f'outcome="{label}"' in line))

    return value(series[-1]) - value(series[0])


def summarize(root):
    data = []
    for path in sorted((root / "runs").iterdir()):
        target = path / "summary.json"
        if not target.exists():
            continue
        summary = json.loads(target.read_text(encoding="utf-8"))
        config = json.loads((path / "config.json").read_text(encoding="utf-8"))
        tasks, submissions = read_csv(path / "tasks.csv"), read_csv(path / "submissions.csv")
        accepted = {sample["taskId"] for sample in submissions if sample["http"] == "202"}
        assert len(submissions) == summary["requests"]
        assert accepted == {row["id"] for row in tasks}
        assert len(tasks) == sum(summary["taskCounts"].values()) == len(accepted)
        terminal_ids = {task["id"] for task in tasks if task["status"] in ("SUCCESS", "FAILED")}
        assert terminal_ids == accepted
        assert all(task["outbox"] == "SENT" and task["version"] == "2" for task in tasks)
        assert all((task["status"] == "SUCCESS") == (task["hasOutput"] == "1") for task in tasks)
        samples = []
        if (path / "metrics.jsonl.gz").exists():
            with gzip.open(path / "metrics.jsonl.gz", "rt", encoding="utf-8") as log:
                samples = [json.loads(line) for line in log]
        operations = [sample["operations"] for sample in samples if sample["operations"] is not None]
        queues = [snapshot["rabbit"] for snapshot in operations if snapshot["rabbit"] is not None]
        backlogs = [snapshot["outbox"] for snapshot in operations if snapshot["outbox"] is not None]
        active = max_gauge(samples, "api", "hikaricp_connections_active{")
        pending = max_gauge(samples, "api", "hikaricp_connections_pending{")
        workers = {worker: difference(samples, worker, "task_model_duration_seconds_count")
                   for worker in ("worker-a", "worker-b", "worker-c", "worker-d")}
        model_time = sum(difference(samples, worker, "task_model_duration_seconds_sum") or 0 for worker in workers)
        model_count = sum(workers[worker] or 0 for worker in workers)
        data.append({"label": config["label"], "run": path.name, "concurrency": config["concurrency"],
                     "requests": len(submissions), "accepted": len(accepted), "succeeded": summary["taskCounts"].get("SUCCESS", 0),
                     "rejected429": summary["httpCounts"].get("429", 0), "terminal": len(terminal_ids),
                     "submitRps": round(summary["submitRps"], 3), "completedRps": round(summary["completedRps"], 3),
                     "submitP50Ms": summary["acceptedHttpMs"].get("p50"), "submitP95Ms": summary["acceptedHttpMs"].get("p95"),
                     "submitP99Ms": summary["acceptedHttpMs"].get("p99"), "queueP95Ms": summary["queueMs"].get("p95"),
                     "workerP95Ms": summary["workerMs"].get("p95"), "taskP95Ms": summary["endToEndMs"].get("p95"),
                     "submitSeconds": round(summary["submitWindowSeconds"], 3), "apiPoolActivePeak": active,
                     "apiPoolPendingPeak": pending, "readyPeakSample": max((queue["ready"] for queue in queues), default=None),
                     "outboxPendingPeakSample": max((events["pending"] for events in backlogs), default=None),
                     "apiCpuPeakGauge": max_gauge(samples, "api", "process_cpu_usage "),
                     "workerACpuPeakGauge": max_gauge(samples, "worker-a", "process_cpu_usage "),
                     "workerBCpuPeakGauge": max_gauge(samples, "worker-b", "process_cpu_usage "),
                     "apiHeapPeakMiB": peak_heap(samples, "api"), "workerAHeapPeakMiB": peak_heap(samples, "worker-a"),
                     "workerBHeapPeakMiB": peak_heap(samples, "worker-b"),
                     "modelAverageMs": round(1000 * model_time / model_count, 3) if model_count else None,
                     "workerAModelSamples": workers["worker-a"], "workerBModelSamples": workers["worker-b"],
                     "workerCModelSamples": workers["worker-c"], "workerDModelSamples": workers["worker-d"]})
    return data


def create_archive(root, report, archive, summary):
    archived_names = {"summary.json", "config.json", "submissions.csv", "tasks.csv", "drain.csv", "metrics.jsonl.gz",
                      "faults.json", "task-rows.json", "mysql-plans.json", "browser.json", "desktop.png", "mobile.png",
                      "reconciliation.json", "k6-summary.json", "k6-raw.json.gz", "environment.json",
                      "mode-requests.csv", "mode-comparison.json", "lease.json", "test-summary.json"}
    manifest = {}
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if path.is_file() and path.name in archived_names and "profile" not in relative.parts:
                content = path.read_bytes()
                path_in_archive = relative.as_posix()
                manifest[path_in_archive] = hashlib.sha256(content).hexdigest()
                bundle.writestr(path_in_archive, content)
        bundle.writestr(report.name, summary)
        bundle.writestr("sha256.json", json.dumps(manifest, indent=2))
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.testzip() is None
        assert all(hashlib.sha256(bundle.read(name)).hexdigest() == digest for name, digest in manifest.items())
    return len(manifest)


def run(args):
    root = Path(args.input)
    rows = summarize(root)
    assert rows, "no completed load runs"
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    report, archive = Path(args.summary), Path(args.archive)
    report.parent.mkdir(parents=True, exist_ok=True)
    archive.parent.mkdir(parents=True, exist_ok=True)
    report.write_bytes(text.getvalue().encode("utf-8"))
    files = create_archive(root, report, archive, text.getvalue())
    print(json.dumps({"verifiedRuns": len(rows), "files": files, "archive": str(archive),
                      "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="target/upgrade/evidence")
    parser.add_argument("--summary", default="benchmarks/middleware/results/20261205-summary.csv")
    parser.add_argument("--archive", default="target/upgrade/async-ai-task-platform-evidence-20261205.zip")
    run(parser.parse_args())
