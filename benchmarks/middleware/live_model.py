"""Budgeted, opt-in DeepSeek acceptance against an isolated real-model Compose stack."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
import uuid

from lab_common import Http, Lab, wait_for
from load import ROW_FIELDS, write_csv


SAMPLES = (
    ("summary", "Summarize in one sentence: Order MICA was postponed by one day after the loading bay failed inspection. Mention MICA.", "MICA"),
    ("extraction", "From 'Office TULIP ordered 82 trays', return one JSON object with keys office and quantity.", "TULIP"),
    ("classification", "Classes BILLING, DELIVERY, ADVICE. 'I was charged twice for one order.' Return the best class only.", "BILLING"),
    ("product", "Draft a two-sentence description for the LARK desk lamp, 7 W, dimmable, with a replaceable cord. Keep LARK.", "LARK"),
    ("ticket", "Write a one-line support summary including ticket tag CEDAR: printer drops Wi-Fi after a firmware update.", "CEDAR"),
    ("long-text", "Identify the final delivery owner. Repeated planning entries are followed by the definitive handover.\n"
     + "Meeting covered packaging cost, inspection slot, and warehouse shifts. No ownership change.\n" * 17
     + "Definitive handover: JUNIPER manages the final delivery. Return the owner only.", "JUNIPER"),
)


def counters(metrics):
    code, text = metrics.request("/actuator/prometheus")
    assert code == 200
    names = {"requests": ("task_model_requests_total", "started"), "reported": ("task_model_usage_total", "reported"),
             "input": ("task_model_tokens_total", "input"), "output": ("task_model_tokens_total", "output"),
             "cachedInput": ("task_model_tokens_total", "cached_input")}
    return {key: sum(int(float(line.rsplit(" ", 1)[1])) for line in text.splitlines()
                     if line.startswith(metric + "{") and f'outcome="{outcome}"' in line)
            for key, (metric, outcome) in names.items()}


def accept(args):
    lab = Lab(args.project)
    if not args.project.startswith("p1-ai-task-upgrade-real"):
        raise ValueError("Requires a dedicated real-model lab project")
    actual_api = lab.docker("port", lab.container("api"), "8081/tcp")
    actual_worker = lab.docker("port", lab.container("worker-a"), "8081/tcp")
    if (actual_api != f"127.0.0.1:{urlsplit(args.api).port}"
            or actual_worker != f"127.0.0.1:{urlsplit(args.worker).port}"):
        raise RuntimeError("API/metrics ports do not belong to this real-model lab")
    target = urlsplit(lab.container_setting("worker-a", "MODEL_BASE_URL"))
    model = lab.container_setting("worker-a", "MODEL_NAME")
    limit = int(lab.container_setting("worker-a", "MODEL_MAX_OUTPUT_TOKENS"))
    if target.scheme != "https" or target.hostname != "api.deepseek.com" or model != "deepseek-flash" or not 1 <= limit <= 256:
        raise ValueError("This paid benchmark is bounded to official DeepSeek Flash with a 256-token-or-smaller output limit")
    api, telemetry = Http(args.api), Http(args.worker)
    root = Path(args.output) / ("provider-" + uuid.uuid4().hex[:12])
    root.mkdir(parents=True)
    run = root.name
    count = 25
    input_ceiling = sum(len(SAMPLES[index % len(SAMPLES)][1].encode()) + 128 for index in range(count))
    max_projected_usd = (input_ceiling * 0.30 + count * limit * 1.20) / 1_000_000
    assert max_projected_usd < 0.05
    report = {"utc": datetime.now(timezone.utc).isoformat(), "provider": "DeepSeek", "model": model,
              "maxUniqueJobs": count, "maxOutputTokensPerCall": limit, "inputTokenBudgetEstimate": input_ceiling,
              "peakUncachedEstimatedUpperUsd": max_projected_usd, "phases": [], "tasks": []}

    def save():
        (root / "live-model.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    save()
    print(json.dumps({"model": model, "callsBudget": count, "maxOutputTokens": count * limit,
                      "estimatedPeakUncachedUpperUsd": max_projected_usd}), flush=True)
    start = counters(telemetry)

    def task(index):
        category, prompt, must_contain = SAMPLES[index % len(SAMPLES)]
        if index >= len(SAMPLES):
            prompt += f"\nSynthetic validation example {index + 1}."
        key = f"{run}:{index:03d}"
        request = {"idempotencyKey": key, "input": prompt}
        began = time.perf_counter()
        code, registered = api.request("/api/tasks", request)
        assert code == 202 and registered.get("taskId"), f"planned task {index} HTTP {code}"
        task_id = registered["taskId"]
        code, reused = api.request("/api/tasks", request)
        assert code == 200 and reused.get("taskId") == task_id

        def terminal():
            status, body = api.request(f"/api/tasks/{task_id}")
            return body if status == 200 and body["status"] in ("SUCCESS", "FAILED") else None

        state = wait_for(terminal, 65, 0.5)
        code, result = api.request(f"/api/tasks/{task_id}/result")
        output = result.get("output") or ""
        return {"index": index, "category": category, "taskId": task_id, "status": state["status"],
                "errorCode": state["errorCode"], "resultHttp": code, "reused": True, "charCount": len(prompt),
                "observedMs": (time.perf_counter() - began) * 1000, "resultBytes": len(output.encode()),
                "qualityCheck": must_contain in output.upper(), "resultSha256": hashlib.sha256(output.encode()).hexdigest()}

    for first, last, concurrency in ((0, 5, 1), (5, count, 2)):
        before = counters(telemetry)
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            for row in pool.map(task, range(first, last)):
                report["tasks"].append(row)
                save()
        after = counters(telemetry)
        increment = {field: after[field] - before[field] for field in before}
        report["phases"].append({"requests": last - first, "concurrency": concurrency, "observedCounters": increment})
        save()
        sample = report["tasks"][first:last]
        assert all(row["status"] == "SUCCESS" and row["resultHttp"] == 200 and row["qualityCheck"] for row in sample), sample
        assert increment["requests"] == last - first and increment["reported"] == last - first, increment
        assert increment["output"] <= (last - first) * limit, increment

    rows = lab.task_rows(run)
    write_csv(root / "tasks.csv", ROW_FIELDS, rows)
    assert len(rows) == count and all(row[2] == "SUCCESS" and row[7:11] == ["2", "SENT", "1", "1"] for row in rows)
    end = counters(telemetry)
    usage = {field: end[field] - start[field] for field in start}
    report["observedTotal"] = usage
    report["estimateOffPeakUsd"] = ((usage["input"] - usage["cachedInput"]) * 0.15
                                    + usage["cachedInput"] * 0.003 + usage["output"] * 0.60) / 1_000_000
    report["estimatePeakUsd"] = report["estimateOffPeakUsd"] * 2
    report["verified"] = True
    save()
    print(root, json.dumps(usage))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="p1-ai-task-upgrade-real2")
    parser.add_argument("--api", default="http://127.0.0.1:19381")
    parser.add_argument("--worker", default="http://127.0.0.1:19382")
    parser.add_argument("--output", default="target/round2/real-model")
    accept(parser.parse_args())
