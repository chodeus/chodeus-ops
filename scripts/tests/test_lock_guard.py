"""The lock guard's step, run in bash on temporary git repositories with a stand-in `npm`; its pauses, run in process."""
import json
import os
import re
import runpy
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from test_release_line import GIT_ENV, _git

ACTION = Path(__file__).resolve().parents[2] / ".github/actions/lock-guard"
SPEC = yaml.safe_load((ACTION / "action.yml").read_text())
STEP = SPEC["runs"]["steps"][0]
LOCK = "package-lock.json"
# When the refresh wrote its lock, and two publish times: one its 3-day limit takes out, one it lets through.
WRITTEN = datetime(2031, 5, 12, 4, 0, tzinfo=timezone.utc)
YOUNG, OLD = WRITTEN - timedelta(days=2), WRITTEN - timedelta(days=30)
# Answers `npm view <name> time versions --json` from the files a test wrote and records the name; any other call exits with 64.
NPM = """#!/usr/bin/env bash
answer="$ANSWERS/npm/${2//\\//%}"
if [ "$#" -ne 5 ] || [ "$1 $3 $4 $5" != "view time versions --json" ] || [ ! -f "$answer.code" ]; then
  echo "unexpected npm call: $*" >&2
  exit 64
fi
echo "$2" >> "$ANSWERS/npm.calls"
cat "$answer.out"
cat "$answer.err" >&2
exit "$(cat "$answer.code")"
"""
# What `npm view --json` prints for a package the registry does not have, and for a registry that does not answer.
UNKNOWN = json.dumps({"error": {"code": "E404", "summary": "Not Found - GET https://registry.example.invalid/left - Not found",
                                "detail": "The requested resource 'left@*' could not be found or you do not have permission to access it."}}, indent=2)
DOWN = json.dumps({"error": {"code": "ECONNREFUSED", "detail": "This is a problem related to network connectivity.",
                             "summary": "FetchError: request to https://registry.example.invalid/left failed, reason: connect ECONNREFUSED"}}, indent=2)
STOPPED = ("::error::This pull request lowers {} package version(s) that were too young when its lock was written. Do not merge it: "
           "run the refresh again when each is {} days old. If the older version is wanted, pin it in package.json: "
           "a lock is not judged when the package.json beside it changes too.")


def _lock(held):
    """A lock file as npm 7 and later write it: `held` maps a path under node_modules to a version or to a whole entry. Text stays as it is."""
    if isinstance(held, str):
        return held
    packages = {"": {"name": "example", "version": "1.0.0", "dependencies": {"left": "^1.0.0"}}}
    for path, entry in held.items():
        packages[f"node_modules/{path}"] = entry if isinstance(entry, dict) else {
            "version": entry, "resolved": f"https://registry.example.invalid/{path}/-/{entry}.tgz", "integrity": "sha512-synthetic"}
    return json.dumps({"name": "example", "version": "1.0.0", "lockfileVersion": 3, "requires": True, "packages": packages}, indent=2) + "\n"


def _commit_at(origin, when, committed=None):
    _git(origin, "add", "-A")
    subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=origin, check=True,
                   env={**os.environ, **GIT_ENV, "GIT_AUTHOR_DATE": when.isoformat(), "GIT_COMMITTER_DATE": (committed or when).isoformat()})


def _pull(tmp_path, locks, also=(), rebased=None, later=None, relocked=None):
    """An origin whose `pull` branch is the merge commit GitHub makes of a pull request that moves each lock from its first text to its second."""
    # A text of None: no such file. Each `also` file changes in the same commit, which is written at WRITTEN and committed again at
    # `rebased`. `later` adds a commit at that time: it touches no lock, or writes the `relocked` ones.
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    for side, when in ((0, OLD), (1, WRITTEN)):
        for path, texts in locks.items():
            (origin / path).parent.mkdir(parents=True, exist_ok=True)
            (origin / path).with_name("package.json").touch()
            if texts[side] is None:
                (origin / path).unlink(missing_ok=True)
            else:
                (origin / path).write_text(_lock(texts[side]))
        for path in also:
            (origin / path).write_text(f'{{"name": "example", "version": "1.0.{side}"}}\n')
        _commit_at(origin, when, rebased if side else None)
        if not side:
            _git(origin, "checkout", "-q", "-b", "refresh")
    if later:
        (origin / "notes.md").write_text("later\n")
        for path, held in (relocked or {}).items():
            (origin / path).write_text(_lock(held))
        _commit_at(origin, later)
    _git(origin, "checkout", "-q", "-b", "pull", "main")
    _git(origin, "merge", "-q", "--no-ff", "-m", "Merge refresh into main", "refresh")


