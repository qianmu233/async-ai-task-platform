"""Offline verification of existing evidence only. Never starts a JVM or sends HTTP."""
import argparse
import calendar
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import re
import zipfile
import xml.etree.ElementTree as ET

HERE = Path(__file__).resolve().parent
DEFAULT_RESULT = HERE / "results" / "20261029T022311Z-7d3fe6de"
METRICS = {
    "httpMs": "httpLatencyMs", "observedCompletionMs": "observedCompletionMs",
    "serverQueueMs": "serverQueueMs", "serverExecutionMs": "serverExecutionMs",
    "serverCompletionMs": "serverCompletionMs",
}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def close(left, right, label):
    check(math.isclose(float(left), float(right), rel_tol=1e-11, abs_tol=1e-8), label)


def distribution(values):
    ordered = sorted(values)
    size = len(ordered)
    check(size > 0, "Empty distribution")
    # Integer nearest-rank, independently implemented from the measurement code.
    return {"n": size, "mean": math.fsum(ordered) / size,
            "p50": ordered[(size * 50 + 99) // 100 - 1],
            "p95": ordered[(size * 95 + 99) // 100 - 1]}


def timestamp_ns(value):
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z", value)
    check(match is not None, "Invalid timestamp")
    seconds = calendar.timegm(datetime.strptime(match[1], "%Y-%m-%dT%H:%M:%S").timetuple())
    return seconds * 1_000_000_000 + int((match[2] or "").ljust(9, "0"))


class Evidence:
    def __init__(self, path):
        self.path = path
        self.archive = zipfile.ZipFile(path) if path.is_file() else None
        self.names = sorted(self.archive.namelist() if self.archive else
                            [p.relative_to(path).as_posix() for p in (path / "raw").glob("*")])
        if self.archive:
            check(self.archive.testzip() is None, "Archive CRC mismatch")

    def data(self, name):
        return self.archive.read(name) if self.archive else (self.path / name).read_bytes()

    def text(self, name):
        return self.data(name).decode("utf-8-sig")

    def json(self, name):
        return json.loads(self.text(name))


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def digest(value):
    return hashlib.sha256(value).hexdigest()


def verify_report(summary, text):
    blocks = re.findall(r"(?m)^\|[^\n]*(?:\n\|[^\n]*)*", text)
    tables = [[line.split("|")[1:-1] for line in block.splitlines()[2:]] for block in blocks]
    check(len(tables) == 3 and all(len(t) == 9 for t in tables), "Report table layout differs")
    for i, (s, a, change) in enumerate(zip(summary["pooled"][::2], summary["pooled"][1::2], summary["comparisons"])):
        expected = [
            [s["delayMs"], s["concurrency"], *[s["httpMs"][k] for k in ("p50", "p95", "mean")],
             *[a["httpMs"][k] for k in ("p50", "p95", "mean")], change["p95DeltaMsAsyncMinusSync"], change["p95RelativeChangePercent"]],
            [s["delayMs"], s["concurrency"], s["httpBatchRps"], a["httpBatchRps"], s["completeWorkloadRps"], a["completeWorkloadRps"]],
            [a["delayMs"], a["concurrency"], *[a["observedCompletionMs"][k] for k in ("p50", "p95", "mean")],
             a["serverCompletionMs"]["p95"], a["serverQueueMs"]["p95"], a["serverExecutionMs"]["p95"]],
        ]
        for table, values in zip(tables, expected):
            for cell, value in zip(table[i], values):
                cell = cell.strip()
                check(abs(float(cell.rstrip("%"))-value) <= (0.00501 if cell.endswith("%") else 0.000501), "Report numeric mismatch")
        check(tables[0][i][-1].strip() == "240/240", "Report success counts differ")


def verify(evidence, result_dir, output=None, samples=False):
    src = Evidence(evidence)
    manifest, result = src.json("manifest.json"), src.json("result.json")
    summary = load(result_dir / "summary.json")
    original_metadata = src.json("run-metadata.json")
    check(result["passed"] and manifest["rounds"] == 3, "Incomplete/failed original run")
    check(manifest["requestsPerModePerRound"] == 80 and manifest["warmupPerModePerRound"] == 8, "Sampling plan mismatch")
    check(manifest["sync"]["modelUrl"] == manifest["asyn"]["modelUrl"]
          == f"http://127.0.0.1:{manifest['provider']['port']}/v1", "Model endpoints differ")
    check(len({manifest[k]["pid"] for k in ("sync", "asyn", "provider")}) == 3, "Child process identities overlap")
    check(manifest["workers"] == 2 and manifest["queueCapacity"] == 64, "Execution settings mismatch")
    check(manifest["java"] == "17.0.16+8-LTS", "Recorded JDK mismatch")
    check(all(not p["alive"] for p in src.json("cleanup.json")), "Incomplete recorded cleanup")
    fixture = HERE.parents[1] / "src/test/java/benchmark/acceptance/AsyncAcceptanceBenchmark.java"
    fixture_bytes = fixture.read_bytes()
    fixture_hash = digest(fixture_bytes.replace(b"\r\n", b"\n"))
    expected_fixture_hash = original_metadata["sourceHashes"]["src/test/java/benchmark/acceptance/AsyncAcceptanceBenchmark.java"]
    check(expected_fixture_hash in {fixture_hash.upper(), digest(fixture_bytes).upper()},
          "Measurement fixture differs from the recorded source")
    all_rows, raw_groups, per_round = [], {}, {}
    for name in src.names:
        if not (name.startswith("raw/") and name.endswith(".jsonl")):
            continue
        rows = [json.loads(line) for line in src.text(name).splitlines()]
        csv_rows = list(csv.DictReader(io.StringIO(src.text(name[:-6] + ".csv"))))
        check(len(rows) == len(csv_rows), "CSV/JSONL row count mismatch")
        group = src.json(name[:-6] + "-summary.json")
        key = tuple(group[k] for k in ("delayMs", "concurrency", "round", "mode", "phase"))
        check(key not in raw_groups, "Duplicate raw group")
        raw_groups[key], per_round[key] = rows, group
        check(len(rows) == (80 if key[-1] == "test" else 8), "Group sample count mismatch")
        waves = defaultdict(list)
        for row, csv_row in zip(rows, csv_rows):
            check(row.keys() == csv_row.keys(), "CSV/JSONL columns differ")
            for field, value in row.items():
                if isinstance(value, bool):
                    check(csv_row[field] == str(value).lower(), "CSV boolean mismatch")
                elif isinstance(value, int):
                    check(value == int(csv_row[field]), "CSV integer mismatch")
                elif isinstance(value, float):
                    close(value, csv_row[field], "CSV numeric mismatch")
                else:
                    check(value == csv_row[field], "CSV text mismatch")
            check(tuple(row[k] for k in ("delayMs", "concurrency", "round", "mode", "phase")) == key, "Row/group settings differ")
            check(row["httpSuccess"] and row["taskSuccess"] and row["error"] == "" and row["finalStatus"] == "SUCCESS", "Request failure in raw data")
            check(row["httpStatus"] == (200 if row["mode"] == "sync" else 202), "Unexpected HTTP status")
            check(row["postStartNs"] <= row["postEndNs"] <= row["terminalObservedNs"], "Invalid timer order")
            close((row["postEndNs"] - row["postStartNs"]) / 1e6, row["httpMs"], "HTTP timer mismatch")
            close((row["terminalObservedNs"] - row["postStartNs"]) / 1e6, row["observedCompletionMs"], "Completion timer mismatch")
            created, started, completed = [timestamp_ns(row[k]) for k in ("createdAt", "startedAt", "completedAt")]
            for field, value in (("serverQueueMs", started-created), ("serverExecutionMs", completed-started), ("serverCompletionMs", completed-created)):
                close(value / 1e6, row[field], "Server timestamp mismatch")
            waves[row["wave"]].append(row)
        check(all(len(wave) == key[1] for wave in waves.values()), "Wave concurrency count differs")
        check(sorted(r["index"] for r in rows) == list(range(len(rows))), "Request index mismatch")
        http_ns = sum(max(r["postEndNs"] for r in wave)-min(r["postStartNs"] for r in wave) for wave in waves.values())
        check(http_ns == group["httpWindowNs"], "HTTP throughput denominator mismatch")
        check(group["taskWindowNs"] >= sum(max(r["terminalObservedNs"] for r in wave)-min(r["postStartNs"] for r in wave) for wave in waves.values()),
              "Task timing window too short")
        close(len(rows) * 1e9 / http_ns, group["httpBatchRps"], "Round HTTP RPS mismatch")
        close(len(rows) * 1e9 / group["taskWindowNs"], group["completeWorkloadRps"], "Round workload RPS mismatch")
        for field, name_in_group in METRICS.items():
            actual = distribution([r[field] for r in rows])
            for stat, value in actual.items():
                close(value, group[name_in_group][stat], "Round percentile/mean mismatch")
        for field in ("requests", "httpResponses", "httpSuccess", "taskSuccess"):
            check(group[field] == len(rows), "Round success/count mismatch")
        for field in ("httpFailures", "taskFailures", "clientExceptions"):
            check(group[field] == 0, "Round errors present")
        all_rows.extend(rows)
    check(len(raw_groups) == 108 and len(all_rows) == 4752, "Full run counts differ")
    check(len({r["key"] for r in all_rows}) == len(all_rows) == len({r["taskId"] for r in all_rows}), "Keys or task IDs reused")
    measured = [r for r in all_rows if r["phase"] == "test"]
    check(len(measured) == summary["measuredRequests"] == 4320 and summary["warmupRequests"] == 432, "Formal/warmup counts differ")
    for group in result["groups"]:
        key = tuple(group[k] for k in ("delayMs", "concurrency", "round", "mode", "phase"))
        check(group == per_round[key], "Run/round summary differs")
    flat_summary = list(csv.DictReader(io.StringIO((result_dir / "summary.csv").read_text(encoding="utf-8-sig"))))
    check(len(flat_summary) == len(summary["pooled"]) == 18, "Pooled group count differs")
    for pooled, csv_row in zip(summary["pooled"], flat_summary):
        key = tuple(pooled[k] for k in ("delayMs", "concurrency", "mode"))
        rows = [r for r in measured if tuple(r[k] for k in ("delayMs", "concurrency", "mode")) == key]
        rounds = [per_round[(key[0], key[1], i, key[2], "test")] for i in (1, 2, 3)]
        check(len(rows) == pooled["requests"] == pooled["httpSuccess"] == pooled["taskSuccess"] == 240, "Pooled counts differ")
        check(pooled["httpFailures"] == pooled["taskFailures"] == 0, "Pooled failures differ")
        for field in METRICS:
            actual = distribution([r[field] for r in rows])
            for stat, value in actual.items():
                close(value, pooled[field][stat], "Pooled percentile/mean mismatch")
        close(240 * 1e9 / sum(g["httpWindowNs"] for g in rounds), pooled["httpBatchRps"], "Pooled HTTP throughput mismatch")
        close(240 * 1e9 / sum(g["taskWindowNs"] for g in rounds), pooled["completeWorkloadRps"], "Pooled task throughput mismatch")
        for field, value in pooled.items():
            if isinstance(value, dict):
                for stat, number in value.items():
                    close(number, csv_row[f"{field}_{stat}"], "Summary CSV metric mismatch")
            elif isinstance(value, (int, float)):
                close(value, csv_row[field], "Summary CSV scalar mismatch")
            else:
                check(value == csv_row[field], "Summary CSV string mismatch")
    provider = [json.loads(line) for line in src.text("provider-requests.jsonl").splitlines()]
    check(len(provider) == result["expectedProviderCalls"] == result["providerFinal"]["calls"] == 4752, "Provider call counts differ")
    check(result["providerFinal"]["active"] == result["providerFinal"]["errors"] == 0, "Provider did not drain cleanly")
    check(sorted(r["call"] for r in provider) == list(range(1, 4753)), "Provider IDs differ")
    check(all(not r["error"] and r["actualSleepMs"] >= r["configuredDelayMs"]-1 for r in provider), "Provider request error/delay mismatch")
    check(Counter(r["configuredDelayMs"] for r in provider) == {300: 1584, 500: 1584, 1000: 1584}, "Delay request counts differ")
    for delay in (300, 500, 1000):
        for stat, value in distribution([r["actualSleepMs"] for r in provider if r["configuredDelayMs"] == delay]).items():
            close(value, summary["providerSleepMs"][str(delay)][stat], "Provider sleep summary mismatch")
    tests = Counter(tests=0, failures=0, errors=0, skipped=0)
    xml_names = [name for name in src.names if name.startswith("build/surefire-reports/TEST-") and name.endswith(".xml")]
    if not src.archive:
        xml_names = [p.relative_to(src.path).as_posix() for p in (src.path / "build/surefire-reports").glob("TEST-*.xml")]
    check(len(xml_names) > 0, "Original test XML unavailable")
    for name in xml_names:
        root = ET.fromstring(src.data(name))
        for field in tests:
            tests[field] += int(root.attrib[field])
    check(dict(tests) == src.json("tests.json") == {"tests": 147, "failures": 0, "errors": 0, "skipped": 0}, "Original default test counts differ")
    for change, sync, asynchronous in zip(summary["comparisons"], summary["pooled"][::2], summary["pooled"][1::2]):
        before, after = sync["httpMs"]["p95"], asynchronous["httpMs"]["p95"]
        close(before, change["syncP95Ms"], "Comparison baseline mismatch")
        close(after, change["asyncP95Ms"], "Comparison async mismatch")
        for field, value in (("p95DeltaMsAsyncMinusSync", after-before), ("p95RelativeChangePercent", (after-before)/before*100),
                             ("p95ReductionMs", before-after), ("p95ReductionPercent", (before-after)/before*100)):
            close(value, change[field], "Comparison change mismatch")
    representative = next(c for c in summary["comparisons"] if c["delayMs"] == 1000 and c["concurrency"] == 8)
    completion = next(p for p in summary["pooled"] if (p["delayMs"], p["concurrency"], p["mode"]) == (1000, 8, "asyn"))
    verify_report(summary, (result_dir / "REPORT.md").read_text(encoding="utf-8"))
    close(representative["syncP95Ms"], 1019.125, "Expected representative sync p95 differs")
    check(f"{representative['asyncP95Ms']:.3f}" == "2.245" and f"{representative['p95ReductionPercent']:.2f}" == "99.78"
          and f"{completion['observedCompletionMs']['p95']:.3f}" == "4059.827", "Expected rounded representative values differ")
    audit = {
        "verified": True, "verifiedAtUtc": datetime.now(timezone.utc).isoformat(),
        "measurementRun": manifest["run"], "baselineHead": original_metadata["gitHead"],
        "formalRequests": 4320, "warmupRequests": 432, "httpFailures": 0, "taskFailures": 0,
        "providerCalls": 4752, "rawGroups": 108, "formalPooledGroups": 18, "requestsPerModePerCell": 240,
        "nearestRank": "sorted[ceil(n*p)-1]; integer rank; pooled raw requests, warmup excluded",
        "httpThroughput": "Recomputed from raw per-wave max(postEndNs)-min(postStartNs)",
        "completeWorkloadThroughput": "Cross-checked against recorded per-round taskWindowNs; individual wave verification-end timestamps were not recorded",
        "sameProviderAndPlan": True, "originalFixtureSha256": fixture_hash,
        "fixtureHashLineEndings": "LF normalized; Git CRLF checkout alone is allowed",
        "originalDefaultTestXml": dict(tests), "reportTablesMatch": True,
        "representative": representative, "asyncObservedCompletionP95Ms": completion["observedCompletionMs"]["p95"],
        "rawMeasurementsModified": False, "benchmarkRerun": False,
    }
    if src.archive:
        audit["localArchiveSha256"] = digest(evidence.read_bytes())
    if samples:
        selected = []
        for key in sorted(raw_groups):
            if key[-1] != "test":
                continue
            rows = raw_groups[key]
            for row in sorted(rows, key=lambda r: r["index"])[:2]:
                wave = [r for r in rows if r["wave"] == row["wave"]]
                origin = min(r["postStartNs"] for r in wave)
                selected.append({**{k: row[k] for k in ("delayMs", "concurrency", "round", "mode", "phase", "index", "wave", "httpStatus",
                                                        "httpSuccess", "taskSuccess", "httpMs", "observedCompletionMs", "serverQueueMs", "serverExecutionMs", "serverCompletionMs")},
                                 "postStartOffsetInWaveMs": (row["postStartNs"]-origin)/1e6,
                                 "sourceRecordSha256": digest(json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())})
        # Two actual rows for each formal round/mode/cell: 108 rows; identity and absolute time fields omitted.
        target = result_dir / "representative-samples.jsonl"
        target.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in selected), encoding="utf-8")
        with (result_dir / "representative-samples.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(selected[0]))
            writer.writeheader(); writer.writerows(selected)
        audit["representativeSampleCount"] = len(selected)
    if output:
        output.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, default=DEFAULT_RESULT / "raw-evidence.zip")
    parser.add_argument("--result-dir", type=Path, default=DEFAULT_RESULT)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--write-samples", action="store_true")
    args = parser.parse_args()
    verify(args.evidence.resolve(), args.result_dir.resolve(), args.output, args.write_samples)
