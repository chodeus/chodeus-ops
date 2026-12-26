"""docker-build.yml: its `plan` and `Decide the tags` steps run in bash with the environment the workflow gives them, and checks of how its jobs are wired."""
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from test_release_line import GIT_ENV, A, _act, _answer, _commit, _git, _written
from test_release_line_guard import GUARD, IMAGE, _built_from

TEXT = (Path(__file__).resolve().parents[2] / ".github/workflows/docker-build.yml").read_text()
WORKFLOW = yaml.safe_load(TEXT)
# PyYAML reads the key `on` as True.
INPUTS = WORKFLOW[True]["workflow_call"]["inputs"]
PLAN = next(step for step in WORKFLOW["jobs"]["plan"]["steps"] if step.get("id") == "split")
DECIDE = next(step for step in WORKFLOW["jobs"]["build"]["steps"] if step.get("id") == "decide")
RUNNER = {"GITHUB_REPOSITORY": "Chodeus/Example", "GITHUB_REPOSITORY_OWNER": "Chodeus"}
# The hash in a leg's id, which every caller's cache scope and scan category carry.
SUM = hashlib.sha256(b"Example\0\0").hexdigest()[:8]
COMMIT = "0123456789abcdef0123456789abcdef01234567"
OF_RUN = ["type=ref,event=branch", "type=ref,event=pr", "type=semver,pattern={{version}}", "type=semver,pattern={{major}}.{{minor}}"]
SHA_TAG, LATEST, ON_DEFAULT = "type=sha,prefix=sha-,format=short", "type=raw,value=latest", "type=raw,value=latest,enable={{is_default_branch}}"
RELEASED = ["type=semver,pattern={{version}},value=1.2.3", "type=semver,pattern={{major}}.{{minor}},value=1.2.3"]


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
    return done.returncode, done.stdout.strip(), _written(out)


@pytest.fixture
def clone(tmp_path):
    """A clone of an origin whose `main` has three commits, and those commits, oldest first."""
    commits = [_commit(tmp_path / "origin", {"BASE_IMAGE": f"example:{number}"}) for number in (1, 2, 3)]
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin"), "work")
    return tmp_path / "work", *commits


def _decide(work, at, context, **inputs):
    """The step in a checkout of `at`, in a run on `main` unless `context` names another ref: its code, its words, the rules it leaves on, its other outputs."""
    _git(work, "checkout", "-q", at)
    code, said, out = _step(DECIDE, work, {"REF": "refs/heads/main", **context}, **inputs)
    rules = out.pop("rules", "").splitlines()
    # The action takes its own default rules when it is given none, so a rule is turned off, never left out.
    assert code or len(rules) == len(OF_RUN + [SHA_TAG, LATEST] + RELEASED)
    return code, said, [rule.removesuffix(",enable=true") for rule in rules if not rule.endswith(",enable=false")], out


def test_plan_keeps_the_ids_of_a_build_of_the_branch(tmp_path):
    code, _, out = _step(PLAN, tmp_path, platforms="linux/amd64")
    assert code == 0
    assert [leg["id"] for leg in json.loads(out["list"])] == [f"example-final-{SUM}-linux-amd64"]
    assert out["cache_from"] == f"type=gha,scope=example-final-{SUM}-linux-amd64"
    assert out["image"] == "ghcr.io/chodeus/example"


def test_plan_gives_a_build_with_ref_ids_of_its_own(tmp_path):
    code, _, out = _step(PLAN, tmp_path, platforms="linux/amd64", ref=COMMIT)
    assert code == 0
    assert [leg["id"] for leg in json.loads(out["list"])] == [f"example-final-{SUM}-ref-linux-amd64"]
    assert out["cache_from"] == f"type=gha,scope=example-final-{SUM}-ref-linux-amd64"


@pytest.mark.parametrize("name", ["main", "v1.2.3", COMMIT[:7], COMMIT.upper()])
def test_plan_refuses_a_ref_that_is_not_a_full_commit_id(tmp_path, name):
    assert _step(PLAN, tmp_path, ref=name) == (1, f"::error::ref must be a full commit id, got '{name}'.", {})


def test_plan_refuses_a_latest_that_is_none_of_its_three_words(tmp_path):
    assert _step(PLAN, tmp_path, latest="yes") == (1, "::error::latest must be 'auto', 'true' or 'false', got 'yes'.", {})


def test_plan_refuses_auto_for_a_ref_with_a_tag_suffix(tmp_path):
    said = "::error::With ref and tag_suffix, latest must be 'true' or 'false': 'auto' cannot check a tag that has a suffix."
    assert _step(PLAN, tmp_path, ref=COMMIT, tag_suffix="-full") == (1, said, {})


@pytest.mark.parametrize("latest", ["true", "false"])
def test_plan_takes_a_ref_with_a_tag_suffix_once_latest_is_given(tmp_path, latest):
    code, _, out = _step(PLAN, tmp_path, platforms="linux/amd64", ref=COMMIT, tag_suffix="-full", latest=latest)
    assert code == 0
    assert out["image"] == "ghcr.io/chodeus/example"