def _refresh(tmp_path, before, after, **more):
    _pull(tmp_path, {LOCK: (before, after)}, **more)


def _published(tmp_path, name, times=None, out=None, err="", code=0, gone=(), npm=11):
    """What `npm` answers for one package: the dates of `times` and those versions but the `gone` ones, or `out` and `err` with a code."""
    # npm 12 prints that map in a list of one.
    stamps = {version: when.strftime("%Y-%m-%dT%H:%M:%S.000Z") for version, when in {"created": OLD, "modified": YOUNG, **(times or {})}.items()}
    known = {"time": stamps, "versions": [version for version in times or {} if version not in gone]}
    (tmp_path / "npm").mkdir(exist_ok=True)
    (tmp_path / "npm" / f"{name.replace('/', '%')}.out").write_text(json.dumps(known if npm < 12 else [known], indent=2) if out is None else out)
    (tmp_path / "npm" / f"{name.replace('/', '%')}.err").write_text(err)
    (tmp_path / "npm" / f"{name.replace('/', '%')}.code").write_text(str(code))


def _calls(tmp_path):
    return (tmp_path / "npm.calls").read_text().split() if (tmp_path / "npm.calls").exists() else []


def _stage(tmp_path, *fetch_options, at="origin/pull", event="pull_request", **inputs):
    """The checkout actions/checkout makes of the origin at `at`, and the environment the step gets."""
    assert set(inputs) <= set(SPEC["inputs"])
    work, out, tools = tmp_path / "work", tmp_path / "output", tmp_path / "bin"
    tools.mkdir()
    (tools / "npm").write_text(NPM)
    (tools / "npm").chmod(0o755)
    (tmp_path / "npm").mkdir(exist_ok=True)
    _git(tmp_path, "init", "-q", str(work))
    _git(work, "remote", "add", "origin", (tmp_path / "origin").as_uri())
    _git(work, "fetch", "-q", *fetch_options, "origin", "+refs/heads/*:refs/remotes/origin/*")
    _git(work, "checkout", "-q", "--detach", at)
    known = {f"inputs.{name}": inputs.get(name, one["default"]) for name, one in SPEC["inputs"].items()}
    step_env = {key: known[re.fullmatch(r"\$\{\{ (.+) \}\}", value)[1]] for key, value in STEP["env"].items()}
    out.touch()
    return work, {**os.environ, **GIT_ENV, **step_env, "GITHUB_EVENT_NAME": event, "GITHUB_ACTION_PATH": str(ACTION),
                  "GITHUB_OUTPUT": str(out), "ANSWERS": str(tmp_path), "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}


def _act(tmp_path, *fetch_options, **options):
    """Run the step as its action does."""
    work, env = _stage(tmp_path, *fetch_options, **options)
    return subprocess.run(["bash", "-c", STEP["run"]], cwd=work, capture_output=True, text=True, check=False, env=env)


def _act_without_waiting(tmp_path, monkeypatch, capsys):
    """Run the step's script in process with its pauses only recorded; return its exit code, messages and pauses."""
    work, env = _stage(tmp_path)
    script = ACTION / re.fullmatch(r'python3 "\$GITHUB_ACTION_PATH/(.+)"', STEP["run"])[1]
    sleep, pauses = time.sleep, []
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(work)
    # The script puts its neighbour's folder on the path.
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(time, "sleep", lambda seconds: pauses.append(seconds) if seconds >= 1 else sleep(seconds))
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(str(script), run_name="__main__")
    return stop.value.code, capsys.readouterr().out.splitlines(), pauses


@pytest.mark.parametrize("npm", [11, 12])
def test_a_refresh_that_lowers_a_version_under_three_days_old_fails(tmp_path, npm):
    _refresh(tmp_path, {"left": "1.2.3", "right": "4.0.0"}, {"left": "1.2.2", "right": "4.1.0"})
    _published(tmp_path, "left", {"1.2.2": OLD, "1.2.3": YOUNG}, npm=npm)
    run = _act(tmp_path)
    assert (run.returncode, run.stdout.splitlines()) == (1, [
        "::error::package-lock.json: left 1.2.3 -> 1.2.2. 1.2.3 was published on 2031-05-10 04:00 UTC, less than 3 days and one hour before "
        "this lock was written (2031-05-12 04:00 UTC): a refresh that waits 3 days for a release can take it out. "
        "It is 3 days old at 2031-05-13 04:00 UTC.",
        STOPPED.format(1, 3)])
    assert _calls(tmp_path) == ["left"]


@pytest.mark.parametrize("npm", [11, 12])
def test_a_lowered_version_that_was_old_enough_passes(tmp_path, npm):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"})
    _published(tmp_path, "left", {"1.2.3": OLD}, npm=npm)
    run = _act(tmp_path)
    assert (run.returncode, run.stdout, _calls(tmp_path)) == (0, "", ["left"])


@pytest.mark.parametrize("before,after", [
    pytest.param({"left": "1.2.3"}, {"left": "1.2.4"}, id="a raised version"),
    pytest.param({"left": "1.9.0"}, {"left": "2.0.0"}, id="it is raised to a newer line"),
    pytest.param({"left": "1.2.3", "outer/node_modules/left": "1.4.0"}, {"left": "1.4.0"}, id="a newer version of its line stays"),
    pytest.param({"left": "1.2.3", "outer/node_modules/left": "1.2.0"}, {"left": "1.4.0", "outer/node_modules/left": "1.2.0"},
                 id="it is raised in its place while an older copy stays elsewhere"),
    pytest.param({"left": "1.5.0", "outer/node_modules/left": "1.2.3"}, {"left": "1.2.3", "other/node_modules/left": "1.5.0"},
                 id="two versions trade places"),
    pytest.param({"left": "2.0.1", "outer/node_modules/left": "1.9.0"}, {"outer/node_modules/left": "1.9.0"},
                 id="its line is gone and an older line stays where it was"),
    pytest.param({"left": "0.3.1", "outer/node_modules/left": "0.2.9"}, {"outer/node_modules/left": "0.2.9"},
                 id="below 1.0.0 a minor is a line: it is gone and an older one stays where it was"),
    pytest.param({"left": "2.0.1", "outer/node_modules/left": "1.9.0"}, {"left": "1.9.0", "other/node_modules/left": "2.3.0"},
                 id="an older line takes its place while its own line is raised elsewhere"),
    pytest.param({"left": "1.2.3"}, {"right": "1.0.0"}, id="the package is gone"),
    pytest.param({"left": "2.0.0-rc.1"}, {"left": "2.0.0"}, id="a pre-release becomes its release"),
    pytest.param({"left": "1.9.0"}, {"left": "1.10.0"}, id="numbers are not compared as text"),
    pytest.param({"left": {"resolved": "packages/left", "link": True}}, {"left": "1.2.3"}, id="a link, which has no version, becomes a package"),
])
def test_a_change_that_lowers_no_version_passes_and_asks_the_registry_nothing(tmp_path, before, after):
    _refresh(tmp_path, before, after)
    run = _act(tmp_path)
    assert (run.returncode, run.stdout, _calls(tmp_path)) == (0, "", [])


@pytest.mark.parametrize("before,after,lowers", [
    pytest.param({"left": "1.2.3", "outer/node_modules/left": "1.2.0"}, {"left": "1.2.0"}, "left 1.2.3 -> 1.2.0", id="to a copy it held already"),
    pytest.param({"left": "1.2.0", "outer/node_modules/left": "1.2.3"}, {"left": "1.2.0"}, "left 1.2.3 -> 1.2.0",
                 id="to an older copy that stays where it was"),
    pytest.param({"outer/node_modules/@scope/tool": "0.4.2"}, {"@scope/tool": "0.4.1"}, "@scope/tool 0.4.2 -> 0.4.1", id="a scoped package that moved"),
    pytest.param({"alias": {"name": "left", "version": "1.2.3"}}, {"alias": {"name": "left", "version": "1.2.2"}}, "left 1.2.3 -> 1.2.2",
                 id="a package installed under another name"),
    pytest.param({"left": "2.0.0-rc.1"}, {"left": "2.0.0-beta.3"}, "left 2.0.0-rc.1 -> 2.0.0-beta.3", id="a pre-release"),
    pytest.param({"left": "1.10.0"}, {"left": "1.9.0", "outer/node_modules/left": "1.8.0"}, "left 1.10.0 -> 1.9.0", id="to the newest of two older ones"),
    pytest.param({"left": "1.2.3", "outer/node_modules/left": "1.5.0"}, {"left": "1.2.2", "outer/node_modules/left": "1.5.0"}, "left 1.2.3 -> 1.2.2",
                 id="in its place, while a newer one of its line stays elsewhere"),
    pytest.param({"left": "1.2.3"}, {"left": "1.5.0", "outer/node_modules/left": "1.2.2"}, "left 1.2.3 -> 1.2.2",
                 id="in another place, while a newer one of its line takes its own"),
    pytest.param({"left": "1.2.3", "one/node_modules/left": "1.2.0"},
                 {"left": "1.5.0", "one/node_modules/left": "1.2.0", "two/node_modules/left": "1.2.0"}, "left 1.2.3 -> 1.2.0",
                 id="to a copy it held already, in one more place, while a newer one of its line takes its own"),
    pytest.param({"left": "2.0.1", "outer/node_modules/left": "1.9.0"}, {"left": "1.9.0"}, "left 2.0.1 -> 1.9.0", id="to an older line, in its place"),
    pytest.param({"left": "0.3.1"}, {"left": "0.2.9"}, "left 0.3.1 -> 0.2.9", id="below 1.0.0, to an older minor in its place"),
])
def test_each_way_a_lock_lowers_a_package_is_found(tmp_path, before, after, lowers):
    name, was = lowers.split()[:2]
    _refresh(tmp_path, before, after)
    _published(tmp_path, name, {was: YOUNG})
    run = _act(tmp_path)
    assert (run.returncode, run.stdout.splitlines()[1:]) == (1, [STOPPED.format(1, 3)])
    assert run.stdout.startswith(f"::error::package-lock.json: {lowers}. {was} was published on 2031-05-10 04:00 UTC, ")


def test_each_lock_is_judged_unless_its_own_package_json_changed(tmp_path):
    lowered = ({"left": "1.2.3"}, {"left": "1.2.2"})
    _pull(tmp_path, {LOCK: lowered, "app/package-lock.json": lowered, "tool/package-lock.json": lowered}, also=["package.json"])
    _published(tmp_path, "left", {"1.2.3": YOUNG})
    run = _act(tmp_path)
    assert run.returncode == 1
    assert [text.split(": left")[0] for text in run.stdout.splitlines()] == ["::error::app/package-lock.json", "::error::tool/package-lock.json",
                                                                             STOPPED.format(2, 3)]


def test_a_lock_the_pull_request_adds_or_deletes_is_not_judged(tmp_path):
    _pull(tmp_path, {"new/package-lock.json": (None, {"left": "1.2.2"}), "old/package-lock.json": ({"left": "1.2.3"}, None)})
    run = _act(tmp_path)
    assert (run.returncode, run.stdout, _calls(tmp_path)) == (0, "", [])


def test_the_lock_was_written_by_the_commit_that_changed_it_not_by_a_later_one(tmp_path):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"}, later=WRITTEN + timedelta(days=5))
    _published(tmp_path, "left", {"1.2.3": YOUNG})
    assert _act(tmp_path).stdout.splitlines()[1:] == [STOPPED.format(1, 3)]


@pytest.mark.parametrize("more", [
    pytest.param({"rebased": WRITTEN + timedelta(days=5)}, id="a rebase"),
    pytest.param({"later": WRITTEN + timedelta(days=5), "relocked": {LOCK: {"left": "1.2.2", "right": "4.1.0"}}}, id="a later change of the lock"),
])
def test_the_lock_does_not_look_newer_after(tmp_path, more):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"}, **more)
    _published(tmp_path, "left", {"1.2.3": YOUNG})
    assert _act(tmp_path).stdout.splitlines()[1:] == [STOPPED.format(1, 3)]


@pytest.mark.parametrize("kept,mains,code,said", [
    pytest.param("1.2.2", "1.2.3", 1, "::error::No commit of this pull request changed package-lock.json outside a merge, so the guard cannot "
                                      "tell when the lock was written. Take the file from the base branch, or change it in a commit of its own.\n",
                 id="an older one, which lowers a version: the guard cannot date it"),
    pytest.param("1.2.3", "1.2.2", 0, "", id="a newer one, which lowers nothing"),
])
def test_a_pull_request_whose_merge_of_main_kept_its_own_lock(tmp_path, kept, mains, code, said):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "package.json").touch()
    (origin / LOCK).write_text(_lock({"left": kept}))
    _commit_at(origin, OLD)
    _git(origin, "branch", "refresh")
    (origin / LOCK).write_text(_lock({"left": mains}))
    _commit_at(origin, WRITTEN - timedelta(days=1))
    _git(origin, "checkout", "-q", "refresh")
    _git(origin, "merge", "-q", "--no-commit", "-s", "ours", "main")
    _commit_at(origin, WRITTEN)
    _git(origin, "checkout", "-q", "-b", "pull", "main")
    _git(origin, "merge", "-q", "--no-ff", "-m", "Merge refresh into main", "refresh")
    _published(tmp_path, "left", {"1.2.3": YOUNG})
    run = _act(tmp_path)
    assert (run.returncode, run.stdout, _calls(tmp_path)) == (code, said, [])


