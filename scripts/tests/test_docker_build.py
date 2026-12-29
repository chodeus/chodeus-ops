"""docker-build.yml: steps of its jobs run in bash with the environment the workflow gives them, and checks of how its jobs are wired."""
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from test_release_line import GIT_ENV, A, B, C, _act, _answer, _commit, _git, _written
from test_release_line_guard import GUARD, IMAGE, _built_from

TEXT = (Path(__file__).resolve().parents[2] / ".github/workflows/docker-build.yml").read_text()
WORKFLOW = yaml.safe_load(TEXT)
# PyYAML reads the key `on` as True.
INPUTS = WORKFLOW[True]["workflow_call"]["inputs"]
PLAN, BUILT, VERSION, LABELS = (next(step for step in WORKFLOW["jobs"]["plan"]["steps"] if step.get("id") == name) for name in ("split", "commit", "version", "labels"))
SCAN, PUBLISH, ASSEMBLE = ({step.get("id") or step["name"]: step for step in WORKFLOW["jobs"][job]["steps"]} for job in ("scan", "publish", "assemble"))
PULL, SAVE, TEST, DECIDE, WRITE = SCAN["pull"], SCAN["save"], SCAN["test"], PUBLISH["decide"], PUBLISH["publish"]
# The image in a job's own registry.
SCANNED = WORKFLOW["env"]["SCANNED"]
RUNNER = {"GITHUB_REPOSITORY": "Chodeus/Example", "GITHUB_REPOSITORY_OWNER": "Chodeus"}
# The hash in a leg's id, which every caller's cache scope and scan category carry.
SUM = hashlib.sha256(b"Example\0\0").hexdigest()[:8]
COMMIT = "0123456789abcdef0123456789abcdef01234567"
TAG = "ghcr.io/chodeus/example:main"
# The index that BuildKit pushes for one platform: the image (B), then its attestations (C), which name the image.
INDEX = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [
    {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": B[1:], "size": 1783, "platform": {"architecture": "arm64", "os": "linux"}},
    {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": C[1:], "size": 566, "platform": {"architecture": "unknown", "os": "unknown"},
     "annotations": {"vnd.docker.reference.digest": B[1:], "vnd.docker.reference.type": "attestation-manifest"}},
]}
# What `plan` hands a build beside the version: labels, which the action never leaves empty.
HANDED = {"LABELS": f"org.opencontainers.image.revision={COMMIT}"}
OF_RUN = ["type=ref,event=branch", "type=ref,event=pr", "type=semver,pattern={{version}}", "type=semver,pattern={{major}}.{{minor}}"]
SHA_TAG, LATEST, ON_DEFAULT = "type=sha,prefix=sha-,format=short", "type=raw,value=latest", "type=raw,value=latest,enable={{is_default_branch}}"
# What `default_branch_tag` nightly puts in place of the branch's own rule, at that rule's priority in the action.
NIGHTLY = "type=raw,value=nightly,priority=600"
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
# A docker that writes each call down. `cp` gives a storage that names its container and keeps what it is given. It reads only
# the references in `docker.held`, gives `docker.index` as the raw form of any, drops its first `docker.drops` writes, and pulls nothing once `docker.no-pull` is there.
FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$TOOLS/docker.calls"
case "$*" in
  "cp - "*) cat >> "$TOOLS/docker.loaded" ;;
  "cp "*" -") echo "the storage of ${2%%:*}" ;;
  "buildx imagetools inspect --raw "*) cat "$TOOLS/docker.index" ;;
  "buildx imagetools inspect "*) grep -qxF "$4" "$TOOLS/docker.held" || { echo "ERROR: $4: not found" >&2; exit 1; } ;;
  "buildx imagetools create "*)
    echo create >> "$TOOLS/docker.creates"
    [ "$(wc -l < "$TOOLS/docker.creates")" -gt "$(cat "$TOOLS/docker.drops")" ] || { echo "ERROR: connection reset by peer" >&2; exit 1; } ;;
  "pull "*) [ ! -e "$TOOLS/docker.no-pull" ] || { echo "Error response from daemon: manifest unknown" >&2; exit 1; } ;;
