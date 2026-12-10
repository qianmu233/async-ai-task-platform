"""Prove execution-token and late-write guards with the production JDBC repository."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

from java_probe import run_probe
from lab_common import Lab


def verify(args):
    lab = Lab(args.project)
    run = "lease-" + uuid.uuid4().hex[:12]
    output = (Path(args.output) / run).resolve()
    lab.service("pause", "api")
    try:
        result = run_probe(lab, args.build, output, "ProtectedCompletionAcceptance")
    finally:
        lab.service("unpause", "api")
    evidence = next(json.loads(line.split(" ", 1)[1]) for line in result.splitlines() if line.startswith("LEASE_RESULT "))
    evidence["utc"] = datetime.now(timezone.utc).isoformat()
    (output / "lease.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(output, evidence)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="p1-ai-task-upgrade-checks")
    parser.add_argument("--build", default="target/upgrade/build")
    parser.add_argument("--output", default="target/upgrade/evidence/lease")
    verify(parser.parse_args())
