"""Compare synchronous HTTP and local async using the existing Java benchmark server fixture."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid
import zipfile

from lab_common import Http, wait_for
from load import prompt_for, quantiles, write_csv


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def measure(api, mode, concurrency, count, prefix):
    path = "/benchmark/sync/tasks" if mode == "sync" else "/api/tasks"
    expected = 200 if mode == "sync" else 202

    def submit(index):
        key = f"{prefix}:{index:08d}"
        category, prompt = prompt_for(key, index)
        start = time.perf_counter()
        code, result = api.request(path, {"idempotencyKey": key, "input": prompt})
        return index, code, result.get("taskId"), category, (time.perf_counter() - start) * 1000, key

    begin = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        rows = list(pool.map(submit, range(count)))
    submit_span = time.perf_counter() - begin
    assert all(row[1] == expected and row[2] for row in rows), [row for row in rows if row[1] != expected][:5]

    def read(index):
        task_id = rows[index][2]

        def terminal():
            http, body = api.request(f"/api/tasks/{task_id}")
            assert http == 200 and body["status"] != "FAILED", (http, body)
            return body if body["status"] == "SUCCESS" else None

        state = wait_for(terminal, 45, 0.05)
        if index < 5:
            digest = hashlib.sha256(prompt_for(rows[index][5], index)[1].encode()).hexdigest()
            code, result = api.request(f"/api/tasks/{task_id}/result")
            assert code == 200 and result["output"] == "Mock result " + digest[:16]
        created, started, completed = [datetime.fromisoformat(state[field]) for field in
                                       ("createdAt", "startedAt", "completedAt")]
        return (*rows[index], (started - created).total_seconds() * 1000,
                (completed - started).total_seconds() * 1000, (completed - created).total_seconds() * 1000,
                created, completed)

    with ThreadPoolExecutor(max_workers=min(concurrency, 20)) as pool:
        details = list(pool.map(read, range(len(rows))))
    task_span = (max(row[10] for row in details) - min(row[9] for row in details)).total_seconds()
    return details, {"mode": mode, "concurrency": concurrency, "accepted": count, "submitRps": count / submit_span,
                     "completedRps": count / task_span, "httpMs": quantiles([row[4] for row in details]),
                     "queueMs": quantiles([row[6] for row in details]), "workerMs": quantiles([row[7] for row in details]),
                     "endToEndMs": quantiles([row[8] for row in details])}


def run(args):
    run_id = "modes-" + uuid.uuid4().hex[:10]
    directory = (Path(args.output) / run_id).resolve()
    directory.mkdir(parents=True)
    build = Path(args.build).resolve()
    runtime = directory / "runtime"
    runtime.mkdir()
    with zipfile.ZipFile(build / "ai-task-platform-0.1.0-SNAPSHOT.jar") as archive:
        for name in archive.namelist():
            if name.startswith("BOOT-INF/lib/") and name.endswith(".jar"):
                (runtime / Path(name).name).write_bytes(archive.read(name))
    classpath = os.pathsep.join(str(path) for path in (build / "test-classes", build / "classes", runtime / "*"))
    java = [args.java, "-Xms96m", "-Xmx256m", "-XX:ActiveProcessorCount=4", "-Dbenchmark.local.workers=8",
            "-Dbenchmark.local.queue=256", "-Dbenchmark.tomcat.threads=128", "-cp", classpath,
            "benchmark.acceptance.AsyncAcceptanceBenchmark"]
    port = free_port()
    mock_url = f"http://127.0.0.1:{port}"
    mock = Http(mock_url)
    env = {key: value for key, value in os.environ.items() if key not in ("JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS")}
    # This token belongs to the existing loopback-only Java benchmark fixture.
    mock_env = env | {"MOCK_API_KEY": "local-benchmark-only", "MOCK_BIND": "127.0.0.1", "MOCK_PORT": str(port),
                      "MOCK_ERROR_PCT": "0", "MOCK_DELAY_MS": "20", "MOCK_JITTER_MS": "30", "MOCK_CLOSE_CONNECTION": "true"}
    children = []

    def start(label, command, options):
        with (directory / (label + ".log")).open("wb") as log:
            process = subprocess.Popen(command, env=options, stdout=log, stderr=log)
        children.append(process)
        return process

    try:
        provider = start("mock", [sys.executable, str(Path(__file__).with_name("mock_model.py"))], mock_env)

        def mock_ready():
            if provider.poll() is not None:
                raise RuntimeError("Mock process exited before readiness")
            try:
                return mock.request("/health")[0] == 200
            except OSError:
                return False

        wait_for(mock_ready, 30)
        clients = {}
        for mode in ("sync", "asyn"):
            readiness = directory / f"{mode}-ready.json"
            process = start(mode, [*java, "server", mode, mock_url + "/v1", str(readiness)], env)

            def read_ready():
                if process.poll() is not None:
                    raise RuntimeError(f"Fixture {mode} exited before readiness")
                try:
                    return json.loads(readiness.read_text(encoding="utf-8"))
                except (FileNotFoundError, json.JSONDecodeError):
                    return None

            state = wait_for(read_ready, 60)
            clients[mode] = Http(f"http://127.0.0.1:{state['port']}")
        raw, detail = [], []
        for concurrency in (10, 50, 100):
            for round_no in range(1, args.rounds + 1):
                order = ("sync", "asyn") if round_no % 2 else ("asyn", "sync")
                for mode in order:
                    name = f"{run_id}-{concurrency}-{round_no}-{mode}"
                    measure(clients[mode], mode, min(concurrency, 12), 12, name + "-warm")
                    rows, group = measure(clients[mode], mode, concurrency, args.requests, name)
                    raw.extend((concurrency, round_no, mode, *row) for row in rows)
                    detail.append(group | {"round": round_no})
        model = mock.request("/stats")[1]
        assert model["counts"]["started"] == len(detail) * (args.requests + 12) and model["duplicateCalls"] == 0, model
        write_csv(directory / "mode-requests.csv", ("concurrency", "round", "mode", "index", "status", "taskId", "type",
                  "httpMs", "key", "queueMs", "workerMs", "endToEndMs", "createdAt", "completedAt"), raw)
        java_version = subprocess.run([args.java, "-version"], capture_output=True, text=True, check=True).stderr.splitlines()[0]
        report = {"utc": datetime.now(timezone.utc).isoformat(), "java": java_version, "groups": detail, "mock": model,
                  "asyncWorkers": 8, "asyncQueueCapacity": 256, "tomcatThreads": 128, "warmupPerGroup": 12}
        (directory / "mode-comparison.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(directory)
    finally:
        for process in reversed(children):
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", default="target/upgrade/comparison-build")
    parser.add_argument("--output", default="target/upgrade/evidence/comparison")
    parser.add_argument("--java", default="java")
    parser.add_argument("--requests", type=int, default=120)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if not 100 <= args.requests <= 240 or not 1 <= args.rounds <= 5:
        parser.error("requests must be 100-240 per group, rounds must be 1-5")
    run(args)
