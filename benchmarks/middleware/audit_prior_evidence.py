"""Independently recompute the prior baseline from its checksummed archive."""

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
from pathlib import Path
import zipfile


RUNS = ("multi-c100-10k-a2dcf912bcc5", "multi-paced-50k-0bbea9b05c29", "stability-30min-d2c6d0fec222")


def percentiles(values):
    ordered = sorted(values)
    return {str(p): round(ordered[math.ceil(len(ordered) * p / 100) - 1], 4) for p in (50, 95, 99)}


def audit(bundle, evidence_id):
    base = "runs/" + evidence_id + "/"
    body = lambda name: bundle.read(base + name)
    config = json.loads(body("config.json"))
    posts = list(csv.DictReader(io.StringIO(body("submissions.csv").decode())))
    tasks = list(csv.DictReader(io.StringIO(body("tasks.csv").decode())))
    accepted = {row["taskId"] for row in posts if row["http"] == "202"}
    assert accepted == {row["id"] for row in tasks} and len(accepted) == len(tasks) == len(posts)
    assert all(row["status"] == "SUCCESS" and row["outbox"] == "SENT" for row in tasks)
    assert all(int(row["queueUs"]) + int(row["workerUs"]) == int(row["endToEndUs"]) for row in tasks)
    ops = [json.loads(line)["operations"] for line in gzip.decompress(body("metrics.jsonl.gz")).splitlines()]
    ops = [sample for sample in ops if sample]
    seconds = max(float(row["completedEpoch"]) for row in tasks) - min(float(row["createdEpoch"]) for row in tasks)
    client_seconds = (max(float(r["submitStartMs"]) + float(r["httpMs"]) for r in posts)
                      - min(float(r["submitStartMs"]) for r in posts)) / 1000
    return {"run": evidence_id, "trackedTasks": len(tasks), "plannedRate": config["rate"],
            "concurrencyCeiling": config["concurrency"], "postedRps": len(posts) / client_seconds,
            "completedRps": len(tasks) / seconds, "completionWindowSeconds": seconds,
            "httpMs": percentiles(float(row["httpMs"]) for row in posts),
            "queueMs": percentiles(int(row["queueUs"]) / 1000 for row in tasks),
            "workerMs": percentiles(int(row["workerUs"]) / 1000 for row in tasks),
            "endToEndMs": percentiles(int(row["endToEndUs"]) / 1000 for row in tasks),
            "outboxPendingPeakSample": max((op["outbox"]["pending"] for op in ops if op["outbox"]), default=None),
            "rabbitReadyPeakSample": max((op["rabbit"]["ready"] for op in ops if op["rabbit"]), default=None)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path("benchmarks/middleware/results/20261205-evidence.json"))
    parser.add_argument("--output", type=Path, default=Path("target/round2/prior-audit.json"))
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    archive = Path(manifest["archivePath"])
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == manifest["archiveSha256"]
    with zipfile.ZipFile(archive) as bundle:
        checksums = json.loads(bundle.read("sha256.json"))
        assert all(hashlib.sha256(bundle.read(name)).hexdigest() == digest for name, digest in checksums.items())
        report = {"archiveSha256": manifest["archiveSha256"], "verifiedFiles": len(checksums),
                  "runs": [audit(bundle, run) for run in RUNS]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
