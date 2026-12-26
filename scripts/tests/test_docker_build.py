"""docker-build.yml's `plan` step and its `Decide the tags` step, run in bash with the environment the workflow gives them."""
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from test_release_line import GIT_ENV, _commit, _git

TEXT = (Path(__file__).resolve().parents[2] / ".github/workflows/docker-build.yml").read_text()
WORKFLOW = yaml.safe_load(TEXT)
# PyYAML reads the key `on` as True.
INPUTS = WORKFLOW[True]["workflow_call"]["inputs"]
PLAN = next(step for step in WORKFLOW["jobs"]["plan"]["steps"] if step.get("id") == "split")
DECIDE = next(step for step in WORKFLOW["jobs"]["build"]["steps"] if step.get("id") == "decide")
RUNNER = {"GITHUB_REPOSITORY": "Chodeus/Example", "GITHUB_REPOSITORY_OWNER": "Chodeus"}
# The hash in a leg's id, which every caller's cache scope and scan category carry.
SUM = hashlib.sha256(b"Example\0\0").hexdigest()[:8]


def _outputs(text):
    """A step's outputs as GitHub reads its file: `name=value` lines and `name<<EOF` blocks."""
    found, lines = {}, iter(text.splitlines())
    for line in lines:
        name, block, end = line.partition("<<")
        if block and "=" not in name:
            found[name] = "\n".join(iter(lambda: next(lines), end))
        else:
            name, _, found[name] = line.partition("=")
    return found


def _step(step, cwd, context=None, **inputs):
    """The step's exit code, what it printed and its outputs: `env:` filled from `inputs` or their defaults, any other value from `context`."""
    context = context or {}
    assert set(inputs) <= set(INPUTS) and set(context) <= set(step["env"])
    env = {}
    for name, value in step["env"].items():
        named = re.fullmatch(r"\$\{\{ inputs\.(\w+) \}\}", value)
        env[name] = str(inputs.get(named[1], INPUTS[named[1]]["default"])) if named else context.get(name, "")
    out = cwd / "github-output"
    out.write_text("")
    done = subprocess.run(["bash", "-c", step["run"]], cwd=cwd, env={**os.environ, **GIT_ENV, **RUNNER, **env, "GITHUB_OUTPUT": str(out)},
                          capture_output=True, text=True, check=False)
    return done.returncode, done.stdout.strip(), _outputs(out.read_text())


@pytest.fixture
def clone(tmp_path):
    """A clone of an origin whose `main` has three commits, and those commits, oldest first."""
    commits = [_commit(tmp_path / "origin", {"BASE_IMAGE": f"example:{number}"}) for number in (1, 2, 3)]
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin"), "work")
    return tmp_path / "work", *commits


def _decide(work, at, context, **inputs):
    """The step in a checkout of the commit `at`, in a run on `main` unless `context` names another ref."""
    _git(work, "checkout", "-q", at)
    return _step(DECIDE, work, {"REF": "refs/heads/main", **context}, **inputs)


def test_plan_keeps_the_ids_of_a_build_of_the_branch(tmp_path):
    code, _, out = _step(PLAN, tmp_path, platforms="linux/amd64")
    assert code == 0
    assert [leg["id"] for leg in json.loads(out["list"])] == [f"example-final-{SUM}-linux-amd64"]
    assert out["cache_from"] == f"type=gha,scope=example-final-{SUM}-linux-amd64"
    assert out["image"] == "ghcr.io/chodeus/example"


def test_plan_gives_a_build_with_ref_ids_of_its_own(tmp_path):
    code, _, out = _step(PLAN, tmp_path, platforms="linux/amd64", ref="v1.2.3")
    assert code == 0
    assert [leg["id"] for leg in json.loads(out["list"])] == [f"example-final-{SUM}-ref-linux-amd64"]
    assert out["cache_from"] == f"type=gha,scope=example-final-{SUM}-ref-linux-amd64"


