import http.client
import json
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit


class Http:
    def __init__(self, root, timeout=20, keep_alive=True):
        address = urlsplit(root)
        if address.scheme != "http" or address.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("The lab driver accepts local HTTP endpoints only")
        self.host = address.hostname
        self.port = address.port
        self.timeout = timeout
        self.keep_alive = keep_alive
        self.connections = threading.local()

    def request(self, path, payload=None, headers=None, *, method=None):
        headers = dict(headers or {})
        if not self.keep_alive:
            headers["Connection"] = "close"
        connection = getattr(self.connections, "connection", None)
        if connection is None:
            connection = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
            self.connections.connection = connection
        try:
            if payload is None:
                connection.request(method or "GET", path, headers=headers)
            else:
                connection.request(method or "POST", path, json.dumps(payload).encode(),
                                   {"Content-Type": "application/json", **headers})
            response = connection.getresponse()
            data = response.read()
            content = response.getheader("Content-Type", "")
            return response.status, json.loads(data) if "json" in content and data else data.decode()
        except (OSError, http.client.HTTPException):
            connection.close()
            self.connections.connection = None
            raise
        finally:
            if not self.keep_alive:
                connection.close()
                self.connections.connection = None


class Lab:
    def __init__(self, project="p1-ai-task-upgrade"):
        if not re.fullmatch(r"p1-ai-task-upgrade(?:-[a-z0-9]{1,24})?", project):
            raise ValueError("Use the dedicated middleware lab project")
        self.project = project

    def docker(self, *args, stdin=None, timeout=120):
        result = subprocess.run(["docker", *args], text=True, encoding="utf-8", capture_output=True,
                                input=stdin, timeout=timeout, check=False)
        if result.returncode:
            raise RuntimeError(f"Docker {args[0]} failed ({result.returncode}): {result.stderr[-1000:]}")
        return result.stdout.strip()

    def container(self, name):
        candidates = self.docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}",
                                 "--filter", f"label=com.docker.compose.service={name}").splitlines()
        if len(candidates) != 1:
            raise RuntimeError(f"Expected exactly one {self.project} container for {name}")
        return candidates[0]

    def service(self, action, name, *options):
        return self.docker(action, *options, self.container(name))

    def container_setting(self, name, key):
        entries = self.docker("inspect", "--format", "{{range .Config.Env}}{{println .}}{{end}}", self.container(name))
        return next(line.split("=", 1)[1] for line in entries.splitlines() if line.startswith(key + "="))

    def assert_mock(self, api, mock):
        for service in ("worker-a", "worker-b", "worker-c", "worker-d"):
            ids = self.docker("ps", "-q", "--filter", f"label=com.docker.compose.project={self.project}",
                              "--filter", f"label=com.docker.compose.service={service}")
            if not ids and service != "worker-a":
                continue
            if self.container_setting(service, "MODEL_BASE_URL") != "http://mock-model:8000/v1":
                raise RuntimeError("The load/fault driver requires the isolated mock model for every Worker")
        for service, port, address in (("api", "8081/tcp", api), ("mock-model", "8000/tcp", mock)):
            published = self.docker("port", self.container(service), port)
            if published != f"127.0.0.1:{urlsplit(address).port}":
                raise RuntimeError(f"Endpoint does not belong to the active isolated {service} container")

    def sql(self, query, root=False):
        auth = ('MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot' if root else
                'MYSQL_PWD="$MYSQL_PASSWORD" mysql -u"$MYSQL_USER"')
        return self.docker("exec", "-i", self.container("mysql"), "sh", "-ec",
                           auth + " --default-character-set=utf8mb4 -N -B ai_task_platform", stdin=query)

    def task_rows(self, run):
        if not re.fullmatch(r"[a-z0-9-]{1,80}", run):
            raise ValueError("Use a literal benchmark run prefix")
        result = self.sql(f"""SELECT t.idempotency_key,t.task_id,t.status,COALESCE(t.error_code,''),
            COALESCE(TIMESTAMPDIFF(MICROSECOND,t.created_at,t.started_at),''),
            COALESCE(TIMESTAMPDIFF(MICROSECOND,t.started_at,t.completed_at),''),
            COALESCE(TIMESTAMPDIFF(MICROSECOND,t.created_at,t.completed_at),''),t.version,
            o.status,o.attempts,IF(t.output_text IS NULL,0,1),UNIX_TIMESTAMP(t.created_at),
            COALESCE(UNIX_TIMESTAMP(t.completed_at),'')
            FROM ai_text_task t JOIN ai_task_outbox o ON o.task_id=t.task_id
            WHERE t.idempotency_key LIKE '{run}:%' ORDER BY t.idempotency_key;""")
        return [line.split("\t") for line in result.splitlines()]

    def progress(self, run):
        if not re.fullmatch(r"[a-z0-9-]{1,80}", run):
            raise ValueError("Use a literal benchmark run prefix")
        result = self.sql(f"""SELECT t.status, COUNT(*), SUM(o.status='SENT')
            FROM ai_text_task t JOIN ai_task_outbox o ON o.task_id=t.task_id
            WHERE t.idempotency_key LIKE '{run}:%' GROUP BY t.status;""")
        return {stage: (int(count), int(sent)) for stage, count, sent in
                (line.split("\t") for line in result.splitlines())}

    def phase_rows(self, run):
        if not re.fullmatch(r"[a-z0-9-]{1,80}", run):
            raise ValueError("Use a literal benchmark run prefix")
        result = self.sql(f"""SELECT t.task_id,
            TIMESTAMPDIFF(MICROSECOND,t.created_at,o.created_at),
            COALESCE(TIMESTAMPDIFF(MICROSECOND,o.created_at,o.sent_at),''),
            COALESCE(TIMESTAMPDIFF(MICROSECOND,o.sent_at,t.started_at),''),
            o.version
            FROM ai_text_task t JOIN ai_task_outbox o ON o.task_id=t.task_id
            WHERE t.idempotency_key LIKE '{run}:%' ORDER BY t.idempotency_key;""")
        return [line.split("\t") for line in result.splitlines()]

    def database_status(self):
        rows = self.sql("""SHOW GLOBAL STATUS WHERE Variable_name IN
            ('Innodb_deadlocks','Innodb_row_lock_waits','Innodb_row_lock_time','Max_used_connections','Threads_connected');""")
        return {key: int(value) for key, value in (line.split("\t") for line in rows.splitlines())}

    def queues(self):
        output = self.docker("exec", self.container("rabbitmq"), "rabbitmqctl", "-q", "list_queues", "-p",
                             "/ai-task-platform", "--formatter", "json", "name", "messages_ready",
                             "messages_unacknowledged", "consumers", timeout=30)
        return json.loads(output)


def wait_for(check, timeout=60, interval=0.2):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"Condition was not satisfied within {timeout}s")
        time.sleep(interval)
