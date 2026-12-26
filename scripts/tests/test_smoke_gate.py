"""The smoke workflow's own gate step, run in bash on job results in the shape GitHub hands it."""
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/smoke-reusables.yml").read_text())
GATE = WORKFLOW["jobs"]["smoke"]
STEP = next(s for s in GATE["steps"] if s.get("name") == "Every smoke job succeeded")


def _gate(**changed):
    results = {**dict.fromkeys(GATE["needs"], "success"), **changed}
    needs = {job: {"result": result, "outputs": {}} for job, result in results.items()}
    return subprocess.run(["bash", "-c", STEP["run"]], env={**os.environ, "NEEDS": json.dumps(needs)},
                          capture_output=True, text=True, check=False)


def test_the_gate_waits_for_every_other_job():
    assert sorted(GATE["needs"]) == sorted(job for job in WORKFLOW["jobs"] if job != "smoke")


def test_the_gate_runs_after_a_failed_job():
    assert GATE["if"] == "${{ always() }}"


def test_the_gate_passes_when_every_job_succeeded():
    run = _gate()
    assert (run.returncode, run.stdout.strip()) == (0, f"all {len(GATE['needs'])} smoke jobs succeeded")


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
def test_the_gate_fails_and_names_the_job_that_did_not_succeed(result):
    run = _gate(**{"smoke-docker-build": result})
    assert run.returncode == 1
    assert run.stdout.strip() == f"::error::smoke jobs that did not succeed: smoke-docker-build={result}"
