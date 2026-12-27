"""docker-build.yml: its `plan` and `Decide the tags` steps run in bash with the environment the workflow gives them, and checks of how its jobs are wired."""
import hashlib
import json
import os
import re
import shutil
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
TEST = next(step for step in WORKFLOW["jobs"]["scan"]["steps"] if step.get("id") == "test")
RUNNER = {"GITHUB_REPOSITORY": "Chodeus/Example", "GITHUB_REPOSITORY_OWNER": "Chodeus"}
# The hash in a leg's id, which every caller's cache scope and scan category carry.
SUM = hashlib.sha256(b"Example\0\0").hexdigest()[:8]
COMMIT = "0123456789abcdef0123456789abcdef01234567"
OF_RUN = ["type=ref,event=branch", "type=ref,event=pr", "type=semver,pattern={{version}}", "type=semver,pattern={{major}}.{{minor}}"]
SHA_TAG, LATEST, ON_DEFAULT = "type=sha,prefix=sha-,format=short", "type=raw,value=latest", "type=raw,value=latest,enable={{is_default_branch}}"
RELEASED = ["type=semver,pattern={{version}},value=1.2.3", "type=semver,pattern={{major}}.{{minor}},value=1.2.3"]
# A git whose first `git.drops` calls of ls-remote fail as a dropped connection does. The sleep only writes its seconds down;
# the timeout writes its limit down and runs the command with no limit.
FLAKY_GIT = """#!/usr/bin/env bash
if [ "$1" = ls-remote ]; then
  echo call >> "$TOOLS/git.calls"
  if [ "$(wc -l < "$TOOLS/git.calls")" -le "$(cat "$TOOLS/git.drops")" ]; then
    echo "fatal: unable to access origin" >&2
    exit 128
  fi
fi
exec "$REAL_GIT" "$@"
"""
NO_SLEEP = '#!/usr/bin/env bash\necho "$1" >> "$TOOLS/sleeps"\n'
NO_LIMIT = '#!/usr/bin/env bash\necho "$1" >> "$TOOLS/limits"\nshift\nexec "$@"\n'
# The run that release_version 'auto' reads a release for: a push to the default branch.
PUSH = {"EVENT": "push", "DEFAULT_BRANCH": "main"}


