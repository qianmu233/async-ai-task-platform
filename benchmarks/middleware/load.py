"""Recorded HTTP submit load, followed by explicit per-task reconciliation."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import csv
from datetime import datetime, timezone
import gzip
import hashlib
from http.client import HTTPException
import json
import math
from pathlib import Path
import re
import threading
import time
import uuid

from lab_common import Http, Lab


TYPES = ("Summarize text", "Write a product description", "Extract entities from a business memo",
         "Classify the incoming text", "Summarize the customer support ticket", "Analyze the long-form report")
EXAMPLES = (
    "The planning team moved the inventory meeting to Thursday after the second distribution center failed its inspection.",
    "A 650 ml stainless steel water bottle has a flip cap, replaceable seal and a coated grip. It weighs 290 grams.",
    "Coastal Supply requested 400 cartons for store 12 by October 19. Finance approved a ceiling of 4,800 yuan.",
    "The customer received a parcel on Monday and noticed the delivery address differed from the one on the invoice.",
    "The customer tried three resets before contacting support. The device still restarts when switching to battery power.",
    "The pilot compared three deliveries per week with five. Costs fell in the dense district and rose in the rural district."
)
ROW_FIELDS = ("key", "id", "status", "error", "queueUs", "workerUs", "endToEndUs", "version", "outbox",
              "attempts", "hasOutput", "createdEpoch", "completedEpoch")
METRICS = ("process_cpu_usage", "system_cpu_usage", "process_uptime_seconds", "jvm_memory_used_bytes",
           "jvm_gc_pause_seconds_count", "jvm_gc_pause_seconds_sum", "jvm_threads_live_threads",
           "hikaricp_connections_active", "hikaricp_connections_pending", "hikaricp_connections_max",
           "executor_active_threads", "executor_queued_tasks", "task_executions_total", "task_outbox_total",
           "task_model_duration_seconds_count", "task_model_duration_seconds_sum", "task_model_duration_seconds_bucket",
           "task_worker_deliveries_total", "task_admission_total", "task_outbox_publish_total",
           "task_stage_duration_seconds_count", "task_stage_duration_seconds_sum", "task_stage_duration_seconds_bucket",
           "http_server_requests_seconds_count", "http_server_requests_seconds_sum")


def prompt_for(key, index):
    category = index % len(TYPES)
    repeat = (2, 8, 25)[(index // len(TYPES)) % 3]
    prompt = f"{TYPES[category]}\nFixture: {key}\n" + (EXAMPLES[category] + "\n") * repeat
    return TYPES[category], prompt


def quantiles(values):
    ordered = sorted(values)
    return {f"p{percent}": round(ordered[math.ceil(len(ordered) * percent / 100) - 1], 4)
            for percent in (50, 95, 99)} if ordered else {}


def write_csv(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)


def submit_phase(args, api, run, report_dir):
    count = args.requests if not args.duration_seconds else math.ceil(args.duration_seconds * args.rate)
    total_start = time.perf_counter()
    events = []

    def submit(index, planned):
        key = f"{run}:{index:08d}"
        category, prompt = prompt_for(key, index)
        started = time.perf_counter()
        transport_error = ""
        try:
            status, body = api.request("/api/tasks", {"idempotencyKey": key, "input": prompt})
        except (OSError, HTTPException, ValueError) as error:
            status, body = 0, {}
            transport_error = type(error).__name__
        if not isinstance(body, dict):
            body = {}
        ended = time.perf_counter()
        return (index, key, category, len(prompt), status, body.get("taskId", ""), body.get("code", ""),
                (started - total_start) * 1000, (ended - started) * 1000, max(0, started - planned) * 1000,
                transport_error)

    with (report_dir / "submissions.csv").open("w", encoding="utf-8", newline="", buffering=1) as raw:
        writer = csv.writer(raw)
        writer.writerow(("index", "key", "type", "characters", "http", "taskId", "apiCode",
                         "submitStartMs", "httpMs", "startLagMs", "transportError"))

        def collect(futures):
            for future in futures:
                event = future.result()
                events.append(event)
                writer.writerow(event)

        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            outstanding = set()
            for index in range(count):
                if len(outstanding) >= args.concurrency:
                    done, outstanding = wait(outstanding, return_when=FIRST_COMPLETED)
                    collect(done)
                planned = total_start + index / args.rate if args.rate else time.perf_counter()
                delay = planned - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
                outstanding.add(pool.submit(submit, index, planned))
            collect(outstanding)
    return events, time.perf_counter() - total_start


def reconcile(args, lab, report_dir, run, accepted):
    deadline = time.monotonic() + args.drain_timeout
    observations = []
    while True:
        counts = lab.progress(run)
        observations.append((datetime.now(timezone.utc).isoformat(), *[counts.get(key, (0, 0))[0] for key in
                             ("PENDING", "RUNNING", "SUCCESS", "FAILED")], sum(sent for _, sent in counts.values())))
        settled = sum(counts.get(key, (0, 0))[1] for key in ("SUCCESS", "FAILED"))
        if settled >= len(accepted) or time.monotonic() >= deadline:
            break
        time.sleep(2)
    rows = lab.task_rows(run)
    write_csv(report_dir / "drain.csv", ("observedUtc", "pending", "running", "success", "failed", "sent"), observations)
    write_csv(report_dir / "tasks.csv", ROW_FIELDS, rows)
    return rows


def collect_metrics(api, monitors):
    sample = {"utc": datetime.now(timezone.utc).isoformat(), "operations": None, "prometheus": {}}
    try:
        status, data = api.request("/api/operations")
        if status == 200:
            sample["operations"] = data
    except (OSError, ValueError):
        pass
    for name, endpoint in monitors.items():
        try:
            status, exposition = endpoint.request("/actuator/prometheus")
            if status == 200 and isinstance(exposition, str):
                sample["prometheus"][name] = [line for line in exposition.splitlines()
                                                if line.split("{", 1)[0].split(" ", 1)[0] in METRICS]
        except (OSError, ValueError):
            continue
    return sample


def record_metrics(path, api, monitors, stop, interval):
    with gzip.open(path, "wt", encoding="utf-8") as output:
        while True:
            output.write(json.dumps(collect_metrics(api, monitors)) + "\n")
            output.flush()
            if stop.wait(interval):
                output.write(json.dumps(collect_metrics(api, monitors)) + "\n")
                return


def run(args):
    lab, api, mock = Lab(args.project), Http(args.api, keep_alive=not args.close_connections), Http(args.mock)
    lab.assert_mock(args.api, args.mock)
    run_id = args.label + "-" + uuid.uuid4().hex[:12]
    path = Path(args.output) / run_id
    path.mkdir(parents=True)
    config = vars(args) | {"run": run_id, "startedUtc": datetime.now(timezone.utc).isoformat()}
    (path / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    before = mock.request("/stats")[1]
    if args.phase_evidence:
        database_before = lab.database_status()
    monitors = {"api": Http(args.api, 3), "worker-a": Http(args.worker_a, 3), "worker-b": Http(args.worker_b, 3)}
    monitors.update({name: Http(url, 3) for name, url in (("worker-c", args.worker_c), ("worker-d", args.worker_d)) if url})
    stop = threading.Event()
    recorder = threading.Thread(target=record_metrics, args=(path / "metrics.jsonl.gz", Http(args.api, 3),
                                                              monitors, stop, args.metrics_interval))
    recorder.start()
    try:
        samples, window = submit_phase(args, api, run_id, path)
        accepted = {sample[5]: sample for sample in samples if sample[4] == 202 and sample[5]}
        rows = reconcile(args, lab, path, run_id, accepted)
    finally:
        stop.set()
        recorder.join()
    after = mock.request("/stats")[1]
    if args.phase_evidence:
        database_after = lab.database_status()
        write_csv(path / "sql-phases.csv", ("taskId", "taskToOutboxCreateUs", "outboxCreateToSentUs",
                                            "workerStartedMinusSentUs", "outboxVersion"), lab.phase_rows(run_id))
        (path / "mysql-status.json").write_text(json.dumps({"before": database_before, "after": database_after}, indent=2),
                                                encoding="utf-8")
    by_id = {row[1]: row for row in rows}
    state_counts = Counter(row[2] for row in rows)
    invalid_rows = []
    for row in rows:
        _, task_id, state, error, _, _, _, version, _, _, has_output, _, _ = row
        if state in ("SUCCESS", "FAILED") and (version != "2" or (state == "SUCCESS") != (has_output == "1")
                                                or (state == "FAILED") != bool(error)):
            invalid_rows.append(task_id)
    checks = []
    for row in [candidate for candidate in rows if candidate[2] == "SUCCESS"][:12]:
        sample = accepted.get(row[1])
        if sample is None:
            continue
        digest = hashlib.sha256(prompt_for(sample[1], sample[0])[1].encode()).hexdigest()
        code, result = api.request(f"/api/tasks/{row[1]}/result")
        calls = mock.request(f"/calls/{digest}")[1]["calls"]
        checks.append({"taskId": row[1], "http": code, "valid": result.get("output") == "Mock result " + digest[:16],
                       "providerCalls": calls})
    final_times = [float(row[12]) for row in rows if row[12]]
    submission_status = Counter(sample[4] for sample in samples)
    errors = Counter(row[3] for row in rows if row[3])
    if final_times:
        full_window = max(final_times) - min(float(row[11]) for row in rows)
    else:
        full_window = 0
    summary = {"run": run_id, "requests": len(samples), "concurrency": args.concurrency, "plannedRps": args.rate,
               "httpCounts": dict(submission_status), "httpMs": quantiles([sample[8] for sample in samples]),
               "acceptedHttpMs": quantiles([sample[8] for sample in accepted.values()]),
               "startLagMs": quantiles([sample[9] for sample in samples]), "submitWindowSeconds": window,
               "submitRps": len(samples) / window, "acceptedRps": len(accepted) / window, "taskCounts": dict(state_counts),
               "taskErrors": dict(errors), "queueMs": quantiles([int(row[4]) / 1000 for row in rows if row[4]]),
               "workerMs": quantiles([int(row[5]) / 1000 for row in rows if row[5]]),
               "endToEndMs": quantiles([int(row[6]) / 1000 for row in rows if row[6]]),
               "completionWindowSeconds": full_window, "completedRps": len(final_times) / full_window if full_window else 0,
               "missingAcceptedIds": sorted(set(accepted) - set(by_id)), "extraDbIds": sorted(set(by_id) - set(accepted)),
               "invalidTerminalIds": invalid_rows, "resultChecks": checks, "mockBefore": before, "mockAfter": after,
               "outboxCounts": dict(Counter(row[8] for row in rows))}
    (path / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({"path": str(path), "http": submission_status, "tasks": state_counts,
                      "acceptedP95Ms": summary["acceptedHttpMs"].get("p95"), "completedRps": summary["completedRps"]}), flush=True)
    assert len(accepted) == submission_status[202] and len(accepted) > 0, "non-unique/missing accepted task ID"
    assert set(submission_status) <= ({202, 429} if args.allow_rate_limit else {202}), "unexpected HTTP outcomes"
    assert not summary["missingAcceptedIds"] and not summary["extraDbIds"] and not invalid_rows, "persistence mismatch"
    assert len(final_times) == len(accepted) and all(row[8] == "SENT" for row in rows), "unsettled tasks/outbox"
    assert set(errors) <= set(args.allow_model_error), "unexpected task errors"
    assert all(check["http"] == 200 and check["valid"] and check["providerCalls"] == 1 for check in checks), "model/result mismatch"
    assert after["counts"].get("started", 0) - before["counts"].get("started", 0) == len(accepted), "external call count mismatch"
    assert after["duplicateCalls"] == before["duplicateCalls"], "duplicate external invocations"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://127.0.0.1:18081")
    parser.add_argument("--mock", default="http://127.0.0.1:18085")
    parser.add_argument("--worker-a", default="http://127.0.0.1:18082")
    parser.add_argument("--worker-b", default="http://127.0.0.1:18083")
    parser.add_argument("--worker-c")
    parser.add_argument("--worker-d")
    parser.add_argument("--phase-evidence", action="store_true", help="capture additional SQL phases and lock counters")
    parser.add_argument("--metrics-interval", type=float, default=5)
    parser.add_argument("--project", default="p1-ai-task-upgrade")
    parser.add_argument("--output", default="target/upgrade/evidence/runs")
    parser.add_argument("--label", default="load")
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--rate", type=float, default=0, help="planned arrivals per second; 0 is unpaced")
    parser.add_argument("--close-connections", action="store_true", help="open a fresh HTTP connection for every POST")
    parser.add_argument("--duration-seconds", type=int, default=0, help="run paced for this duration")
    parser.add_argument("--drain-timeout", type=int, default=600)
    parser.add_argument("--allow-rate-limit", action="store_true")
    parser.add_argument("--allow-model-error", action="append", default=[])
    options = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9-]{1,45}", options.label):
        parser.error("label must be alphanumeric or hyphen, up to 45 characters")
    if (not 1 <= options.concurrency <= 500 or not 1 <= options.requests <= 100000
            or not math.isfinite(options.rate) or options.rate < 0 or options.duration_seconds < 0
            or not math.isfinite(options.metrics_interval) or options.metrics_interval < 1
            or (options.duration_seconds and not 1 <= options.rate * options.duration_seconds <= 100000)):
        parser.error("invalid load bounds")
    run(options)
