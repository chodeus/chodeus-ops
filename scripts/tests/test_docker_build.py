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
PLAN, BUILT, VERSION, LABELS = (next(step for step in WORKFLOW["jobs"]["plan"]["steps"] if step.get("id") == name) for name in ("split", "commit", "version", "labels"))
BUILD = {step.get("id"): step for step in WORKFLOW["jobs"]["build"]["steps"]}
DECIDE = BUILD["decide"]
TEST = next(step for step in WORKFLOW["jobs"]["scan"]["steps"] if step.get("id") == "test")
RUNNER = {"GITHUB_REPOSITORY": "Chodeus/Example", "GITHUB_REPOSITORY_OWNER": "Chodeus"}
# The hash in a leg's id, which every caller's cache scope and scan category carry.
SUM = hashlib.sha256(b"Example\0\0").hexdigest()[:8]
COMMIT = "0123456789abcdef0123456789abcdef01234567"
# What `plan` hands a build beside the version: labels, which the action never leaves empty.
HANDED = {"LABELS": f"org.opencontainers.image.revision={COMMIT}"}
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
    assert set(inputs) <= set(INPUTS) and set(context) <= set(step.get("env", {}))
    env = {}
    for name, value in step.get("env", {}).items():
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


def _worked(text, known):
    """`text` with each `${{ }}` worked out by GitHub's rules for the operators of this workflow, but strings compared with their case: a name is its value in `known`, or empty."""
    def one(found):
        code = re.sub(r"'[^']*'|[a-z_]+(?:\.[a-z_]+)+", lambda part: part[0] if part[0][0] == "'" else repr(known.get(part[0], "")), found[1])
        value = eval(code.replace("&&", " and ").replace("||", " or "), {"__builtins__": {}, "format": lambda form, *given: form.format(*given)})
        return {True: "true", False: "false"}.get(value, value)
    return re.sub(r"\$\{\{(.+?)\}\}", one, text)


def _decide(work, at, context, release_version="", asked=None, **inputs):
    """The step in a checkout of `at`, in a run on `main` unless `context` names another ref, given labels and `plan`'s version (`asked`: what the caller gave, if not that): its code, words, rules, other outputs."""
    _git(work, "checkout", "-q", at)
    handed = {"REF": "refs/heads/main", **HANDED, "RELEASE_VERSION": release_version, **context}
    code, said, out = _step(DECIDE, work, handed, release_version=release_version if asked is None else asked, **inputs)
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


@pytest.mark.parametrize("suffix,flavor", [("", "latest=false"), ("-full", "latest=false,suffix=-full,onlatest=true")])
def test_the_labels_and_the_tags_take_a_flavor_that_keeps_latest_off_and_carries_the_suffix(suffix, flavor):
    assert [_worked(step["with"]["flavor"], {"inputs.tag_suffix": suffix}) for step in (LABELS, BUILD["meta"])] == [flavor, flavor]


@pytest.mark.parametrize("version,asked,released", [("", "", []), ("", "auto", []), ("1.2.3", "1.2.3", RELEASED), ("1.2.3", "auto", RELEASED)])
def test_a_build_of_the_branch_head_takes_the_tags_of_its_ref(clone, version, asked, released):
    work, _, _, head = clone
    rules = [*OF_RUN, SHA_TAG, ON_DEFAULT, *released]
    assert _decide(work, head, {"SHA": head}, release_version=version, asked=asked) == (0, "", rules, {"tagged": "true"})


@pytest.mark.parametrize("handed", [{"LABELS": ""}, {"RELEASE_VERSION": ""}, {"RELEASE_VERSION": "1.2.4"}], ids=["no labels", "no version", "another version"])
def test_a_build_that_the_labels_or_the_version_of_plan_did_not_reach_stops(clone, handed):
    work, _, _, head = clone
    said = ("::error::The plan job's labels or release version did not reach this job, so nothing is published. GitHub skips a job output that holds the value "
            "of a secret, and the plan job warns of each one that it skips: give this workflow no secret whose value is part of them.")
    assert _decide(work, head, {"SHA": head, **handed}, release_version="1.2.3") == (1, said, [], {})