def test_plan_refuses_a_latest_that_is_none_of_its_three_words(tmp_path):
    assert _step(PLAN, tmp_path, latest="yes") == (1, "::error::latest must be 'auto', 'true' or 'false', got 'yes'.", {})


def test_plan_refuses_auto_for_a_ref_with_a_tag_suffix(tmp_path):
    said = "::error::With ref and tag_suffix, latest must be 'true' or 'false': 'auto' cannot check a tag that has a suffix."
    assert _step(PLAN, tmp_path, ref="v1.2.3", tag_suffix="-full") == (1, said, {})


@pytest.mark.parametrize("latest", ["true", "false"])
def test_plan_takes_a_ref_with_a_tag_suffix_once_latest_is_given(tmp_path, latest):
    code, _, out = _step(PLAN, tmp_path, platforms="linux/amd64", ref="v1.2.3", tag_suffix="-full", latest=latest)
    assert code == 0
    assert out["image"] == "ghcr.io/chodeus/example"


def test_a_build_of_the_branch_head_takes_the_tags_of_its_ref(clone):
    work, _, _, head = clone
    assert _decide(work, head, {"SHA": head}) == (0, "", {"latest": "{{is_default_branch}}", "ref_tags": "true", "built": head})


@pytest.mark.parametrize("latest", ["true", "false"])
def test_a_build_of_the_branch_head_takes_latest_as_the_caller_gives_it(clone, latest):
    work, _, _, head = clone
    assert _decide(work, head, {"SHA": head}, latest=latest) == (0, "", {"latest": latest, "ref_tags": "true", "built": head})


@pytest.mark.parametrize("latest", ["auto", "true"])
def test_a_build_of_a_commit_the_branch_has_moved_past_skips_its_branch_tag_and_latest(clone, latest):
    work, _, passed, head = clone
    code, said, out = _decide(work, passed, {"SHA": passed}, latest=latest)
    assert (code, out) == (0, {"latest": "false", "ref_tags": "false", "built": passed})
    assert said == f"::warning::main has moved on to {head[:7]}, so this build of {passed[:7]} skips its branch tag and latest."


def test_a_build_of_a_pushed_tag_is_checked_against_no_branch(clone):
    work, _, tagged, _ = clone
    context = {"REF": "refs/tags/v1.2.3", "SHA": tagged}
    assert _decide(work, tagged, context) == (0, "", {"latest": "{{is_default_branch}}", "ref_tags": "true", "built": tagged})


def test_a_branch_that_origin_does_not_have_stops_the_build(clone):
    work, _, _, head = clone
    said = "::error::Could not read gone from origin, so nothing is published."
    assert _decide(work, head, {"REF": "refs/heads/gone", "SHA": head}) == (1, said, {})


# In these the run's commit is neither the built one nor the head of `main`, as when `main` moves on during a build of a release.
@pytest.mark.parametrize("answer", ["true", "false"])
def test_a_build_with_ref_takes_latest_from_the_guard_and_no_tag_of_the_run(clone, answer):
    work, release, run, _ = clone
    out = {"latest": answer, "ref_tags": "false", "built": release}
    assert _decide(work, release, {"SHA": run, "GUARD": answer}, ref="v1.2.3") == (0, "", out)


@pytest.mark.parametrize("latest", ["true", "false"])
def test_a_build_with_ref_takes_latest_as_the_caller_gives_it(clone, latest):
    work, release, run, _ = clone
    out = {"latest": latest, "ref_tags": "false", "built": release}
    assert _decide(work, release, {"SHA": run}, ref="v1.2.3", latest=latest) == (0, "", out)


@pytest.mark.parametrize("job", ["scan", "build"])
def test_each_job_checks_out_the_given_ref(job):
    checkout = next(step for step in WORKFLOW["jobs"][job]["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ inputs.ref }}"


def test_the_build_job_reads_the_outputs_that_the_step_gives(clone):
    work, _, _, head = clone
    _, _, out = _decide(work, head, {"SHA": head})
    assert set(re.findall(r"steps\.decide\.outputs\.(\w+)", TEXT)) == set(out)
