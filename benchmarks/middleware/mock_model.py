"""Deterministic OpenAI-compatible HTTP stub for the isolated middleware lab."""

import hashlib
import hmac
import json
import os
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def setting(name, default, maximum):
    value = int(os.environ.get(name, default))
    if not 0 <= value <= maximum:
        raise ValueError(f"{name} must be 0-{maximum}")
    return value


DELAY = setting("MOCK_DELAY_MS", 20, 60_000)
JITTER = setting("MOCK_JITTER_MS", 30, 60_000)
ERROR_PCT = setting("MOCK_ERROR_PCT", 0, 100)
KEY = os.environ["MOCK_API_KEY"]
LOCK = threading.Lock()
CALLS = Counter()
COUNTS = Counter()
ACTIVE = 0
PEAK_ACTIVE = 0


class MockServer(ThreadingHTTPServer):
    request_queue_size = 256


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def reply(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if os.environ.get("MOCK_CLOSE_CONNECTION") == "true":
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"status": "up"})
        elif self.path == "/stats":
            # The lab uses an input hash to verify duplicate external invocations.
            with LOCK:
                snapshot = {"active": ACTIVE, "peakActive": PEAK_ACTIVE, "counts": dict(COUNTS),
                            "uniqueInputs": len(CALLS), "duplicateCalls": sum(n - 1 for n in CALLS.values()),
                            "delayMs": DELAY, "jitterMs": JITTER, "errorPct": ERROR_PCT}
            self.reply(200, snapshot)
        elif self.path.startswith("/calls/"):
            with LOCK:
                count = CALLS[self.path.removeprefix("/calls/")]
            self.reply(200, {"calls": count})
        else:
            self.reply(404, {})

    def do_POST(self):
        global ACTIVE, PEAK_ACTIVE
        if self.path != "/v1/chat/completions":
            self.close_connection = True
            return self.reply(404, {})
        if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + KEY):
            self.close_connection = True
            return self.reply(401, {})
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 65_536:
                raise ValueError()
            prompt = json.loads(self.rfile.read(length))["messages"][0]["content"]
            digest = hashlib.sha256(prompt.encode()).hexdigest()
        except (ValueError, TypeError, AttributeError, KeyError, IndexError):
            self.close_connection = True
            return self.reply(400, {})

        scenario = prompt.split("\n", 1)[0]
        delay = DELAY + (int(digest[:8], 16) % (JITTER + 1))
        if scenario.startswith("[lab-delay-ms=") and scenario.endswith("]"):
            requested = scenario[14:-1]
            if requested.isascii() and requested.isdigit() and len(requested) <= 5:
                delay = min(int(requested), 30_000)
        outcome = "success"
        if scenario == "[lab-invalid]":
            outcome = "invalid"
        elif scenario == "[lab-503]" or int(digest[8:16], 16) % 100 < ERROR_PCT:
            outcome = "unavailable"
        with LOCK:
            ACTIVE += 1
            PEAK_ACTIVE = max(ACTIVE, PEAK_ACTIVE)
            CALLS[digest] += 1
            COUNTS["started"] += 1
        try:
            time.sleep(delay / 1000)
            if outcome == "invalid":
                self.reply(200, {"choices": []})
            elif outcome == "unavailable":
                self.reply(503, {"error": {"message": "mock unavailable"}})
            else:
                self.reply(200, {"choices": [{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": "Mock result " + digest[:16]}}]})
        finally:
            with LOCK:
                ACTIVE -= 1
                COUNTS[outcome] += 1


if __name__ == "__main__":
    with MockServer((os.environ.get("MOCK_BIND", "0.0.0.0"), int(os.environ.get("MOCK_PORT", 8000))), Handler) as server:
        server.serve_forever()
