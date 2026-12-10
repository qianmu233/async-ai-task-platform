"""Run the k6 ramps inside the dedicated lab network and reconcile accepted tasks."""

import argparse
from collections import Counter
import json
from pathlib import Path
import uuid

from lab_common import Http, Lab, wait_for
from load import ROW_FIELDS, write_csv


def run(project, directory, image, api, model):
    lab = Lab(project)
    lab.assert_mock(api, model)
    mock = Http(model)
    run_id = "k6-ramp-" + uuid.uuid4().hex[:12]
    output = (Path(directory) / run_id).resolve()
    output.mkdir(parents=True)
    script = Path(__file__).with_name("ramp.k6.js").resolve()
    network = project + "_default"
    assert lab.docker("network", "inspect", "--format", '{{index .Labels "com.docker.compose.project"}}', network) == project
    before = mock.request("/stats")[1]
    lab.docker("run", "--rm", "--network", network, "--mount", f"type=bind,source={script},target=/lab/ramp.js,readonly",
               "--mount", f"type=bind,source={output},target=/out", "-e", "API_BASE=http://api:8081", "-e", f"RUN_PREFIX={run_id}",
               image, "run", "--quiet", "--out", "json=/out/k6-raw.json.gz", "/lab/ramp.js", timeout=160)
    stats = json.loads((output / "k6-summary.json").read_text(encoding="utf-8"))["metrics"]
    accepted = stats["tasks_accepted"]["values"]["count"]

    def settled():
        rows = lab.task_rows(run_id)
        return rows if len(rows) == accepted and all(row[2] == "SUCCESS" and row[8] == "SENT" for row in rows) else None

    rows = wait_for(settled, 250, 2)
    write_csv(output / "tasks.csv", ROW_FIELDS, rows)
    after = mock.request("/stats")[1]
    report = {"image": lab.docker("image", "inspect", "--format", "{{index .RepoDigests 0}}", image),
              "accepted": accepted, "states": dict(Counter(row[2] for row in rows)),
              "modelCalls": after["counts"]["started"] - before["counts"].get("started", 0),
              "duplicateModelCalls": after["duplicateCalls"] - before["duplicateCalls"]}
    (output / "reconciliation.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["modelCalls"] == accepted and report["duplicateModelCalls"] == 0, report
    print(output, report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="p1-ai-task-upgrade")
    parser.add_argument("--output", default="target/upgrade/evidence/runs")
    parser.add_argument("--image", default="grafana/k6:latest")
    parser.add_argument("--api", default="http://127.0.0.1:18081")
    parser.add_argument("--mock", default="http://127.0.0.1:18085")
    args = parser.parse_args()
    run(args.project, args.output, args.image, args.api, args.mock)