@pytest.mark.parametrize("latest,rule", [("true", [LATEST]), ("false", [])])
def test_a_build_of_the_branch_head_takes_latest_as_the_caller_gives_it(clone, latest, rule):
    work, _, _, head = clone
    assert _decide(work, head, {"SHA": head}, latest=latest) == (0, "", [*OF_RUN, SHA_TAG, *rule], {"tagged": "true"})


@pytest.mark.parametrize("latest", ["auto", "true"])
def test_a_build_of_a_commit_the_branch_has_moved_past_keeps_its_sha_tag_alone(clone, latest):
    work, _, passed, head = clone
    said = f"::warning::main has moved on to {head[:7]}, so this build of {passed[:7]} skips its branch tag and latest."
    assert _decide(work, passed, {"SHA": passed}, latest=latest) == (0, said, [SHA_TAG], {"tagged": "true"})


def test_a_build_of_a_pushed_tag_is_checked_against_no_branch(clone):
    work, _, tagged, _ = clone
    context = {"REF": "refs/tags/v1.2.3", "SHA": tagged}
    assert _decide(work, tagged, context) == (0, "", [*OF_RUN, SHA_TAG, ON_DEFAULT], {"tagged": "true"})


def test_a_branch_that_origin_does_not_have_stops_the_build(clone):
    work, _, _, head = clone
    said = "::error::Could not read gone from origin, so nothing is published."
    assert _decide(work, head, {"REF": "refs/heads/gone", "SHA": head}) == (1, said, [], {})


# In the next three tests the run's commit is neither the built one nor the head of `main`, as when `main` moves on during a build of a release.
@pytest.mark.parametrize("version,released", [("", []), ("1.2.3", RELEASED)])
def test_a_build_with_ref_that_the_guard_allows_takes_latest_and_no_tag_of_the_run(clone, version, released):
    work, release, run, _ = clone
    got = _decide(work, release, {"SHA": run, "GUARD": "true"}, ref=release, release_version=version)
    assert got == (0, "", [LATEST, *released], {"tagged": "true"})


def test_a_release_that_the_guard_refuses_keeps_its_version_tags(clone):
    work, release, run, _ = clone
    got = _decide(work, release, {"SHA": run, "GUARD": "false"}, ref=release, release_version="1.2.3")
    assert got == (0, "", RELEASED, {"tagged": "true"})


@pytest.mark.parametrize("latest,rule", [("true", [LATEST]), ("false", [])])
def test_a_build_with_ref_takes_latest_as_the_caller_gives_it(clone, latest, rule):
    work, release, run, _ = clone
    got = _decide(work, release, {"SHA": run}, ref=release, latest=latest, release_version="1.2.3")
    assert got == (0, "", [*rule, *RELEASED], {"tagged": "true"})


def test_a_build_that_the_real_guard_refuses_and_that_has_no_version_is_left_with_no_tag(tmp_path):
    release = _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.2.3")
    later = _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A, "APP": "2"})
    _answer(tmp_path, "docker", _built_from(later, later))
    _, answer = _act(tmp_path, action=GUARD, at=release, image=IMAGE)
    read = re.fullmatch(r"\$\{\{ steps\.guard\.outputs\.(\w+) \}\}", DECIDE["env"]["GUARD"])[1]
    said = "::notice::This build may not move latest and has no release_version, so no tag is left and nothing is pushed."
    got = _decide(tmp_path / "work", release, {"SHA": later, "GUARD": answer[read]}, ref=release)
    assert got == (0, said, [], {"tagged": "false"})


@pytest.mark.parametrize("tag,later", [("v1.2.4", "1.2.4"), ("1.2.10", "1.2.10"), ("v1.2.4+7", "1.2.4"), ("v1.2.3", ""), ("v1.2.2", ""), ("v1.3.0", ""),
                                       ("v11.2.4", ""), ("v1.2.4-rc.1", ""), ("v1.2.x", ""), ("v1x2.4", "")])
