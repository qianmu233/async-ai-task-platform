"""Seed an idle Mock lab with its API poller off, then reconcile after it is re-enabled."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import uuid

from lab_common import Http, Lab, wait_for
from load import ROW_FIELDS, prompt_for, write_csv
from outbox_window_plans import run as capture_plans


def collect(args):
    lab = Lab(args.project)
    lab.assert_mock(args.api, args.mock)
    api, mock = Http(args.api), Http(args.mock)
    output = Path(args.output)
    evidence = output / "outbox-backlog.json"
    if args.phase == "prepare":
        assert lab.container_setting("api", "TASK_OUTBOX_POLLER_ENABLED") == "false"
        assert api.request("/api/operations")[1]["outbox"]["pending"] == 0
        output.mkdir(parents=True, exist_ok=False)
        run = "outbox-recovery-" + uuid.uuid4().hex[:12]
        before = mock.request("/stats")[1]

        def submit(index):
            key = f"{run}:{index:08d}"
            _, prompt = prompt_for(key, index)
            code, body = api.request("/api/tasks", {"input": prompt, "idempotencyKey": key})
            assert code == 202, code
            return body["taskId"]

        with ThreadPoolExecutor(max_workers=30) as pool:
            accepted = list(pool.map(submit, range(args.requests)))
        assert len(set(accepted)) == args.requests
        assert lab.progress(run) == {"PENDING": (args.requests, 0)}
        assert mock.request("/stats")[1]["counts"] == before["counts"]
        capture_plans(argparse.Namespace(project=args.project, output=output / "outbox-plans.json"))
        data = {"utcPrepared": datetime.now(timezone.utc).isoformat(), "project": args.project, "run": run,
                "accepted": accepted, "pendingBeforeRecovery": args.requests, "mockBefore": before}
    else:
        assert lab.container_setting("api", "TASK_OUTBOX_POLLER_ENABLED") == "true"
        data = json.loads(evidence.read_text(encoding="utf-8"))
        assert data["project"] == args.project
        count = len(data["accepted"])
        samples = []
        started = time.monotonic()

        def all_settled():
            progress = lab.progress(data["run"])
            samples.append((datetime.now(timezone.utc).isoformat(), json.dumps(progress)))
            return progress == {"SUCCESS": (count, count)}

        wait_for(all_settled, timeout=180, interval=1)
        rows = lab.task_rows(data["run"])
        assert len(rows) == count and {row[1] for row in rows} == set(data["accepted"])
        assert all(row[2] == "SUCCESS" and row[7:11] == ["2", "SENT", "1", "1"] for row in rows)
        after = mock.request("/stats")[1]
        before = data["mockBefore"]
        assert after["counts"].get("started", 0) - before["counts"].get("started", 0) == count
        assert after["duplicateCalls"] == before["duplicateCalls"]
        write_csv(output / "tasks.csv", ROW_FIELDS, rows)
        write_csv(output / "drain.csv", ("utc", "progress"), samples)
        data.update(success=count, sent=count, mockAfter=after, observedDrainSeconds=time.monotonic() - started,
                    terminalUtc=datetime.now(timezone.utc).isoformat())
        if args.recovery_started is not None:
            data["lastCompletionAfterRestartCommandSeconds"] = max(float(row[12]) for row in rows) - args.recovery_started
    evidence.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(output, args.phase, len(data["accepted"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "verify"))
    parser.add_argument("--project", required=True)
    parser.add_argument("--api", required=True)
    parser.add_argument("--mock", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--recovery-started", type=float, help="UTC epoch seconds immediately before re-enabling the API")
    parser.add_argument("--requests", type=int, default=1500, choices=range(1, 10001), metavar="1..10000")
    collect(parser.parse_args())
