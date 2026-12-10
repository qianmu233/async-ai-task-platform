"""Reconcile round-two measurements and archive their original evidence."""

import argparse
import collections
import csv
import gzip
import hashlib
import io
import json
import math
from pathlib import Path
import re
import zipfile

from evidence import summarize
from load import quantiles


def extract(lines):
    series = {}
    for line in lines:
        metric, _, point = line.partition(" ")
        if not metric.startswith("task_stage_duration_seconds_") or not point:
            continue
        stage = re.search(r'stage="([a-z.]+)"', metric)
        if not stage:
            continue
        bucket = re.search(r'le="([^"]+)"', metric)
        element = ("bucket", float(bucket[1])) if bucket else (metric.split("{", 1)[0].rsplit("_", 1)[1], 0)
        series[(stage[1], *element)] = float(point)
    return series


def timing(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        samples = [json.loads(line) for line in stream]
    first, last = {}, {}
    for sample in samples:
        for service, lines in sample["prometheus"].items():
            first.setdefault(service, extract(lines))
            last[service] = extract(lines)
    merged = collections.Counter()
    for service, meters in last.items():
        for meter, value in meters.items():
            delta = value - first[service].get(meter, 0.0)
            if delta < 0:
                raise AssertionError(f"Counter reset detected for {service}: {meter}")
            merged[meter] += delta
    result = {}
    for stage, kind, _ in merged:
        if kind != "count":
            continue
        count = int(merged[(stage, "count", 0)])
        if not count:
            continue
        buckets = [(bound, n) for (name, category, bound), n in merged.items() if name == stage and category == "bucket"]
        p95_bound = min((bound for bound, n in buckets if n >= math.ceil(count * 0.95)), default=math.inf)
        result[stage] = {"samples": count, "meanMs": merged[(stage, "sum", 0)] * 1000 / count,
                         "p95BucketUpperMs": p95_bound * 1000 if math.isfinite(p95_bound) else None}
    return result


def per_run(root, row):
    folder = root / "runs" / row["run"]
    extra = {"prometheusPhases": {}}
    if (folder / "metrics.jsonl.gz").is_file():
        extra["prometheusPhases"] = timing(folder / "metrics.jsonl.gz")
    if (folder / "mysql-status.json").is_file():
        counter = json.loads((folder / "mysql-status.json").read_text(encoding="utf-8"))
        extra["mysqlGlobalDelta"] = {name: counter["after"].get(name, 0) - value
                                     for name, value in counter["before"].items() if name.startswith("Innodb_")}
    if (folder / "sql-phases.csv").is_file():
        with (folder / "sql-phases.csv").open(encoding="utf-8", newline="") as raw:
            rows = list(csv.DictReader(raw))
        assert len(rows) == row["accepted"]
        extra["sqlOutboxCreateToSentMs"] = quantiles([int(item["outboxCreateToSentUs"]) / 1000 for item in rows])
        extra["workerStartedBeforeSentMark"] = sum(int(item["workerStartedMinusSentUs"]) < 0 for item in rows)
    return extra


def validate_run(folder):
    config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    status = summary["httpCounts"]
    assert status["202"] > 0
    allowed_http = {"202", "429"} if config["allow_rate_limit"] else {"202"}
    assert set(summary["taskErrors"]) <= set(config["allow_model_error"])
    assert not any(summary[field] for field in ("missingAcceptedIds", "extraDbIds", "invalidTerminalIds"))
    before, after = summary["mockBefore"], summary["mockAfter"]
    calls = after["counts"].get("started", 0) - before["counts"].get("started", 0)
    assert calls == status["202"] and before["duplicateCalls"] == after["duplicateCalls"]
    checks = summary["resultChecks"]
    assert len(checks) == min(12, summary["taskCounts"].get("SUCCESS", 0))
    assert all(item["http"] == 200 and item["valid"] and item["providerCalls"] == 1 for item in checks)
    retried = 0
    last_created = last_completed = 0.0
    with (folder / "tasks.csv").open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            retried += int(row["attempts"]) > 1
            last_created = max(last_created, float(row["createdEpoch"]))
            last_completed = max(last_completed, float(row["completedEpoch"]))
    return {"strictHttpAcceptancePassed": set(status) <= allowed_http,
            "acceptedRps": round(summary["acceptedRps"], 3),
            "rateLimitedPctOfSubmitted": round(100 * status.get("429", 0) / summary["requests"], 4),
            "taskSuccessPctOfAccepted": round(100 * summary["taskCounts"].get("SUCCESS", 0) / status["202"], 4),
            "otherHttpFailures": sum(count for code, count in status.items() if code not in ("202", "429")),
            "terminalFailed": summary["taskCounts"].get("FAILED", 0),
            "notTerminal": status["202"] - sum(summary["taskCounts"].values()),
            "taskP50Ms": summary["endToEndMs"].get("p50"), "taskP99Ms": summary["endToEndMs"].get("p99"),
            "outboxEventsRetried": retried,
            "tailAfterLastDbCreateSeconds": round(last_completed - last_created, 4),
            "mockCalls": calls, "mockDuplicateCalls": after["duplicateCalls"] - before["duplicateCalls"]}


def archive(root, destination, summary, stages):
    allowed = {"config.json", "summary.json", "submissions.csv", "tasks.csv", "drain.csv", "sql-phases.csv",
               "mysql-status.json", "metrics.jsonl.gz", "variant.json", "remaining.json", "stability.json",
               "highload.json", "topology.json", "environment.json",
               "prior-audit.json", "live-model.json", "outbox-backlog.json",
               "index-before.json", "index-after.json", "index-execution.json", "outbox-plans.json", "faults.json",
               "task-rows.json", "outbox-window.json", "lease.json", "browser.json", "desktop.png", "mobile.png",
               "test-summary.json", "mysql-lock-snapshot.json", "mode-comparison.json", "mode-requests.csv", "k6-summary.json",
               "k6-raw.json.gz", "reconciliation.json", "trace-sample.json"}
    sources = [*root.glob("evidence-*"),
               *(root / group for group in ("index", "real-model", "faults", "browser", "mode-comparison"))]
    tracked = [file for folder in sources if folder.is_dir() for file in folder.rglob("*") if file.is_file()
               and (file.name in allowed or re.fullmatch(r"layout-(equal|scale)-w[124]\.json", file.name))
               and "profile" not in file.relative_to(root).parts]
    tracked.extend(file for file in root.iterdir() if file.is_file() and file.name in allowed)
    digests = {}
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for path in sorted(tracked):
            relative = path.relative_to(root).as_posix()
            raw = path.read_bytes()
            bundle.writestr(relative, raw)
            digests[relative] = hashlib.sha256(raw).hexdigest()
        for name, payload in {"summary.csv": summary, "stages.json": stages}.items():
            encoded = payload.encode("utf-8")
            bundle.writestr(name, encoded)
            digests[name] = hashlib.sha256(encoded).hexdigest()
        bundle.writestr("sha256.json", json.dumps(digests, indent=2))
    with zipfile.ZipFile(destination) as bundle:
        assert bundle.testzip() is None
        assert all(hashlib.sha256(bundle.read(name)).hexdigest() == digest for name, digest in digests.items())
    return len(digests)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("target/round2"))
    parser.add_argument("--summary", type=Path, default=Path("benchmarks/middleware/results/20261206-round2-summary.csv"))
    args = parser.parse_args()
    records, extras = [], {}
    for variant in ("a", "b", "c"):
        root = args.input / f"evidence-{variant}"
        if not (root / "runs").is_dir():
            continue
        for row in summarize(root):
            records.append({"variant": variant.upper(), **row, **validate_run(root / "runs" / row["run"])})
            extras[row["run"]] = {"label": row["label"], **per_run(root, row)}
    assert records, "no completed runs"
    workbook = io.StringIO()
    writer = csv.DictWriter(workbook, fieldnames=list(records[0]))
    writer.writeheader()
    writer.writerows(records)
    csv_text = workbook.getvalue()
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_bytes(csv_text.encode())
    values = json.dumps(extras, indent=2, allow_nan=False)
    (args.input / "stages.json").write_text(values, encoding="utf-8")
    destination = args.input / "async-ai-task-platform-round2-evidence.zip"
    files = archive(args.input, destination, csv_text, values)
    incomplete = sorted(folder.name for folder in args.input.glob("evidence-*/runs/*")
                        if (folder / "config.json").is_file() and not (folder / "summary.json").is_file())
    result = {"reconciledRuns": len(records),
              "observedRunsWithUnexpectedHttp": [row["run"] for row in records if not row["strictHttpAcceptancePassed"]],
              "runsWithoutFinalSummary": incomplete,
              "files": files, "archive": destination.as_posix(),
              "bytes": destination.stat().st_size, "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()}
    (args.input / "archive-manifest.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