@pytest.mark.parametrize("age,code", [
    pytest.param(timedelta(days=3, minutes=30), 1, id="half an hour past the limit: the refresh may have run that long before its commit"),
    pytest.param(timedelta(days=3, hours=2), 0, id="two hours past the limit"),
])
def test_the_limit_has_an_hour_of_slack_and_the_stop_names_it(tmp_path, age, code):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"})
    _published(tmp_path, "left", {"1.2.3": WRITTEN - age})
    run = _act(tmp_path)
    assert (run.returncode, run.stdout.split(": a refresh")[0]) == (code, code * (
        "::error::package-lock.json: left 1.2.3 -> 1.2.2. 1.2.3 was published on 2031-05-09 03:30 UTC, less than 3 days and one hour before "
        "this lock was written (2031-05-12 04:00 UTC)"))


def test_days_sets_the_age_a_version_needs(tmp_path):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"})
    _published(tmp_path, "left", {"1.2.3": WRITTEN - timedelta(days=5)})
    run = _act(tmp_path, days="7")
    assert (run.returncode, run.stdout.splitlines()) == (1, [
        "::error::package-lock.json: left 1.2.3 -> 1.2.2. 1.2.3 was published on 2031-05-07 04:00 UTC, less than 7 days and one hour before "
        "this lock was written (2031-05-12 04:00 UTC): a refresh that waits 7 days for a release can take it out. "
        "It is 7 days old at 2031-05-14 04:00 UTC.",
        STOPPED.format(1, 7)])