esac
"""
# The run that release_version 'auto' reads a release for: a push to the default branch.
PUSH = {"EVENT": "push", "DEFAULT_BRANCH": "main"}


def _step(step, cwd, context=None, **inputs):
    """The step's exit code, what it printed and its outputs: `env:` filled from `inputs` or their defaults, a plain value kept, any other from `context`."""
    context = context or {}
    assert set(inputs) <= set(INPUTS) and set(context) <= set(step.get("env", {}))
    known = {**{f"inputs.{name}": str(inputs.get(name, spec.get("default", ""))) for name, spec in INPUTS.items()},
             "github.ref": context.get("REF", ""), "github.event.repository.default_branch": "main"}
    env = {name: _worked(value, known) for name, value in WORKFLOW["env"].items()}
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
        code = re.sub(r"'[^']*'|[a-z_]+(?:\.[A-Za-z_-]+)+", lambda part: part[0] if part[0][0] == "'" else repr(known.get(part[0], "")), found[1])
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
    assert code or len(rules) == len(OF_RUN + [SHA_TAG, LATEST] + RELEASED) + bool(inputs.get("latest_alias"))
    return code, said, [rule.removesuffix(",enable=true") for rule in rules if not rule.endswith(",enable=false")], out


def test_plan_keeps_the_ids_of_a_build_of_the_branch(tmp_path):
    code, _, out = _step(PLAN, tmp_path, platforms="linux/amd64")
    assert code == 0
    assert [leg["id"] for leg in json.loads(out["list"])] == [f"example-final-{SUM}-linux-amd64"]
    assert out["image"] == "ghcr.io/chodeus/example"


def test_plan_gives_a_build_with_ref_ids_of_its_own(tmp_path):
    code, _, out = _step(PLAN, tmp_path, platforms="linux/amd64", ref=COMMIT)
    assert code == 0
    assert [leg["id"] for leg in json.loads(out["list"])] == [f"example-final-{SUM}-ref-linux-amd64"]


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
    assert [_worked(step["with"]["flavor"], {"inputs.tag_suffix": suffix}) for step in (LABELS, PUBLISH["meta"])] == [flavor, flavor]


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


@pytest.mark.parametrize("named", [{}, {"default_branch_tag": "nightly", "latest_alias": "main"}], ids=["own name", "named"])
@pytest.mark.parametrize("latest", ["auto", "true"])
def test_a_build_of_a_commit_the_branch_has_moved_past_keeps_its_sha_tag_alone(clone, latest, named):
    work, _, passed, head = clone
    said = f"::warning::main has moved on to {head[:7]}, so this build of {passed[:7]} skips its branch tag and latest."
    assert _decide(work, passed, {"SHA": passed}, latest=latest, **named) == (0, said, [SHA_TAG], {"tagged": "true"})


def test_a_build_of_the_default_branch_takes_its_given_tag_in_place_of_the_branchs_name(clone):
    work, _, _, head = clone
    got = _decide(work, head, {"SHA": head}, latest="false", default_branch_tag="nightly")
    assert got == (0, "", [NIGHTLY, *OF_RUN[1:], SHA_TAG], {"tagged": "true"})


@pytest.mark.parametrize("ref", ["refs/heads/work", "refs/pull/7/merge", "refs/tags/v1.2.3"])
def test_a_run_of_any_other_ref_does_not_take_the_tag_of_the_default_branch(clone, ref):
    work, _, _, head = clone
    _git(work.parent / "origin", "branch", "work", head)
    got = _decide(work, head, {"REF": ref, "SHA": head}, latest="false", default_branch_tag="nightly")
    assert got == (0, "", [*OF_RUN, SHA_TAG], {"tagged": "true"})


