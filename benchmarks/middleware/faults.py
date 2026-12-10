"""Fault assertions for the dedicated Compose lab. Do not run alongside load.py."""

import argparse
from base64 import b64encode
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from urllib.parse import quote
import uuid

from java_probe import run_probe
from lab_common import Http, Lab, wait_for


class Faults:
    def __init__(self, options):
        self.lab = Lab(options.project)
        self.lab.assert_mock(options.api, options.mock)
        self.build = options.build
        self.api = Http(options.api, 12)
        self.mock = Http(options.mock)
        self.broker = Http(options.rabbit, 8, keep_alive=False)
        user = self.lab.container_setting("rabbitmq", "RABBITMQ_DEFAULT_USER")
        password = self.lab.container_setting("rabbitmq", "RABBITMQ_DEFAULT_PASS")
        self.broker_auth = {"Authorization": "Basic " + b64encode(f"{user}:{password}".encode()).decode()}
        self.run = "fault-" + uuid.uuid4().hex[:12]
        self.output = Path(options.output) / self.run
        self.output.mkdir(parents=True)
        self.results = []

    def submit(self, key, prompt, status=202, error=None):
        code, body = self.api.request("/api/tasks", {"idempotencyKey": self.run + ":" + key, "input": prompt})
        assert code == status and (error is None or body.get("code") == error), (code, body)
        return body.get("taskId")

    def calls(self, prompt):
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        return self.mock.request("/calls/" + digest)[1]["calls"]

    def task(self, task_id):
        try:
            code, body = self.api.request(f"/api/tasks/{task_id}")
            return body if code == 200 else None
        except (OSError, ValueError):
            return None

    def state(self, task_id, expected, error=None, timeout=55):
        def observed():
            task = self.task(task_id)
            if task and task["status"] in ("SUCCESS", "FAILED"):
                assert (task["status"], task["errorCode"]) == (expected, error), task
                return task
            return task if task and task["status"] == expected else None
        return wait_for(observed, timeout)

    def healthy(self, service):
        wait_for(lambda: self.lab.docker("inspect", "--format", "{{.State.Health.Status}}",
                                         self.lab.container(service)) == "healthy", 75, 1)

    def queue(self, name="tasks"):
        try:
            status, body = self.broker.request("/api/queues/%2Fai-task-platform/" + quote("p1.upgrade.lab." + name),
                                               headers=self.broker_auth)
            return body if status == 200 else {}
        except (OSError, ValueError):
            return {}

    def terminal_duplicates(self):
        total = 0
        for worker in ("worker-a", "worker-b"):
            port = self.lab.docker("port", self.lab.container(worker), "8081/tcp").rsplit(":", 1)[1]
            status, metrics = Http(f"http://127.0.0.1:{port}", 5, keep_alive=False).request("/actuator/prometheus")
            assert status == 200
            total += sum(float(line.rsplit(" ", 1)[1]) for line in metrics.splitlines()
                         if line.startswith("task_worker_deliveries_total{") and 'outcome="TERMINAL_DUPLICATE"' in line)
        return total

    def parking_contains(self, task_id):
        code, records = self.broker.request("/api/queues/%2Fai-task-platform/p1.upgrade.lab.parking/get",
                                            {"count": 1000, "ackmode": "ack_requeue_true", "encoding": "auto"}, self.broker_auth)
        assert code == 200 and len(records) < 1000, "parking queue audit incomplete"
        return any(record["payload"] == task_id for record in records)

    def idempotency_and_duplicate(self):
        prompts = [f"Classify ticket {self.run}: A", f"Classify ticket {self.run}: B"]

        def send(index):
            prompt = prompts[index % 2]
            code, body = self.api.request("/api/tasks", {"idempotencyKey": self.run + ":idempotent", "input": prompt})
            return code, body, prompt

        with ThreadPoolExecutor(max_workers=64) as pool:
            results = list(pool.map(send, range(80)))
        counts = Counter(code for code, _, _ in results)
        assert counts == {202: 1, 200: 39, 409: 40}, counts
        _, winner, prompt = next(result for result in results if result[0] == 202)
        task_id = winner["taskId"]
        for code, body, text in results:
            assert (code in (200, 202) and body["taskId"] == task_id) if text == prompt else (
                code == 409 and body["code"] == "IDEMPOTENCY_CONFLICT")
        self.state(task_id, "SUCCESS")
        baseline = self.terminal_duplicates()
        assert not self.parking_contains(task_id), "original delivery was parked"
        assert "CONFIRMED 4" in run_probe(self.lab, self.build, self.output / "probe", "DuplicateTaskMessages", task_id, "4")
        wait_for(lambda: self.terminal_duplicates() >= baseline + 4, 25)
        wait_for(lambda: self.queue().get("messages") == 0, 20)
        assert not self.parking_contains(task_id), "a delivery for this task was parked"
        assert self.calls(prompt) == 1
        rows = [row for row in self.lab.task_rows(self.run) if row[0].endswith(":idempotent")]
        assert len(rows) == 1 and rows[0][2] == "SUCCESS" and rows[0][7] == "2" and rows[0][8] == "SENT", rows
        return {"http": dict(counts), "taskId": task_id, "duplicateMessages": 4, "modelCalls": 1, "dbRows": 1}

    def broker_and_api_outage(self):
        self.lab.service("stop", "rabbitmq", "--timeout", "2")
        try:
            task_ids = [self.submit(f"broker-{index}", f"Broker recovery {self.run} {index}") for index in range(12)]
            wait_for(lambda: any(row[8] == "RETRY" for row in self.lab.task_rows(self.run)), 25, 1)
            self.lab.service("kill", "api")
            self.lab.service("start", "api")
        finally:
            start = time.monotonic()
            self.lab.service("start", "rabbitmq")
        self.healthy("rabbitmq")
        for task_id in task_ids:
            self.state(task_id, "SUCCESS", timeout=90)
        rows = [row for row in self.lab.task_rows(self.run) if row[1] in task_ids]
        assert len(rows) == 12 and all(row[8] == "SENT" for row in rows) and any(int(row[9]) > 1 for row in rows)
        assert all(self.calls(f"Broker recovery {self.run} {index}") == 1 for index in range(12))
        return {"accepted": 12, "success": 12, "outboxAttempts": [int(row[9]) for row in rows],
                "secondsFromBrokerRestartToSuccess": round(time.monotonic() - start, 3)}

    def backlog(self):
        for worker in ("worker-b", "worker-a"):
            self.lab.service("stop", worker, "--timeout", "3")
        count = 250
        try:
            start_count = self.mock.request("/stats")[1]["counts"].get("started", 0)
            with ThreadPoolExecutor(max_workers=30) as pool:
                task_ids = list(pool.map(lambda index: self.submit(f"backlog-{index}",
                                                                  f"Backlog forecast {self.run} {index}"), range(count)))
            ready = wait_for(lambda: (self.queue().get("messages_ready") or 0) >= count, 40, 0.5)
            queue_at_peak = self.queue()
            assert ready and queue_at_peak["consumers"] == 0
            assert self.mock.request("/stats")[1]["counts"].get("started", 0) == start_count
        finally:
            start = time.monotonic()
            for worker in ("worker-a", "worker-b"):
                self.lab.service("start", worker)
        for task_id in task_ids:
            self.state(task_id, "SUCCESS", timeout=75)
        wait_for(lambda: self.queue().get("messages") == 0, 20)
        assert self.mock.request("/stats")[1]["counts"]["started"] - start_count == count
        return {"accepted": count, "success": count, "readyAtPeak": queue_at_peak["messages_ready"],
                "secondsFromWorkerRestartToDrain": round(time.monotonic() - start, 3)}

    def worker_killed(self):
        self.lab.service("stop", "worker-b", "--timeout", "3")
        prompt = "[lab-delay-ms=2200]\nAnalyze " + self.run
        try:
            wait_for(lambda: self.queue().get("consumers") == 4, 30)
            task_id = self.submit("kill", prompt)
            wait_for(lambda: self.calls(prompt) == 1, 12, 0.05)
            self.lab.service("kill", "worker-a")
            stopped_at = time.monotonic()
            self.lab.service("start", "worker-a")
            result = self.state(task_id, "FAILED", "TASK_TIMEOUT")
            assert self.calls(prompt) == 1
        finally:
            self.lab.service("start", "worker-b")
        wait_for(lambda: self.queue().get("consumers") == 8, 70)
        return {"taskId": task_id, "status": result["status"], "error": result["errorCode"], "modelCalls": 1,
                "secondsFromKillToTerminal": round(time.monotonic() - stopped_at, 3)}

    def redis_outage(self):
        self.lab.service("stop", "redis", "--timeout", "2")
        text = f"Redis outage {self.run}"
        try:
            wait_for(lambda: self.api.request("/actuator/health")[0] == 503, 25)
            self.submit("redis", text, 503, "RATE_LIMIT_UNAVAILABLE")
            assert not any(row[0].endswith(":redis") for row in self.lab.task_rows(self.run))
        finally:
            start = time.monotonic()
            self.lab.service("start", "redis")
        self.healthy("redis")
        wait_for(lambda: self.api.request("/actuator/health")[0] == 200, 30)
        task_id = self.submit("redis", text)
        self.state(task_id, "SUCCESS")
        assert self.calls(text) == 1
        return {"duringOutageHttp": 503, "acceptedDuringOutage": 0, "taskIdAfterRecovery": task_id,
                "secondsFromRedisRestartToSuccess": round(time.monotonic() - start, 3)}

    def model_failures(self):
        scenarios = (("format", "[lab-invalid]", "MODEL_RESPONSE_INVALID"),
                     ("timeout", "[lab-delay-ms=3500]", "MODEL_TIMEOUT"),
                     ("upstream", "[lab-503]", "MODEL_UPSTREAM_UNAVAILABLE"))
        results = []
        for key, marker, error in scenarios:
            prompt = marker + "\n" + self.run
            task_id = self.submit(key, prompt)
            self.state(task_id, "FAILED", error)
            if key == "timeout":
                # The mock can finish after the HTTP caller timed out. Check the stored terminal result again.
                time.sleep(1.5)
                self.state(task_id, "FAILED", error)
            assert self.calls(prompt) == 1
            results.append({"taskId": task_id, "error": error, "modelCalls": 1})
        return results

    def database_result_write(self):
        text = f"[lab-delay-ms=2100]\nDatabase result fault {self.run}"
        task_id = self.submit("db-result", text)
        wait_for(lambda: self.calls(text) == 1, 12, 0.05)
        paused_at = time.monotonic()
        self.lab.service("pause", "mysql")
        try:
            code, body = self.api.request("/api/tasks", {"idempotencyKey": self.run + ":unaccepted-db", "input": "test"})
            assert code == 503 and body.get("code") == "STORAGE_UNAVAILABLE", (code, body)
            time.sleep(max(0, 15 - (time.monotonic() - paused_at)))
        finally:
            start = time.monotonic()
            self.lab.service("unpause", "mysql")
        result = self.state(task_id, "FAILED", "TASK_TIMEOUT")
        assert self.calls(text) == 1
        rows = self.lab.task_rows(self.run)
        assert not any(row[0].endswith(":unaccepted-db") for row in rows)
        return {"taskId": task_id, "result": result["errorCode"], "modelCalls": 1,
                "secondsFromDbResumeToTerminal": round(time.monotonic() - start, 3)}

    def database_before_claim(self):
        prompt = f"Database claim outage {self.run}"
        services = ("worker-a", "worker-b")
        frozen = []
        try:
            for worker in services:
                self.lab.service("pause", worker)
                frozen.append(worker)
            task_id = self.submit("db-claim", prompt)
            wait_for(lambda: any(row[1] == task_id and row[8] == "SENT" for row in self.lab.task_rows(self.run)), 20)
            self.lab.service("pause", "mysql")
            try:
                while frozen:
                    self.lab.service("unpause", frozen[-1])
                    frozen.pop()

                def cooling_down():
                    return any("cooling down after claim storage failure task=" + task_id in self.lab.docker(
                        "logs", "--since", "65s", self.lab.container(worker)) for worker in services)

                wait_for(cooling_down, 55, 1)
                assert self.calls(prompt) == 0
            finally:
                start = time.monotonic()
                self.lab.service("unpause", "mysql")
        finally:
            for worker in frozen:
                self.lab.service("unpause", worker)
        self.state(task_id, "SUCCESS", timeout=65)
        wait_for(lambda: self.queue().get("consumers") == 8, 75)
        assert self.calls(prompt) == 1
        return {"taskId": task_id, "afterRecovery": "SUCCESS", "modelCalls": 1, "callsDuringOutage": 0,
                "secondsFromDbResumeToSuccess": round(time.monotonic() - start, 3)}

    def unroutable_exhaustion(self):
        route = "/api/bindings/%2Fai-task-platform/e/p1.upgrade.lab.exchange/q/p1.upgrade.lab.tasks"
        status, bindings = self.broker.request(route, headers=self.broker_auth)
        assert status == 200
        binding = next(entry for entry in bindings if entry["routing_key"] == "task" and not entry["arguments"])
        code, _ = self.broker.request(route + "/" + quote(binding["properties_key"], safe=""),
                                      headers=self.broker_auth, method="DELETE")
        assert code == 204
        text = f"Unroutable outbox {self.run}"
        started = time.monotonic()
        try:
            task_id = self.submit("unroutable", text)
            self.state(task_id, "FAILED", "DISPATCH_EXHAUSTED", timeout=100)
            row = next(row for row in self.lab.task_rows(self.run) if row[1] == task_id)
            assert row[7:11] == ["1", "ISOLATED", "12", "0"] and self.calls(text) == 0, row
        finally:
            restore_code, _ = self.broker.request(route, {"routing_key": "task", "arguments": {}}, self.broker_auth)
            assert restore_code in (201, 204), restore_code
        next_id = self.submit("rerouted", text + " restored")
        self.state(next_id, "SUCCESS")
        assert self.calls(text + " restored") == 1
        return {"taskId": task_id, "outbox": row[8], "attempts": int(row[9]), "modelCalls": 0,
                "taskVersion": int(row[7]), "secondsUntilRoutedTaskSucceeded": round(time.monotonic() - started, 3)}

    def ack_boundary(self):
        prompt = f"[lab-delay-ms=2200]\nACK boundary {self.run}"
        task_id = self.submit("ack", prompt)
        wait_for(lambda: self.calls(prompt) == 1, 12, 0.03)
        self.lab.service("kill", "rabbitmq")
        try:
            before_resume = self.state(task_id, "SUCCESS")
        finally:
            start = time.monotonic()
            self.lab.service("start", "rabbitmq")
        self.healthy("rabbitmq")
        wait_for(lambda: self.queue().get("consumers", 0) == 8 and self.queue().get("messages") == 0, 75)
        assert self.calls(prompt) == 1
        assert self.state(task_id, "SUCCESS") == before_resume
        return {"taskId": task_id, "committedWithBrokerDown": True, "modelCalls": 1,
                "secondsFromBrokerRestartToEmptyQueue": round(time.monotonic() - start, 3)}

    def run_all(self, selected):
        failed = False
        steps = (self.idempotency_and_duplicate, self.broker_and_api_outage, self.backlog,
                 self.worker_killed, self.redis_outage, self.model_failures, self.database_result_write,
                 self.database_before_claim, self.ack_boundary, self.unroutable_exhaustion)
        for step in steps:
            if selected and step.__name__ not in selected:
                continue
            start = time.monotonic()
            record = {"name": step.__name__, "utc": datetime.now(timezone.utc).isoformat()}
            try:
                record.update(passed=True, observations=step())
            except Exception as failure:
                record.update(passed=False, error=f"{type(failure).__name__}: {failure}")
                failed = True
            record["elapsedSeconds"] = round(time.monotonic() - start, 3)
            print(json.dumps(record), flush=True)
            self.results.append(record)
            (self.output / "faults.json").write_text(json.dumps(self.results, indent=2), encoding="utf-8")
        rows = self.lab.task_rows(self.run)
        (self.output / "task-rows.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
        print(f"Evidence: {self.output}")
        assert not failed, "one or more fault assertions failed"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="p1-ai-task-upgrade")
    parser.add_argument("--api", default="http://127.0.0.1:18081")
    parser.add_argument("--mock", default="http://127.0.0.1:18085")
    parser.add_argument("--rabbit", default="http://127.0.0.1:18673")
    parser.add_argument("--output", default="target/upgrade/evidence/faults")
    parser.add_argument("--build", default="target/upgrade/build")
    parser.add_argument("--scenario", action="append", choices=("idempotency_and_duplicate", "broker_and_api_outage",
                        "backlog", "worker_killed", "redis_outage", "model_failures", "database_result_write",
                        "database_before_claim", "ack_boundary", "unroutable_exhaustion"))
    args = parser.parse_args()
    Faults(args).run_all(args.scenario)