def test_days_that_is_no_number_fails(tmp_path):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.4"})
    run = _act(tmp_path, days="three")
    assert (run.returncode, run.stdout) == (1, "::error::`three` is not a number of days: `days` takes a whole number.\n")


@pytest.mark.parametrize("answer", [
    pytest.param({"out": UNKNOWN, "code": 1}, id="a package the registry does not have"),
    pytest.param({"times": {"1.2.2": OLD}}, id="no date for the version"),
    pytest.param({"out": json.dumps(["1.2.2", "1.2.3"])}, id="a list of versions with no dates"),
    pytest.param({"out": json.dumps(["1.2.2"])}, id="a list of one version with no dates"),
    pytest.param({"times": {"1.2.2": OLD}, "npm": 12}, id="no date for the version, from npm 12"),
    pytest.param({"out": json.dumps({"time": {"1.2.3": "soon"}, "versions": ["1.2.2", "1.2.3"]})}, id="a date that names no time"),
])
def test_a_version_the_registry_cannot_date_passes_with_a_warning(tmp_path, answer):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"})
    _published(tmp_path, "left", **answer)
    run = _act(tmp_path)
    assert (run.returncode, run.stdout) == (0, "::warning::package-lock.json: left 1.2.3 -> 1.2.2. The registry gives no date for 1.2.3, "
                                               "so the guard does not judge this one.\n")