@pytest.mark.parametrize("guard,rules", [("true", [LATEST, "type=raw,value=main"]), ("false", [])])
def test_the_alias_of_latest_goes_where_the_guard_lets_latest_go(clone, guard, rules):
    work, release, run, _ = clone
    got = _decide(work, release, {"SHA": run, "GUARD": guard}, ref=release, release_version="1.2.3", latest_alias="main", default_branch_tag="nightly")
    assert got == (0, "", [*rules, *RELEASED], {"tagged": "true"})


@pytest.mark.parametrize("given", ["latest", "main,enable=true", "-main", "ma in", "main\n"])
@pytest.mark.parametrize("name", ["default_branch_tag", "latest_alias"])
def test_plan_refuses_a_second_name_that_is_no_tag_or_is_latest(tmp_path, name, given):
    said = f"::error::default_branch_tag and latest_alias each take a tag name, and not latest: got '{given}'."
    assert _step(PLAN, tmp_path, platforms="linux/amd64", **{name: given}) == (1, said, {})


def test_plan_takes_a_second_name_for_the_branch_and_for_latest(tmp_path):
    assert _step(PLAN, tmp_path, platforms="linux/amd64", default_branch_tag="nightly", latest_alias="main_2.0-x")[0] == 0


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
    assert given == [("plan", "${{ inputs.ref }}"), ("scan", "${{ inputs.ref }}"), ("publish", "${{ inputs.ref }}")]


def test_the_publish_job_reads_the_outputs_that_the_step_gives(clone):
    work, _, _, head = clone
    _git(work, "checkout", "-q", head)
    _, _, out = _step(DECIDE, work, {**HANDED, "REF": "refs/heads/main", "SHA": head})
    assert set(re.findall(r"steps\.decide\.outputs\.(\w+)", TEXT)) == set(out)


def test_the_jobs_take_the_version_and_the_labels_from_plan():
    # The input itself can be the word 'auto', which names no version: the step only holds the version of `plan` against it.
    handed = {"RELEASE_VERSION": "${{ needs.plan.outputs.version }}", "ASKED_VERSION": "${{ inputs.release_version }}", "LABELS": "${{ needs.plan.outputs.labels }}"}
    assert {name: DECIDE["env"][name] for name in handed} == handed
    assert SCAN["build"]["with"]["labels"] == "${{ needs.plan.outputs.labels }}"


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
    decided = _kinds(re.findall(r'^ *echo "((?:type=|\$\{BRANCH_RULE\})[^"]+)"', DECIDE["run"], re.M))
    asked = LABELS["with"]["tags"].replace("${{ env.BRANCH_RULE }}", "${BRANCH_RULE}")
    assert _kinds(asked.splitlines()) == [rule for rule in decided if "{{major}}.{{minor}}" not in rule]


@pytest.mark.parametrize("known,rules", [
    pytest.param({}, [*OF_RUN[:3], SHA_TAG], id="the run"),
    pytest.param({"inputs.default_branch_tag": "nightly", "github.ref": "refs/heads/main"}, [NIGHTLY, *OF_RUN[1:3], SHA_TAG], id="the run, a tag for the default branch"),
    pytest.param({"inputs.latest": "true"}, [*OF_RUN[:3], SHA_TAG, LATEST], id="the run, latest true"),
    pytest.param({"steps.version.outputs.version": "1.2.3"}, [*OF_RUN[:3], SHA_TAG, RELEASED[0]], id="the run, a release"),
    pytest.param({"inputs.ref": COMMIT}, [LATEST], id="ref"),
    pytest.param({"inputs.ref": COMMIT, "inputs.latest": "false", "steps.version.outputs.version": "1.2.3"}, [LATEST, RELEASED[0]], id="ref, latest false, a release"),
])
def test_the_labels_name_the_commit_of_the_checkout_and_take_the_rules_of_the_run_only_with_no_ref(known, rules):
    built = COMMIT[::-1]
    branch = _worked(WORKFLOW["env"]["BRANCH_RULE"], {"github.event.repository.default_branch": "main", **known})
    asked = {name: _worked(value, {**known, "env.BRANCH_RULE": branch, "steps.commit.outputs.built": built, "github.sha": "f" * 40}) for name, value in LABELS["with"].items()}
    on = [rule.removesuffix(",enable=true") for rule in asked["tags"].splitlines() if not rule.endswith(",enable=false")]
    assert (on, asked["labels"]) == (rules, f"org.opencontainers.image.revision={built}")