def test_the_minor_tag_of_a_release_follows_the_highest_patch_of_its_minor(clone, tag, later):
    work, release, run, head = clone
    _git(work.parent / "origin", "tag", tag, head)
    said = later and f"::notice::The repository has a tag for {later}, so this build of 1.2.3 leaves the tag 1.2-full where it is."
    got = _decide(work, release, {"SHA": run}, ref=release, latest="false", release_version="1.2.3", tag_suffix="-full")
    assert got == (0, said, RELEASED[:1] if later else RELEASED, {"tagged": "true"})


def test_a_pushed_tag_that_a_later_patch_has_passed_leaves_the_minor_tag(clone):
    work, _, tagged, head = clone
    _git(work.parent / "origin", "tag", "v1.2.4", head)
    said = "::notice::The repository has a tag for 1.2.4, so this build of 1.2.3 leaves the tag 1.2 where it is."
    got = _decide(work, tagged, {"REF": "refs/tags/v1.2.3", "SHA": tagged})
    assert got == (0, said, [*OF_RUN[:3], SHA_TAG, ON_DEFAULT], {"tagged": "true"})


def test_a_release_with_build_metadata_is_placed_by_its_patch(clone):
    work, release, run, head = clone
    _git(work.parent / "origin", "tag", "v1.2.4", head)
    said = "::notice::The repository has a tag for 1.2.4, so this build of 1.2.3+5 leaves the tag 1.2 where it is."
    got = _decide(work, release, {"SHA": run}, ref=release, latest="false", release_version="1.2.3+5")
    assert got == (0, said, [RELEASED[0].replace("1.2.3", "1.2.3+5")], {"tagged": "true"})


def test_a_build_with_ref_in_a_run_on_a_tag_is_checked_against_no_tag(clone):
    work, release, run, head = clone
    _git(work.parent / "origin", "tag", "v1.2.4", head)
    got = _decide(work, release, {"REF": "refs/tags/v1.2.3", "SHA": run}, ref=release, latest="true")
    assert got == (0, "", [LATEST], {"tagged": "true"})


def _auto(work, at, context=PUSH):
    """`Resolve the release version` given 'auto', in a checkout of `at` and a push of it to `main` unless `context` says otherwise: its code, its words, its outputs."""
    _git(work, "checkout", "-q", at)
    return _step(VERSION, work, {"REF": "refs/heads/main", "SHA": at, **context}, release_version="auto")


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
    assert _auto(work, head) == (0, f"The release cut from {head}: {version or 'none'}.", {"version": version})


@pytest.mark.parametrize("context,version", [
    pytest.param({**PUSH, "EVENT": "workflow_dispatch"}, "", id="a dispatch on the default branch"),
    pytest.param({**PUSH, "REF": "refs/heads/nightly"}, "", id="a push to another branch"),
    pytest.param({**PUSH, "REF": "refs/heads/nightly", "DEFAULT_BRANCH": "nightly"}, "1.2.3", id="a push to a default branch of another name"),
])
def test_auto_reads_a_version_only_in_a_push_to_the_default_branch(clone, context, version):
    work, _, _, head = clone
    _git(work.parent / "origin", "tag", "v1.2.3", head)
    _git(work.parent / "origin", "branch", "nightly", head)
    said = f"The release cut from {head}: {version}." if version else "release_version 'auto' gives no version: this run is not a push to main."
    assert _auto(work, head, context) == (0, said, {"version": version})


def test_auto_gives_no_version_to_the_commit_after_a_release(clone):
    work, _, released, head = clone
    _git(work.parent / "origin", "tag", "v1.2.3", released)
    assert _auto(work, head) == (0, f"The release cut from {head}: none.", {"version": ""})


def test_the_version_that_auto_reads_tags_a_release_that_the_branch_has_moved_past(clone):
    work, _, released, head = clone
    _git(work.parent / "origin", "tag", "v1.2.3", released)
    code, said, out = _auto(work, released)
    assert (code, said) == (0, f"The release cut from {released}: 1.2.3.")
    said = f"::warning::main has moved on to {head[:7]}, so this build of {released[:7]} skips its branch tag and latest."
    assert _decide(work, released, {"SHA": released}, release_version=out["version"], asked="auto") == (0, said, [SHA_TAG, *RELEASED], {"tagged": "true"})