@pytest.mark.parametrize("npm", [11, 12])
def test_a_version_the_registry_no_longer_has_passes_with_a_notice(tmp_path, npm):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"})
    _published(tmp_path, "left", {"1.2.2": OLD, "1.2.3": YOUNG}, gone=["1.2.3"], npm=npm)
    run = _act(tmp_path)
    assert (run.returncode, run.stdout) == (0, "::notice::package-lock.json: left 1.2.3 -> 1.2.2. The registry no longer has 1.2.3, "
                                               "so the guard does not judge this one.\n")


def test_an_answer_with_no_list_of_versions_is_judged_by_the_date(tmp_path):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"})
    _published(tmp_path, "left", out=json.dumps({"time": {"1.2.3": YOUNG.strftime("%Y-%m-%dT%H:%M:%S.000Z")}, "versions": "1.2.2"}))
    assert _act(tmp_path).stdout.splitlines()[1:] == [STOPPED.format(1, 3)]


@pytest.mark.parametrize("answer,reason", [
    pytest.param({"out": DOWN}, "FetchError: request to https://registry.example.invalid/left failed, reason: connect ECONNREFUSED",
                 id="the registry does not answer"),
    pytest.param({"err": "npm error synthetic\n"}, "npm error synthetic", id="npm stops with words of its own"),
    pytest.param({"out": "synthetic words\n"}, "synthetic words", id="npm stops with no error to read"),
])
def test_a_date_that_cannot_be_read_fails_after_three_tries(tmp_path, monkeypatch, capsys, answer, reason):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"})
    _published(tmp_path, "left", code=1, **{"out": "", **answer})
    code, said, pauses = _act_without_waiting(tmp_path, monkeypatch, capsys)
    stop = f"Could not read when left was published, so the guard cannot judge this pull request. Run the job again. ({reason})"
    assert (code, pauses, _calls(tmp_path)) == (1, [5, 15], ["left"] * 3)
    assert said == [f"::notice::{stop} (the next try is in 5 seconds)", f"::notice::{stop} (the next try is in 15 seconds)", f"::error::{stop}"]