@pytest.fixture
def docker(flaky):
    """Puts the stand-in docker in front too, with nothing held and no write dropped; returns the folder of its files."""
    (flaky / "docker").write_text(FAKE_DOCKER)
    (flaky / "docker").chmod(0o755)
    for name, text in (("docker.calls", ""), ("docker.loaded", ""), ("docker.creates", ""), ("docker.held", ""), ("docker.drops", "0")):
        (flaky / name).write_text(text)
    _asked(flaky, 0)
    return flaky


def _pull(docker, cwd, manifests=INDEX["manifests"]):
    """`Pull the image that was built` for a build that gave A, whose index holds `manifests`: its code, what it printed after the index, its docker calls after its read of the index."""
    logged = json.dumps({**INDEX, "manifests": manifests}, indent=2)
    (docker / "docker.index").write_text(logged)
    code, said, out = _step(PULL, cwd, {"DIGEST": A[1:], "PLATFORM": "linux/arm64", "IMAGE": "chodeus-scan:abc"})
    read, *calls = (docker / "docker.calls").read_text().splitlines()
    # The leg reads the index of its build once, and its log shows that index.
    assert (out, read, said[:len(logged)]) == ({}, f"buildx imagetools inspect --raw {SCANNED}{A}", logged)
    return code, said[len(logged):].strip(), calls


def test_a_leg_pulls_and_names_the_image_of_its_platform_in_the_build(docker, tmp_path):
    assert _pull(docker, tmp_path) == (0, "", [f"pull --quiet --platform linux/arm64 {SCANNED}{B}", f"tag {SCANNED}{B} chodeus-scan:abc"])


def test_a_pull_that_fails_stops_the_leg_before_it_names_an_image(docker, tmp_path):
    (docker / "docker.no-pull").write_text("")
    assert _pull(docker, tmp_path) == (1, "", [f"pull --quiet --platform linux/arm64 {SCANNED}{B}"])


def test_a_build_that_holds_no_image_stops_the_leg_before_it_pulls(docker, tmp_path):
    code, said, calls = _pull(docker, tmp_path, INDEX["manifests"][1:])
    assert code and (said, calls) == ("", [])


def _write(docker, cwd, digests, tags=(TAG,), held=None, legs=None):
    """Each leg saves its registry for a build that gave one of `digests`, then `Write the images that were scanned` runs on those files: its code, words, docker calls."""
    for leg, digest in enumerate(digests):
        saved = {"REGISTRY": f"leg-{leg}", "TO": str(cwd / "scanned"), "LEG": f"my.app-linux-arch{leg}", "DIGEST": digest}
        assert _step(SAVE, cwd, saved) == (0, "", {})
    (docker / "docker.calls").write_text("")
    # The registry holds the tags that the step writes, for its last read.
    (docker / "docker.held").write_text("\n".join(tags if held is None else held) + "\n")
    context = {"REGISTRY": "registry-id", "FROM": str(cwd / "scanned"), "LEGS": json.dumps([{}] * (legs or len(digests))), "TAGS": "\n".join(tags)}
    code, said, out = _step(WRITE, cwd, context)
    assert out == {}
    return code, said, (docker / "docker.calls").read_text().splitlines()