def _step(step, cwd, context=None, **inputs):
    """The step's exit code, what it printed and its outputs: `env:` filled from `inputs` or their defaults, a plain value kept, any other from `context`."""
    context = context or {}
    assert set(inputs) <= set(INPUTS) and set(context) <= set(step["env"])
    env = {}
    for name, value in step["env"].items():
        named = re.fullmatch(r"\$\{\{ inputs\.(\w+) \}\}", value)
        env[name] = str(inputs.get(named[1], INPUTS[named[1]]["default"])) if named else context.get(name, "" if "${{" in value else value)
    out = cwd / "github-output"
    out.write_text("")
    paths = {"GITHUB_OUTPUT": str(out), "RUNNER_TEMP": str(cwd / "runner-temp")}
    done = subprocess.run(["bash", "-c", step["run"]], cwd=cwd, env={**os.environ, **GIT_ENV, **RUNNER, **env, **paths},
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


def test_plan_refuses_auto_for_the_version_of_a_build_with_ref(tmp_path):
    said = "::error::With ref, release_version must be the version itself: 'auto' reads the tags at the commit of the run, not at ref."
    assert _step(PLAN, tmp_path, ref=COMMIT, release_version="auto") == (1, said, {})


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


@pytest.mark.parametrize("tag,later", [("v1.2.4", "1.2.4"), ("1.2.10", "1.2.10"), ("v1.2.4+7", "1.2.4"), ("v1.2.3", ""), ("v1.2.2", ""), ("v1.3.0", ""),
                                       ("v11.2.4", ""), ("v1.2.4-rc.1", ""), ("v1.2.x", ""), ("v1x2.4", "")])
def test_the_minor_tag_of_a_release_follows_the_highest_patch_of_its_minor(clone, tag, later):
    work, release, run, head = clone
    _git(work.parent / "origin", "tag", tag, head)
    said = later and f"::notice::The repository has a tag for {later}, so this build of 1.2.3 leaves the tag 1.2-full where it is."
    got = _decide(work, release, {"SHA": run}, ref=release, latest="false", release_version="1.2.3", tag_suffix="-full")
    assert got == (0, said, RELEASED[:1] if later else RELEASED, {"built": release, "tagged": "true"})


def test_a_pushed_tag_that_a_later_patch_has_passed_leaves_the_minor_tag(clone):
    work, _, tagged, head = clone
    _git(work.parent / "origin", "tag", "v1.2.4", head)
    said = "::notice::The repository has a tag for 1.2.4, so this build of 1.2.3 leaves the tag 1.2 where it is."
    got = _decide(work, tagged, {"REF": "refs/tags/v1.2.3", "SHA": tagged})
    assert got == (0, said, [*OF_RUN[:3], SHA_TAG, ON_DEFAULT], {"built": tagged, "tagged": "true"})


def test_a_release_with_build_metadata_is_placed_by_its_patch(clone):
    work, release, run, head = clone
    _git(work.parent / "origin", "tag", "v1.2.4", head)
    said = "::notice::The repository has a tag for 1.2.4, so this build of 1.2.3+5 leaves the tag 1.2 where it is."
    got = _decide(work, release, {"SHA": run}, ref=release, latest="false", release_version="1.2.3+5")
    assert got == (0, said, [RELEASED[0].replace("1.2.3", "1.2.3+5")], {"built": release, "tagged": "true"})


def test_a_build_with_ref_in_a_run_on_a_tag_is_checked_against_no_tag(clone):
    work, release, run, head = clone
    _git(work.parent / "origin", "tag", "v1.2.4", head)
    got = _decide(work, release, {"REF": "refs/tags/v1.2.3", "SHA": run}, ref=release, latest="true")
    assert got == (0, "", [LATEST], {"built": release, "tagged": "true"})


def _versioned(version):
    """The two release rules for `version`; none for no version."""
    return [rule.replace("1.2.3", version) for rule in RELEASED] if version else []


@pytest.mark.parametrize("annotated", [False, True], ids=["lightweight", "annotated"])
@pytest.mark.parametrize("names,version", [
    (["v1.2.3"], "1.2.3"),
    (["v1.2.3", "v1.10.0", "v1.9.9"], "1.10.0"),
    (["v1.2.3-rc.1", "v2", "v1.2", "v1.2.3.4", "release/v1.2.3", "1.2.3"], ""),
    ([], ""),
])
def test_auto_takes_the_version_of_the_highest_release_tag_at_the_commit(clone, annotated, names, version):
    work, _, _, head = clone
    for name in names:
        _git(work.parent / "origin", "tag", *(("-a", "-m", "release") if annotated else ()), name, head)
    got = _decide(work, head, {"SHA": head, **PUSH}, release_version="auto")
    assert got == (0, f"The release cut from {head}: {version or 'none'}.", [*OF_RUN, SHA_TAG, ON_DEFAULT, *_versioned(version)],
                   {"built": head, "tagged": "true"})


@pytest.mark.parametrize("context,version", [
    pytest.param({**PUSH, "EVENT": "workflow_dispatch"}, "", id="a dispatch on the default branch"),
    pytest.param({**PUSH, "REF": "refs/heads/nightly"}, "", id="a push to another branch"),
    pytest.param({**PUSH, "REF": "refs/heads/nightly", "DEFAULT_BRANCH": "nightly"}, "1.2.3", id="a push to a default branch of another name"),
])
def test_auto_reads_a_version_only_in_a_push_to_the_default_branch(clone, context, version):
    work, _, _, head = clone
    _git(work.parent / "origin", "tag", "v1.2.3", head)
    _git(work.parent / "origin", "branch", "nightly", head)
    got = _decide(work, head, {"SHA": head, **context}, release_version="auto")
    said = f"The release cut from {head}: {version}." if version else "release_version 'auto' gives no version: this run is not a push to main."
    assert got == (0, said, [*OF_RUN, SHA_TAG, ON_DEFAULT, *_versioned(version)], {"built": head, "tagged": "true"})


def test_auto_gives_no_version_to_the_commit_after_a_release(clone):
    work, _, released, head = clone
    _git(work.parent / "origin", "tag", "v1.2.3", released)
    got = _decide(work, head, {"SHA": head, **PUSH}, release_version="auto")
    assert got == (0, f"The release cut from {head}: none.", [*OF_RUN, SHA_TAG, ON_DEFAULT], {"built": head, "tagged": "true"})


def test_auto_keeps_the_version_of_a_release_that_the_branch_has_moved_past(clone):
    work, _, released, head = clone
    _git(work.parent / "origin", "tag", "v1.2.3", released)
    said = (f"The release cut from {released}: 1.2.3.\n"
            f"::warning::main has moved on to {head[:7]}, so this build of {released[:7]} skips its branch tag and latest.")
    got = _decide(work, released, {"SHA": released, **PUSH}, release_version="auto")
    assert got == (0, said, [SHA_TAG, *RELEASED], {"built": released, "tagged": "true"})


@pytest.fixture
def flaky(tmp_path, monkeypatch):
    """Puts the flaky git, the sleep that does not wait and the timeout that sets no limit in front of the real ones; returns the folder of their files."""
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, text in (("git", FLAKY_GIT), ("sleep", NO_SLEEP), ("timeout", NO_LIMIT)):
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    monkeypatch.setenv("REAL_GIT", shutil.which("git"))
    monkeypatch.setenv("TOOLS", str(tools))
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    return tools


def _asked(flaky, drops):
    """Set how many calls drop, and start the counts again."""
    (flaky / "git.drops").write_text(str(drops))
    for name in ("git.calls", "sleeps", "limits"):
        (flaky / name).write_text("")


@pytest.mark.parametrize("drops,code,sleeps", [(0, 0, []), (2, 0, ["5", "5"]), (3, 1, ["5", "5"])])
def test_the_branch_head_is_asked_for_three_times_before_the_build_stops(clone, flaky, drops, code, sleeps):
    work, _, _, head = clone
    _git(work, "checkout", "-q", head)
    _asked(flaky, drops)
    got, said, _ = _step(DECIDE, work, {"REF": "refs/heads/main", "SHA": head})
    assert (got, said) == (code, "::error::Could not read main from origin, so nothing is published." if code else "")
    assert ((flaky / "sleeps").read_text().split(), (flaky / "limits").read_text().split()) == (sleeps, ["30"] * min(drops + 1, 3))


def test_a_branch_that_origin_does_not_have_is_asked_for_once(clone, flaky):
    work, _, _, head = clone
    _git(work, "checkout", "-q", head)
    _asked(flaky, 0)
    assert _step(DECIDE, work, {"REF": "refs/heads/gone", "SHA": head})[0] == 1
    assert ((flaky / "git.calls").read_text().split(), (flaky / "sleeps").read_text()) == (["call"], "")


@pytest.mark.parametrize("drops,code,sleeps", [(2, 0, ["5", "5"]), (3, 1, ["5", "5"])])
def test_the_tags_are_asked_for_three_times_before_the_build_stops(clone, flaky, drops, code, sleeps):
    work, release, run, _ = clone
    _git(work, "checkout", "-q", release)
    _asked(flaky, drops)
    got, said, out = _step(DECIDE, work, {"SHA": run}, ref=release, latest="false", release_version="1.2.3")
    assert (got, said) == (code, "::error::Could not read the tags of origin, so nothing is published." if code else "")
    assert (out.get("tagged"), (flaky / "sleeps").read_text().split()) == (None if code else "true", sleeps)


@pytest.mark.parametrize("drops,code,sleeps", [(2, 0, ["5", "5"]), (3, 1, ["5", "5"])])
def test_the_tags_at_the_commit_are_asked_for_three_times_before_the_build_stops(clone, flaky, drops, code, sleeps):
    work, _, _, head = clone
    _git(work.parent / "origin", "tag", "v1.2.3", head)
    _git(work, "checkout", "-q", head)
    _asked(flaky, drops)
    got, said, out = _step(DECIDE, work, {"REF": "refs/heads/main", "SHA": head, **PUSH}, release_version="auto")
    assert (got, said) == (code, "::error::Could not read the tags of origin, so nothing is published." if code else f"The release cut from {head}: 1.2.3.")
    assert (out.get("tagged"), (flaky / "sleeps").read_text().split()) == (None if code else "true", sleeps)


def test_a_version_that_is_no_plain_release_is_checked_against_no_tag(clone, flaky):
    work, release, run, _ = clone
    _asked(flaky, 9)
    got = _decide(work, release, {"SHA": run}, ref=release, latest="false", release_version="1.2.3-rc.1")
    rules = [rule.replace("1.2.3", "1.2.3-rc.1") for rule in RELEASED]
    assert (got, (flaky / "git.calls").read_text()) == ((0, "", rules, {"built": release, "tagged": "true"}), "")


def _script(checkout, body, mode=0o755, name="tests/check.sh"):
    """The file `name` in the checkout, with `body` after its bash line."""
    path = checkout / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(mode)


@pytest.mark.parametrize("given", ["tests/check.sh", "check.sh"])
def test_the_test_script_gets_the_image_and_the_runners_own_builder(tmp_path, given):
    _script(tmp_path, 'echo "$# $1 $BUILDX_BUILDER"', name=given)
    assert _step(TEST, tmp_path, {"IMAGE": "chodeus-scan:abc"}, test_script=given) == (0, "1 chodeus-scan:abc default", {})


def test_a_test_script_that_fails_stops_the_leg_with_its_own_code(tmp_path):
    _script(tmp_path, "echo the check failed\nexit 3")
    assert _step(TEST, tmp_path, {"IMAGE": "chodeus-scan:abc"}, test_script="tests/check.sh") == (3, "the check failed", {})


@pytest.mark.parametrize("given,mode", [("tests/check.sh", None), ("tests/check.sh", 0o644), ("tests", 0o755)])
def test_a_test_script_that_is_no_executable_file_stops_the_leg(tmp_path, given, mode):
    if mode:
        _script(tmp_path, "echo ran", mode)
    said = f"::error::test_script '{given}' is not an executable file in the checkout of this build."
    assert _step(TEST, tmp_path, {"IMAGE": "chodeus-scan:abc"}, test_script=given) == (1, said, {})


def test_the_test_script_finds_no_token_file_that_an_earlier_step_left(tmp_path):
    temp = tmp_path / "runner-temp"
    temp.mkdir()
    for name in ("git-credentials-0a1b.config", "kept.txt"):
        (temp / name).write_text("")
    _script(tmp_path, 'ls "$RUNNER_TEMP"')
    assert _step(TEST, tmp_path, {"IMAGE": "chodeus-scan:abc"}, test_script="tests/check.sh") == (0, "kept.txt", {})


def test_both_scans_take_the_ignore_files():
    scans = [step["with"] for step in WORKFLOW["jobs"]["scan"]["steps"] if step.get("uses", "").startswith("aquasecurity/trivy-action@")]
    assert [scan.get("trivyignores") for scan in scans] == ["${{ inputs.trivy_ignores }}"] * 2


def test_every_checkout_takes_the_given_ref():
    steps = [(name, step) for name, job in WORKFLOW["jobs"].items() for step in job.get("steps", [])]
    given = [(name, step.get("with", {}).get("ref")) for name, step in steps if step.get("uses", "").startswith("actions/checkout@")]
    assert given == [("scan", "${{ inputs.ref }}"), ("build", "${{ inputs.ref }}")]


def test_the_build_job_reads_the_outputs_that_the_step_gives(clone):
    work, _, _, head = clone
    _git(work, "checkout", "-q", head)
    _, _, out = _step(DECIDE, work, {"REF": "refs/heads/main", "SHA": head})
    assert set(re.findall(r"steps\.decide\.outputs\.(\w+)", TEXT)) == set(out)