@pytest.mark.parametrize("out,shown", [
    pytest.param(json.dumps({"left@1.2.3": {"time": {"1.2.3": "2031-05-10T04:00:00.000Z"}, "versions": ["1.2.3"]}}), None,
                 id="a map with no dates of its own"),
    pytest.param(json.dumps([{"time": {}, "versions": []}, {"time": {}, "versions": []}]), None, id="a list of two maps"),
    pytest.param(json.dumps("1.2.3"), None, id="one text"),
    pytest.param("synthetic words " * 20, ("synthetic words " * 20)[:200], id="words that are no JSON: the first 200 characters"),
    pytest.param("", "nothing", id="no answer at all"),
])
def test_an_answer_the_guard_does_not_know_fails_after_three_tries(tmp_path, monkeypatch, capsys, out, shown):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"})
    _published(tmp_path, "left", out=out + "\n")
    code, said, pauses = _act_without_waiting(tmp_path, monkeypatch, capsys)
    stop = f"npm gave an answer for left that the guard does not know, so it cannot judge this pull request. It printed: {shown or out}"
    assert (code, pauses, _calls(tmp_path)) == (1, [5, 15], ["left"] * 3)
    assert said == [f"::notice::{stop} (the next try is in 5 seconds)", f"::notice::{stop} (the next try is in 15 seconds)", f"::error::{stop}"]


@pytest.mark.parametrize("before,after", [
    pytest.param({"left": "1.2.3"}, '{"lockfileVersion": 1, "dependencies": {}}\n', id="the lock of the pull request"),
    pytest.param("[]\n", {"left": "1.2.3"}, id="the lock it replaces"),
])
def test_a_lock_the_guard_cannot_read_fails(tmp_path, before, after):
    _refresh(tmp_path, before, after)
    run = _act(tmp_path)
    assert (run.returncode, run.stdout) == (1, "::error::package-lock.json has no `packages` map, so the guard cannot read it: "
                                               "it reads the lock files of npm 7 and later.\n")


def test_a_shallow_checkout_fails(tmp_path):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.4"})
    run = _act(tmp_path, "--depth=1")
    assert (run.returncode, run.stdout) == (1, "::error::This checkout is shallow: give actions/checkout `fetch-depth: 0`.\n")


def test_a_checkout_of_the_pull_requests_own_commit_fails(tmp_path):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.4"})
    run = _act(tmp_path, at="origin/refresh")
    assert (run.returncode, run.stdout) == (1, "::error::HEAD is not the merge commit of a pull request: "
                                               "let actions/checkout take its default `ref`.\n")


def test_any_other_event_does_nothing(tmp_path):
    _refresh(tmp_path, {"left": "1.2.3"}, {"left": "1.2.2"})
    run = _act(tmp_path, "--depth=1", at="origin/refresh", event="push", days="three")
    assert (run.returncode, run.stdout, run.stderr, _calls(tmp_path)) == (0, "", "", [])


def test_the_default_age_is_the_one_the_shared_preset_gives_a_lock_file_refresh():
    preset = json.loads((ACTION.parents[2] / "default.json").read_text())
    assert f"{SPEC['inputs']['days']['default']} days" == preset["lockFileMaintenance"]["minimumReleaseAge"]