@pytest.mark.parametrize("given", ["1.2.3", ""])
def test_a_version_that_the_caller_gives_is_passed_on_as_it_is(tmp_path, given):
    assert _step(VERSION, tmp_path, release_version=given) == (0, "", {"version": given})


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
    got, said, _ = _step(DECIDE, work, {**HANDED, "REF": "refs/heads/main", "SHA": head})
    assert (got, said) == (code, "::error::Could not read main from origin, so nothing is published." if code else "")
    assert ((flaky / "sleeps").read_text().split(), (flaky / "limits").read_text().split()) == (sleeps, ["30"] * min(drops + 1, 3))


def test_a_branch_that_origin_does_not_have_is_asked_for_once(clone, flaky):
    work, _, _, head = clone
    _git(work, "checkout", "-q", head)
    _asked(flaky, 0)
    assert _step(DECIDE, work, {**HANDED, "REF": "refs/heads/gone", "SHA": head})[0] == 1
    assert ((flaky / "git.calls").read_text().split(), (flaky / "sleeps").read_text()) == (["call"], "")


@pytest.mark.parametrize("drops,code,sleeps", [(2, 0, ["5", "5"]), (3, 1, ["5", "5"])])
def test_the_tags_are_asked_for_three_times_before_the_build_stops(clone, flaky, drops, code, sleeps):
    work, release, run, _ = clone
    _git(work, "checkout", "-q", release)
    _asked(flaky, drops)
    got, said, out = _step(DECIDE, work, {**HANDED, "SHA": run, "RELEASE_VERSION": "1.2.3"}, ref=release, latest="false", release_version="1.2.3")
    assert (got, said) == (code, "::error::Could not read the tags of origin, so nothing is published." if code else "")
    assert (out.get("tagged"), (flaky / "sleeps").read_text().split()) == (None if code else "true", sleeps)


@pytest.mark.parametrize("drops,code,sleeps", [(2, 0, ["5", "5"]), (3, 1, ["5", "5"])])
def test_the_tags_at_the_commit_are_asked_for_three_times_before_the_build_stops(clone, flaky, drops, code, sleeps):
    work, _, _, head = clone
    _git(work.parent / "origin", "tag", "v1.2.3", head)
    _asked(flaky, drops)
    got, said, out = _auto(work, head)
    assert (got, said) == (code, "::error::Could not read the tags of origin, so nothing is published." if code else f"The release cut from {head}: 1.2.3.")
    assert (out.get("version"), (flaky / "sleeps").read_text().split()) == (None if code else "1.2.3", sleeps)


def _reads(step):
    """The two functions that read origin, as the step has them."""
    return re.search(r"asked\(\) \{.*?\n\}\n.*?tags_of\(\) \{.*?\n\}\n", step["run"], re.S)[0]


def test_plan_and_decide_read_origin_with_the_same_two_functions():
    assert _reads(VERSION) == _reads(DECIDE)


def test_a_version_that_is_no_plain_release_is_checked_against_no_tag(clone, flaky):
    work, release, run, _ = clone
    _asked(flaky, 9)
    got = _decide(work, release, {"SHA": run}, ref=release, latest="false", release_version="1.2.3-rc.1")
    rules = [rule.replace("1.2.3", "1.2.3-rc.1") for rule in RELEASED]
    assert (got, (flaky / "git.calls").read_text()) == ((0, "", rules, {"tagged": "true"}), "")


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
    assert given == [("plan", "${{ inputs.ref }}"), ("scan", "${{ inputs.ref }}"), ("build", "${{ inputs.ref }}")]


def test_the_build_job_reads_the_outputs_that_the_step_gives(clone):
    work, _, _, head = clone
    _git(work, "checkout", "-q", head)
    _, _, out = _step(DECIDE, work, {**HANDED, "REF": "refs/heads/main", "SHA": head})
    assert set(re.findall(r"steps\.decide\.outputs\.(\w+)", TEXT)) == set(out)