@pytest.mark.parametrize("version,released", [("", []), ("1.2.3", RELEASED)])
def test_a_build_of_the_branch_head_takes_the_tags_of_its_ref(clone, version, released):
    work, _, _, head = clone
    rules = [*OF_RUN, SHA_TAG, ON_DEFAULT, *released]
    assert _decide(work, head, {"SHA": head}, release_version=version) == (0, "", rules, {"built": head, "tagged": "true"})


@pytest.mark.parametrize("latest,rule", [("true", [LATEST]), ("false", [])])
def test_a_build_of_the_branch_head_takes_latest_as_the_caller_gives_it(clone, latest, rule):
    work, _, _, head = clone
    assert _decide(work, head, {"SHA": head}, latest=latest) == (0, "", [*OF_RUN, SHA_TAG, *rule], {"built": head, "tagged": "true"})


@pytest.mark.parametrize("latest", ["auto", "true"])
def test_a_build_of_a_commit_the_branch_has_moved_past_keeps_its_sha_tag_alone(clone, latest):
    work, _, passed, head = clone
    said = f"::warning::main has moved on to {head[:7]}, so this build of {passed[:7]} skips its branch tag and latest."
    assert _decide(work, passed, {"SHA": passed}, latest=latest) == (0, said, [SHA_TAG], {"built": passed, "tagged": "true"})


def test_a_build_of_a_pushed_tag_is_checked_against_no_branch(clone):
    work, _, tagged, _ = clone
    context = {"REF": "refs/tags/v1.2.3", "SHA": tagged}
    assert _decide(work, tagged, context) == (0, "", [*OF_RUN, SHA_TAG, ON_DEFAULT], {"built": tagged, "tagged": "true"})


def test_a_branch_that_origin_does_not_have_stops_the_build(clone):
    work, _, _, head = clone
    said = "::error::Could not read gone from origin, so nothing is published."
    assert _decide(work, head, {"REF": "refs/heads/gone", "SHA": head}) == (1, said, [], {})


# In the next three tests the run's commit is neither the built one nor the head of `main`, as when `main` moves on during a build of a release.
@pytest.mark.parametrize("version,released", [("", []), ("1.2.3", RELEASED)])
def test_a_build_with_ref_that_the_guard_allows_takes_latest_and_no_tag_of_the_run(clone, version, released):
    work, release, run, _ = clone
    got = _decide(work, release, {"SHA": run, "GUARD": "true"}, ref=release, release_version=version)
    assert got == (0, "", [LATEST, *released], {"built": release, "tagged": "true"})


def test_a_release_that_the_guard_refuses_keeps_its_version_tags(clone):
    work, release, run, _ = clone
    got = _decide(work, release, {"SHA": run, "GUARD": "false"}, ref=release, release_version="1.2.3")
    assert got == (0, "", RELEASED, {"built": release, "tagged": "true"})


@pytest.mark.parametrize("latest,rule", [("true", [LATEST]), ("false", [])])
def test_a_build_with_ref_takes_latest_as_the_caller_gives_it(clone, latest, rule):
    work, release, run, _ = clone
    got = _decide(work, release, {"SHA": run}, ref=release, latest=latest, release_version="1.2.3")
    assert got == (0, "", [*rule, *RELEASED], {"built": release, "tagged": "true"})


def test_a_build_that_the_real_guard_refuses_and_that_has_no_version_is_left_with_no_tag(tmp_path):
    release = _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.2.3")
    later = _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A, "APP": "2"})
    _answer(tmp_path, "docker", _built_from(later, later))
    _, answer = _act(tmp_path, action=GUARD, at=release, image=IMAGE)
    read = re.fullmatch(r"\$\{\{ steps\.guard\.outputs\.(\w+) \}\}", DECIDE["env"]["GUARD"])[1]
    said = "::notice::This build may not move latest and has no release_version, so no tag is left and nothing is pushed."
    got = _decide(tmp_path / "work", release, {"SHA": later, "GUARD": answer[read]}, ref=release)
    assert got == (0, said, [], {"built": release, "tagged": "false"})


def test_every_checkout_takes_the_given_ref():
    steps = [(name, step) for name, job in WORKFLOW["jobs"].items() for step in job.get("steps", [])]
    given = [(name, step.get("with", {}).get("ref")) for name, step in steps if step.get("uses", "").startswith("actions/checkout@")]
    assert given == [("scan", "${{ inputs.ref }}"), ("build", "${{ inputs.ref }}")]


def test_the_build_job_reads_the_outputs_that_the_step_gives(clone):
    work, _, _, head = clone
    _git(work, "checkout", "-q", head)
    _, _, out = _step(DECIDE, work, {"REF": "refs/heads/main", "SHA": head})
    assert set(re.findall(r"steps\.decide\.outputs\.(\w+)", TEXT)) == set(out)