def test_the_images_are_written_under_the_tags_by_the_digests_in_the_names_of_the_legs_files(docker, tmp_path):
    tags = [TAG, "ghcr.io/chodeus/example:sha-0123456"]
    create = f"buildx imagetools create --tag {tags[0]} --tag {tags[1]} {SCANNED}{A} {SCANNED}{B}"
    calls = ["cp - registry-id:/var/lib/registry"] * 2 + [create, f"buildx imagetools inspect {tags[0]}"]
    assert _write(docker, tmp_path, [A[1:], B[1:]], tags) == (0, "", calls)
    # Each leg's storage went into the registry of the job, and its file is gone.
    assert ((docker / "docker.loaded").read_text(), list((tmp_path / "scanned").iterdir())) == ("the storage of leg-0\nthe storage of leg-1\n", [])


@pytest.mark.parametrize("digests,tags,said", [
    ([A[1:]], [TAG], "Platforms scanned: 2. Files of their images found: 1. Nothing is written. The files are kept for one day: run all jobs again."),
    ([], [TAG], "Platforms scanned: 2. Files of their images found: 0. Nothing is written. The files are kept for one day: run all jobs again."),
    ([A[1:], B[1:], C[1:]], [TAG], "Platforms scanned: 2. Files of their images found: 3. Nothing is written. The files are kept for one day: run all jobs again."),
    ([A[1:], B[1:]], [], "This build takes a tag and was given none, so nothing is written. A release_version that is not semver gives no tag."),
], ids=["a leg whose file is not there", "no file at all", "a file too many", "no tag"])
def test_a_build_that_is_not_whole_stops_the_write(docker, tmp_path, digests, tags, said):
    code, last, calls = _write(docker, tmp_path, digests, tags, legs=2)
    assert (code, last) == (1, f"::error::{said}")
    assert not [call for call in calls if " create " in call]


@pytest.mark.parametrize("drops,code,sleeps", [(0, 0, []), (2, 0, ["10", "10"]), (3, 1, ["10", "10"])])
def test_the_write_is_tried_three_times_before_the_job_stops(docker, tmp_path, drops, code, sleeps):
    (docker / "docker.drops").write_text(str(drops))
    failed = "::error::The images were not written in three tries, so the tags of this build may be incomplete. Run the job again."
    assert _write(docker, tmp_path, [A[1:]])[:2] == (code, failed if code else "")
    # A write that passed is read back within a minute.
    assert ((docker / "sleeps").read_text().split(), (docker / "limits").read_text().split()) == (sleeps, ["900"] * min(drops + 1, 3) + ["60"] * (not code))


def test_an_image_that_cannot_be_read_back_was_still_written(docker, tmp_path):
    assert _write(docker, tmp_path, [A[1:]], held=[])[:2] == (0, f"::warning::Could not read {TAG} back. It was written.")


def test_a_build_counts_as_pushed_only_when_its_write_ran_and_passed():
    pushed = WORKFLOW["jobs"]["publish"]["outputs"]["pushed"]
    assert [_worked(pushed, {"steps.publish.outcome": outcome}) for outcome in ("success", "failure", "skipped")] == ["true", "false", "false"]
    # A build that `Decide the tags` leaves with no tag computes none and skips the write.
    assert (PUBLISH["meta"]["if"], WRITE["if"]) == ("${{ steps.decide.outputs.tagged == 'true' }}",) * 2


def test_a_run_that_pushes_nothing_assembles_the_images_with_the_script_of_publish_and_no_token(docker, tmp_path):
    publish, assemble = WORKFLOW["jobs"]["publish"], WORKFLOW["jobs"]["assemble"]
    assert (publish["if"], assemble["if"], assemble["permissions"]) == ("${{ inputs.push }}", "${{ !inputs.push }}", {})
    put = ASSEMBLE["Assemble the images that were scanned"]
    assert (assemble["steps"][0], put["run"]) == (publish["steps"][0], WRITE["run"])
    assert put["env"] == {**WRITE["env"], "TAGS": "${{ env.SCANNED }}:assembled"}
    assert _write(docker, tmp_path, [A[1:]], [f"{SCANNED}:assembled"])[2][1] == f"buildx imagetools create --tag {SCANNED}:assembled {SCANNED}{A}"


