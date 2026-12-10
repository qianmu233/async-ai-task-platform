"""Check the production batch path in an idle, isolated Mock lab."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
import uuid

from java_probe import run_probe
from lab_common import Http, Lab, wait_for
from load import ROW_FIELDS, write_csv


def verify(args):
    lab = Lab(args.project)
    lab.assert_mock(args.api, args.mock)
    api, provider = Http(args.api, keep_alive=False), Http(args.mock)
    assert api.request("/api/operations")[1]["outbox"]["pending"] == 0
    run = "outbox-window-" + uuid.uuid4().hex[:12]
    base = Path(args.output) / run
    before = provider.request("/stats")[1]["counts"].get("started", 0)
    database_before = lab.database_status()
    started = time.monotonic()
    lab.service("pause", "api")
    try:
        result = run_probe(lab, args.build, base, "OutboxWindowAcceptance", run)
    finally:
        lab.service("unpause", "api")
    evidence = next(json.loads(line.split(" ", 1)[1]) for line in result.splitlines() if line.startswith("WINDOW_RESULT "))
    def queues_drained():
        work_queue = next(queue for queue in lab.queues() if queue["name"] == "p1.upgrade.lab.tasks")
        return work_queue["messages_ready"] == 0 and work_queue["messages_unacknowledged"] == 0

    wait_for(queues_drained, 30)
    calls = []
    for index in range(16):
        digest = hashlib.sha256(f"Analyze synthetic Outbox task {run}:{index}".encode()).hexdigest()
        calls.append(provider.request("/calls/" + digest)[1]["calls"])
    rows = lab.task_rows(run)
    assert len(rows) == 16 and all(row[2] == "SUCCESS" and row[8] == "SENT" for row in rows)
    assert calls == [1] * 16 and provider.request("/stats")[1]["counts"]["started"] - before == 16
    database_after = lab.database_status()
    evidence.update(utc=datetime.now(timezone.utc).isoformat(), uniqueProviderCalls=sum(calls), allOutboxSent=True,
                    observedSeconds=time.monotonic() - started,
                    databaseStatusBefore=database_before, databaseStatusAfter=database_after)
    write_csv(base / "tasks.csv", ROW_FIELDS, rows)
    (base / "outbox-window.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(base, evidence)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="p1-ai-task-upgrade-round2c")
    parser.add_argument("--api", default="http://127.0.0.1:19081")
    parser.add_argument("--mock", default="http://127.0.0.1:19085")
    parser.add_argument("--build", default="target/round2/build-c")
    parser.add_argument("--output", default="target/round2/faults")
    verify(parser.parse_args())