def test_the_build_job_takes_the_version_and_the_labels_from_plan():
    # The input itself can be the word 'auto', which names no version: the step only holds the version of `plan` against it.
    handed = {"RELEASE_VERSION": "${{ needs.plan.outputs.version }}", "ASKED_VERSION": "${{ inputs.release_version }}", "LABELS": "${{ needs.plan.outputs.labels }}"}
    assert {name: DECIDE["env"][name] for name in handed} == handed
    assert BUILD["build"]["with"]["labels"] == "${{ needs.plan.outputs.labels }}"


def test_plan_reads_the_commit_that_is_built_from_a_checkout_that_every_run_makes(clone, tmp_path):
    work, _, passed, _ = clone
    _git(work, "checkout", "-q", passed)
    assert _step(BUILT, work) == (0, "", {"built": passed})
    # Where git names no commit, the step stops and gives none.
    (tmp_path / "bare").mkdir()
    assert _step(BUILT, tmp_path / "bare")[::2] == (128, {})
    steps = WORKFLOW["jobs"]["plan"]["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert "if" not in checkout and steps.index(checkout) < steps.index(BUILT)


def test_plan_hands_on_what_its_steps_write_under_the_same_names(clone):
    work, _, _, head = clone
    wrote = {"split": _step(PLAN, work, platforms="linux/amd64")[2], "version": _auto(work, head)[2], "commit": _step(BUILT, work)[2]}
    for step, out in wrote.items():
        assert set(re.findall(rf"steps\.{step}\.outputs\.(\w+)", TEXT)) == set(out)
    handed = {name: f"${{{{ steps.{step}.outputs.{name} }}}}" for step in ("split", "version") for name in wrote[step]}
    # Of the metadata step of `plan`, a build takes `labels` alone.
    assert WORKFLOW["jobs"]["plan"]["outputs"] == {**handed, "labels": "${{ steps.labels.outputs.labels }}"}


def _kinds(rules):
    """The rules without their switch, the release version written as <version>."""
    return [re.sub(r"value=\$\{+[^}]*\}+", "value=<version>", rule.partition(",enable=")[0]) for rule in rules]


# A minor rule names a tag only where the version rule before it names one, so it never sets the label.
def test_the_version_label_takes_the_rules_of_decide_but_the_minor_ones_in_its_order():
    decided = _kinds(re.findall(r'echo "(type=[^"]+)"', DECIDE["run"]))
    assert _kinds(LABELS["with"]["tags"].splitlines()) == [rule for rule in decided if "{{major}}.{{minor}}" not in rule]


@pytest.mark.parametrize("known,rules", [
    pytest.param({}, [*OF_RUN[:3], SHA_TAG], id="the run"),
    pytest.param({"inputs.latest": "true"}, [*OF_RUN[:3], SHA_TAG, LATEST], id="the run, latest true"),
    pytest.param({"steps.version.outputs.version": "1.2.3"}, [*OF_RUN[:3], SHA_TAG, RELEASED[0]], id="the run, a release"),
    pytest.param({"inputs.ref": COMMIT}, [LATEST], id="ref"),
    pytest.param({"inputs.ref": COMMIT, "inputs.latest": "false", "steps.version.outputs.version": "1.2.3"}, [LATEST, RELEASED[0]], id="ref, latest false, a release"),
])
def test_the_labels_name_the_commit_of_the_checkout_and_take_the_rules_of_the_run_only_with_no_ref(known, rules):
    built = COMMIT[::-1]
    asked = {name: _worked(value, {**known, "steps.commit.outputs.built": built, "github.sha": "f" * 40}) for name, value in LABELS["with"].items()}
    on = [rule.removesuffix(",enable=true") for rule in asked["tags"].splitlines() if not rule.endswith(",enable=false")]
    assert (on, asked["labels"]) == (rules, f"org.opencontainers.image.revision={built}")