def test_publish_takes_the_files_of_the_legs_of_its_own_invocation_only(tmp_path):
    upload, download = SCAN["Upload the leg's registry"]["with"], PUBLISH["Download the legs' registries"]["with"]
    # Two invocations that plan the same ids, as two in one run can.
    calls = [_step(PLAN, tmp_path, platforms="linux/amd64")[2]["call"] for _ in range(2)]
    assert len(set(calls)) == 2 and all(re.fullmatch("[0-9a-f]{16}", call) for call in calls)
    # The artifacts of the first and the eighth leg of each, and what the pattern of each takes of them.
    names = {(leg, call): _worked(upload["name"], {"strategy.job-index": leg, "needs.plan.outputs.call": call}) for leg in "07" for call in calls}
    taken = {call: [pair for pair, name in names.items() if fnmatch.fnmatchcase(name, _worked(download["pattern"], {"needs.plan.outputs.call": call}))] for call in calls}
    assert taken == {call: [("0", call), ("7", call)] for call in calls}
    # A leg that is run again replaces its artifact, a leg with no file stops, and the artifact is kept for the day that the words name.
    assert {name: upload[name] for name in ("overwrite", "if-no-files-found", "retention-days")} == {"overwrite": True, "if-no-files-found": "error", "retention-days": 1}
    assert "for one day" in INPUTS["push"]["description"] and "kept for one day" in WRITE["run"]
    # The folder that a leg saves in is the one that it uploads, and the write reads the folder that the files are downloaded into.
    assert (upload["path"], download["path"]) == (SAVE["env"]["TO"], WRITE["env"]["FROM"])


def test_a_leg_uploads_its_registry_only_when_its_scans_passed_and_before_the_callers_script_runs():
    steps = list(SCAN)
    assert steps.index("Trivy scan (gate)") < steps.index("save") < steps.index("Upload the leg's registry") < steps.index("test")
    assert not [name for name in ("save", "Upload the leg's registry") if "if" in SCAN[name]]
    # No job after the legs builds.
    used = [step.get("uses", "").partition("@")[0] for job in (PUBLISH, ASSEMBLE) for step in job.values()]
    assert not [action for action in used if action in ("docker/build-push-action", "docker/setup-buildx-action", "docker/setup-qemu-action")]


def test_a_leg_scans_starts_tests_and_saves_the_image_of_the_digest_that_its_build_gave():
    assert SCAN["build"]["uses"].partition("@")[0] == "docker/build-push-action"
    assert (PULL["env"]["DIGEST"], SAVE["env"]["DIGEST"]) == ("${{ steps.build.outputs.digest }}",) * 2
    built = {"outputs": "type=image,name=${{ env.SCANNED }},push-by-digest=true,name-canonical=true,push=true", "provenance": True, "sbom": "${{ inputs.push }}"}
    assert {name: SCAN["build"]["with"][name] for name in built} == built
    scans = [step["with"]["image-ref"] for step in SCAN.values() if step.get("uses", "").startswith("aquasecurity/trivy-action@")]
    assert [*scans, SCAN["Smoke test (HEALTHCHECK)"]["env"]["IMAGE"], TEST["env"]["IMAGE"]] == [PULL["env"]["IMAGE"]] * 4


def test_each_job_runs_the_same_registry_at_the_port_of_the_scanned_image():
    scan, publish, assemble = (WORKFLOW["jobs"][job]["services"]["registry"] for job in ("scan", "publish", "assemble"))
    port = SCANNED.partition("/")[0].partition(":")[2]
    assert scan == publish == assemble and scan["ports"] == [f"{port}:5000"]
    # The two inputs whose code can meet that port name it in their descriptions.
    assert not [name for name in ("dockerfile_path", "test_script") if f"port {port}" not in INPUTS[name]["description"]]
