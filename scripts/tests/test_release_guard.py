"""release-guard.yml: its step, run in bash with the stand-in gh of the PR publish tests, which answers through the step's own jq."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from test_docker_build import NO_LIMIT, NO_SLEEP
from test_plugin_pr_publish import OTHER, SHA, Stub

WORKFLOW = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/release-guard.yml").read_text())
JOB = WORKFLOW["jobs"]["guard"]
STEP = JOB["steps"][0]
# PyYAML reads the key `on` as True.
NIGHTLY = WORKFLOW[True]["workflow_call"]["inputs"]["work_branch"]["default"]
RELEASE = "release-please--branches--main"
COMPARE = "compare/main...nightly"
PROMOTED = "main holds every commit of nightly."
AHEAD = "nightly has 3 commit(s) that main lacks. Promote nightly before merging this."


def _pull(head, ref=RELEASE, repo="o/r"):
    """An open pull request as the list gives it; `repo` None is a fork that was deleted."""
    return {"number": 7, "head": {"sha": head, "ref": ref, "repo": repo and {"full_name": repo}}, "base": {"ref": "main"}}


def _status(head, state, text):
    """The stand-in's line for one status set on `head`."""
    return f"POST statuses/{head} context=release-guard state={state} description={text}"


@pytest.fixture
def gh(tmp_path):
    """The stand-in gh, with the sleep that does not wait and the timeout that sets no limit in front of the real ones."""
    stub = Stub(tmp_path)
    for name, text in (("sleep", NO_SLEEP), ("timeout", NO_LIMIT)):
        (stub.bin / name).write_text(text)
        (stub.bin / name).chmod(0o755)
    return stub


def _guard(gh, work=NIGHTLY):
    """The step in the repository `o/r`, whose default branch is `main`: its code, what it printed, the statuses it set."""
    given = {"${{ github.token }}": "a-token", "${{ github.event.repository.default_branch }}": "main", "${{ inputs.work_branch }}": work}
    env = {**os.environ, **{name: given[value] for name, value in STEP["env"].items()}, "GITHUB_REPOSITORY": "o/r",
           "GH_STATE": str(gh.dir), "TOOLS": str(gh.dir), "PATH": f"{gh.bin}{os.pathsep}{os.environ['PATH']}"}
    done = subprocess.run(["bash", "-c", STEP["run"]], env=env, capture_output=True, text=True, check=False)
    calls = gh.dir / "calls"
    return done.returncode, done.stdout.strip(), calls.read_text().splitlines() if calls.exists() else []


def _waits(gh):
    """The seconds of each sleep and the limit of each call, in order."""
    return [(gh.dir / name).read_text().split() if (gh.dir / name).exists() else [] for name in ("sleeps", "limits")]


def test_a_repository_with_no_release_pull_request_gets_no_status(gh):
    gh.write("pulls", [_pull(SHA, ref="feature"), _pull(OTHER, repo="fork/r"), _pull(OTHER, repo=None)])
    assert _guard(gh) == (0, "No release pull request is open.", [])


@pytest.mark.parametrize("ahead,state,text", [(0, "success", PROMOTED), (3, "failure", AHEAD)])
def test_every_release_pull_request_is_told_whether_the_work_branch_is_promoted(gh, ahead, state, text):
    gh.write("pulls", [_pull(SHA), _pull("f" * 40, repo="fork/r"), _pull(OTHER, ref=RELEASE + "--components--app")])
    gh.write(COMPARE, {"ahead_by": ahead, "behind_by": 1})
    assert _guard(gh) == (0, f"{state}: {text}", [_status(SHA, state, text), _status(OTHER, state, text)])
    assert _waits(gh) == [[], ["30"] * 4]


def test_the_work_branch_is_the_one_that_the_caller_names(gh):
    gh.write("pulls", [_pull(SHA)])
    gh.write("compare/main...develop", {"ahead_by": 0})
    text = "main holds every commit of develop."
    assert _guard(gh, work="develop") == (0, f"success: {text}", [_status(SHA, "success", text)])


@pytest.mark.parametrize("endpoint", ["pulls", COMPARE, f"statuses/{SHA}"])
def test_a_call_that_fails_once_is_made_again(gh, endpoint):
    gh.write("pulls", [_pull(SHA)])
    gh.write(COMPARE, {"ahead_by": 3})
    gh.fail(endpoint, once=True)
    assert _guard(gh) == (0, f"failure: {AHEAD}", [_status(SHA, "failure", AHEAD)])
    assert _waits(gh) == [["5"], ["30"] * 4]


@pytest.mark.parametrize("answer", [None, {"behind_by": 1}], ids=["the API fails three times", "an answer with no count"])
def test_a_comparison_that_gives_no_count_sets_error_and_stops_the_job(gh, answer):
    gh.write("pulls", [_pull(SHA)])
    if answer:
        gh.write(COMPARE, answer)
    else:
        gh.fail(COMPARE)
    said = "Could not compare nightly with main."
    assert _guard(gh) == (1, f"::error::{said}\nerror: {said}", [_status(SHA, "error", said)])
    assert _waits(gh)[0] == ([] if answer else ["5", "5"])


def test_a_list_that_fails_three_times_stops_the_job_with_no_status_set(gh):
    gh.fail("pulls")
    gh.write(COMPARE, {"ahead_by": 0})
    assert _guard(gh) == (1, "::error::Could not list the open pull requests, so no status is set.", [])
    assert _waits(gh) == [["5", "5"], ["30"] * 3]


def test_a_head_that_refuses_its_status_fails_the_job_after_the_others_have_theirs(gh):
    gh.write("pulls", [_pull(SHA), _pull(OTHER)])
    gh.write(COMPARE, {"ahead_by": 0})
    gh.fail(f"statuses/{SHA}")
    said = f"::error::Could not set the status of {SHA}, so its pull request shows the status of an earlier run, if any.\nsuccess: {PROMOTED}"
    assert _guard(gh) == (1, said, [_status(OTHER, "success", PROMOTED)])


def test_the_runs_of_a_repository_set_their_statuses_one_at_a_time():
    assert JOB["concurrency"] == {"group": "release-guard", "queue": "max"}
