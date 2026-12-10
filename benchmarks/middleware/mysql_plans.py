"""Seed isolated historical rows and compare real MySQL execution plans; no schema changes."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import uuid

from lab_common import Lab


def create_history(lab, run, rows):
    digits = " UNION ALL ".join(f"SELECT {digit}" for digit in range(10))
    key = f"CONCAT('{run}:', LPAD(n, 6, '0'))"
    hash_id = "CONCAT(SUBSTR(h,1,8),'-',SUBSTR(h,9,4),'-',SUBSTR(h,13,4),'-',SUBSTR(h,17,4),'-',SUBSTR(h,21,12))"
    query = f"""START TRANSACTION;
    INSERT INTO ai_text_task (task_id,idempotency_key,input_text,status,output_text,error_code,created_at,started_at,
                              completed_at,version)
    WITH digits(n) AS ({digits}),
         sequence(n) AS (SELECT a.n + b.n*10 + c.n*100 + d.n*1000 + e.n*10000
                         FROM digits a CROSS JOIN digits b CROSS JOIN digits c CROSS JOIN digits d CROSS JOIN digits e),
         payload AS (SELECT n, {key} AS idempotency_key, MD5({key}) AS h,
                            TIMESTAMPADD(SECOND,n,UTC_TIMESTAMP(6)-INTERVAL 90 DAY) AS created
                     FROM sequence WHERE n < {rows})
    SELECT {hash_id}, idempotency_key, CONCAT('Synthetic operations fixture ',n),
           IF(MOD(n,100)<94,'SUCCESS','FAILED'), IF(MOD(n,100)<94,'Mock historical result',NULL),
           IF(MOD(n,100)<94,NULL,'MODEL_UPSTREAM_UNAVAILABLE'), created,
           created, TIMESTAMPADD(MICROSECOND,(20+MOD(n,80))*1000,created), 2
    FROM payload;
    SELECT ROW_COUNT();
    INSERT INTO ai_task_outbox (event_id,task_id,event_type,status,attempts,next_attempt_at,sent_at,created_at,updated_at,version)
    SELECT CONCAT(SUBSTR(h,1,8),'-',SUBSTR(h,9,4),'-',SUBSTR(h,13,4),'-',SUBSTR(h,17,4),'-',SUBSTR(h,21,12)),
           task_id,'TASK_SUBMITTED','SENT',1,created_at,started_at,created_at,started_at,2
    FROM (SELECT task_id,created_at,started_at,MD5(CONCAT('event:',idempotency_key)) AS h
          FROM ai_text_task WHERE idempotency_key LIKE '{run}:%') seeded;
    SELECT ROW_COUNT();
    COMMIT;"""
    started = time.monotonic()
    result = lab.sql(query)
    assert result.splitlines() == [str(rows), str(rows)], result
    return round(time.monotonic() - started, 3)


def plans(lab, run):
    history_columns = "task_id,status,error_code,created_at,started_at,completed_at"
    period = "WHERE status='SUCCESS' AND created_at >= UTC_TIMESTAMP(6)-INTERVAL 120 DAY"
    order = " ORDER BY created_at DESC, task_id DESC LIMIT 30"
    deep_key = lab.sql("SELECT created_at,task_id FROM ai_text_task WHERE status='SUCCESS' "
                       "ORDER BY created_at DESC,task_id DESC LIMIT 1 OFFSET 10000;").split("\t")
    assert len(deep_key) == 2 and len(deep_key[1]) == 36, deep_key
    cursor = f" AND (created_at < '{deep_key[0]}' OR (created_at = '{deep_key[0]}' AND task_id < '{deep_key[1]}'))"
    cases = {
        "status_history_existing_index": f"SELECT {history_columns} FROM ai_text_task {period}{order}",
        "status_history_ignore_index": f"SELECT {history_columns} FROM ai_text_task IGNORE INDEX(idx_task_status_created) {period}{order}",
        "all_status_history": f"SELECT {history_columns} FROM ai_text_task ORDER BY created_at DESC,task_id DESC LIMIT 30",
        "filtered_history_offset": f"SELECT {history_columns} FROM ai_text_task {period}{order} OFFSET 10001",
        "filtered_history_keyset": f"SELECT {history_columns} FROM ai_text_task {period}{cursor}{order}",
        "timeout_due_index": """SELECT task_id FROM ai_text_task
         WHERE status='RUNNING' AND execution_token IS NOT NULL AND execution_deadline <= UTC_TIMESTAMP(6)
         ORDER BY execution_deadline,task_id LIMIT 100""",
    }
    assert lab.sql(cases["filtered_history_offset"] + ";") == lab.sql(cases["filtered_history_keyset"] + ";"), "different page"
    comparisons = explain(lab, cases | outbox_queries())
    batch = lab.sql(f"""START TRANSACTION;
                   UPDATE ai_text_task SET error_code='PLAN_REHEARSAL',version=version+1
                   WHERE idempotency_key LIKE '{run}:%' AND status='FAILED' LIMIT 100;
                   SELECT ROW_COUNT(); ROLLBACK;
                   SELECT COUNT(*) FROM ai_text_task WHERE idempotency_key LIKE '{run}:%' AND error_code='PLAN_REHEARSAL';""")
    assert batch == "100\n0", batch
    return comparisons, batch


def outbox_queries():
    before = """SELECT event_id,task_id,event_type,attempts,version FROM ai_task_outbox
    WHERE (status IN ('PENDING','RETRY') AND next_attempt_at <= UTC_TIMESTAMP(6))
       OR (status='DISPATCHING' AND locked_until <= UTC_TIMESTAMP(6)) ORDER BY next_attempt_at,event_id LIMIT 1"""

    def branch(state, column):
        return f"""(SELECT event_id,task_id,event_type,attempts,version,{column} AS ready_at FROM ai_task_outbox
             WHERE status='{state}' AND {column} <= UTC_TIMESTAMP(6) ORDER BY {column},event_id LIMIT 1)"""

    after = "SELECT * FROM (" + " UNION ALL ".join((branch("PENDING", "next_attempt_at"), branch("RETRY", "next_attempt_at"),
                                                    branch("DISPATCHING", "locked_until")))
    after += ") ready ORDER BY ready_at,event_id LIMIT 1"
    return {"outbox_before": before, "outbox_index_branches": after}


def explain(lab, cases):
    def analyze(query):
        return lab.sql(f"EXPLAIN ANALYZE {query};").replace('\\n', '\n')

    for query in cases.values():
        analyze(query)
    return {name: {"sql": query, "plans": [analyze(query) for _ in range(3)]} for name, query in cases.items()}


def observe_outbox(lab, output):
    query = "SELECT status,COUNT(*) FROM ai_task_outbox WHERE status IN ('PENDING','RETRY','DISPATCHING') GROUP BY status;"
    before = lab.sql(query).splitlines()
    if not before:
        raise AssertionError("No active Outbox rows to observe")
    comparisons = explain(lab, outbox_queries())
    after = lab.sql(query).splitlines()
    directory = Path(output) / ("active-outbox-" + uuid.uuid4().hex[:12])
    directory.mkdir(parents=True)
    report = {"utc": datetime.now(timezone.utc).isoformat(), "project": lab.project, "activeBefore": before,
              "activeAfter": after, "queries": comparisons}
    (directory / "mysql-plans.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(directory, {"activeBefore": before, "activeAfter": after})


def run(options):
    lab = Lab(options.project)
    if options.observe_outbox:
        observe_outbox(lab, options.output)
        return
    namespace = 'plan-' + uuid.uuid4().hex[:12]
    evidence = Path(options.output) / namespace
    evidence.mkdir(parents=True)
    seed_sec = create_history(lab, namespace, options.rows)
    groups = lab.sql(f"SELECT status,COUNT(*) FROM ai_text_task WHERE idempotency_key LIKE '{namespace}:%' GROUP BY status;")
    mysql = lab.sql("SELECT VERSION(),@@transaction_isolation,@@max_connections,@@innodb_buffer_pool_size;")
    statistics = lab.sql("SHOW GLOBAL STATUS WHERE Variable_name LIKE 'Innodb_row_lock%' OR Variable_name IN "
                         "('Threads_connected','Threads_running','Max_used_connections');")
    indices = lab.sql("SHOW INDEX FROM ai_text_task; SHOW INDEX FROM ai_task_outbox;")
    comparisons, batch = plans(lab, namespace)
    report = {"utc": datetime.now(timezone.utc).isoformat(), "seedRowsEachTable": options.rows,
              "seedTimeSeconds": seed_sec, "seedNamespace": namespace, "states": groups.splitlines(), "mysql": mysql,
              "serverStatus": statistics.splitlines(), "indexes": indices.splitlines(), "rolledBackBatch": batch.splitlines(),
              "queries": comparisons}
    (evidence / "mysql-plans.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(evidence, {"rows": options.rows, "seedSeconds": seed_sec, "states": groups.splitlines()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=50000)
    parser.add_argument("--project", default="p1-ai-task-upgrade")
    parser.add_argument("--output", default="target/upgrade/evidence/mysql")
    parser.add_argument("--observe-outbox", action="store_true", help="read-only plans during an active Outbox backlog")
    args = parser.parse_args()
    if not 20000 <= args.rows <= 100000:
        parser.error("rows must be 20000-100000")
    run(args)
