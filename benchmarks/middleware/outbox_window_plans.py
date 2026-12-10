"""Read-only plans for due candidates and the CAS write used by the current Outbox."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

from lab_common import Lab
from mysql_plans import explain


def candidates(limit):
    slots = (("PENDING", "next_attempt_at"), ("RETRY", "next_attempt_at"), ("DISPATCHING", "locked_until"))
    parts = [f"(SELECT event_id,task_id,event_type,attempts,version,created_at,{clock} AS ready_at "
             f"FROM ai_task_outbox WHERE status='{state}' AND {clock}<=UTC_TIMESTAMP(6) "
             f"ORDER BY {clock},event_id LIMIT {limit})" for state, clock in slots]
    return ("SELECT event_id,task_id,event_type,attempts,version,created_at,ready_at FROM (" + " UNION ALL ".join(parts)
            + f") ready ORDER BY ready_at,event_id LIMIT {limit}")


def run(args):
    lab = Lab(args.project)
    choices = {"single": candidates(1), "window_16": candidates(16), "worker_timeout": """
        SELECT task_id FROM ai_text_task WHERE status='RUNNING' AND execution_token IS NOT NULL
            AND execution_deadline<=UTC_TIMESTAMP(6) ORDER BY execution_deadline,task_id LIMIT 100"""}
    sample = lab.sql(candidates(16) + ";").splitlines()
    sampled_events = [(str(uuid.UUID(row.split("\t")[0])), int(row.split("\t")[4])) for row in sample]
    update_plan = None
    if sampled_events:
        ids = ",".join(f"'{event}'" for event, _ in sampled_events)
        versions = ",".join(f"('{event}',{version})" for event, version in sampled_events)
        update_plan = lab.sql(f"""EXPLAIN UPDATE ai_task_outbox SET status='DISPATCHING',attempts=attempts+1,
            claim_token='00000000-0000-0000-0000-000000000000',locked_until=UTC_TIMESTAMP(6)+INTERVAL 60 SECOND,
            version=version+1, updated_at=UTC_TIMESTAMP(6)
            WHERE event_id IN ({ids}) AND (event_id,version) IN ({versions})
            AND ((status IN ('PENDING','RETRY') AND next_attempt_at<=UTC_TIMESTAMP(6))
                 OR (status='DISPATCHING' AND locked_until<=UTC_TIMESTAMP(6)));""")
    query_plans = explain(lab, choices)
    status = lab.sql("SELECT status,COUNT(*) FROM ai_task_outbox GROUP BY status;")
    report = {"utc": datetime.now(timezone.utc).isoformat(), "project": args.project, "observedOutbox": status.splitlines(),
              "sampleCandidates": len(sampled_events), "claimUpdateExplain": update_plan, "queries": query_plans,
              "serverStatus": lab.database_status()}
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(output, report["observedOutbox"], f"candidates={len(sampled_events)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="p1-ai-task-upgrade-round2b")
    parser.add_argument("--output", default="target/round2/outbox-plans.json")
    run(parser.parse_args())
