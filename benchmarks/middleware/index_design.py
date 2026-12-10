"""Measure approved history indexes before and after a separately executed migration."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

from lab_common import Lab
from mysql_plans import create_history, explain


INDEXES = {"idx_task_history_created", "idx_task_recent_completion"}


def measure(args):
    if not args.project.startswith("p1-ai-task-upgrade-index"):
        raise ValueError("Use the separately provisioned index-only lab")
    lab = Lab(args.project)
    location = Path(args.output)
    location.mkdir(parents=True, exist_ok=True)
    existing = lab.sql("SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
                       "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='ai_text_task';").splitlines()
    if args.phase == "before":
        assert not INDEXES.intersection(existing), existing
        seed = "index-" + uuid.uuid4().hex[:12]
        seed_seconds = create_history(lab, seed, 50000)
    else:
        assert INDEXES.issubset(existing), existing
        previous = json.loads((location / "index-before.json").read_text(encoding="utf-8"))
        seed, seed_seconds = previous["seed"], previous["seedSeconds"]
    state_rows = lab.sql(f"SELECT status,COUNT(*) FROM ai_text_task WHERE idempotency_key LIKE '{seed}:%' GROUP BY status;")
    assert state_rows.splitlines() == ["FAILED\t3000", "SUCCESS\t47000"], state_rows
    from_time = lab.sql(f"SELECT MAX(completed_at)-INTERVAL 60 SECOND FROM ai_text_task WHERE idempotency_key LIKE '{seed}:%';")
    queries = {
        "history_first_page": "SELECT task_id,status,error_code,created_at,started_at,completed_at "
                              "FROM ai_text_task ORDER BY created_at DESC,task_id DESC LIMIT 30",
        "recent_completion": "SELECT COUNT(CASE WHEN status='SUCCESS' THEN 1 END),COUNT(CASE WHEN status='FAILED' THEN 1 END) "
                             f"FROM ai_text_task WHERE completed_at > '{from_time}'",
    }
    results = {name: lab.sql(query + ";") for name, query in queries.items()}
    if args.phase == "after":
        assert results == previous["queryResults"], "Query results changed across the index change"
    sizes = lab.sql("SELECT TABLE_ROWS,DATA_LENGTH,INDEX_LENGTH FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='ai_text_task';")
    evidence = {"utc": datetime.now(timezone.utc).isoformat(), "project": args.project, "phase": args.phase,
                "seed": seed, "seedSeconds": seed_seconds, "rows": 50000, "statuses": state_rows.splitlines(),
                "indexes": existing, "estRowsDataIndexBytes": sizes, "queryResults": results, "queries": explain(lab, queries)}
    (location / ("index-" + args.phase + ".json")).write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(args.phase, location, "rows=50000", "indexes=" + ",".join(existing))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="p1-ai-task-upgrade-index2")
    parser.add_argument("--phase", choices=("before", "after"), required=True)
    parser.add_argument("--output", default="target/round2/index")
    measure(parser.parse_args())
