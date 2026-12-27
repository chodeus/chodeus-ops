"""release-guard.yml: its step, run in bash with the stand-in gh of the PR publish tests, which answers through the step's own jq."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from test_plugin_pr_publish import OTHER, SHA, Stub

WORKFLOW = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/release-guard.yml").read_text())
JOB = WORKFLOW["jobs"]["guard"]
STEP = JOB["steps"][0]
# What the step's `env:` reads, for a repository whose default branch is `main`. PyYAML reads the key `on` as True.
GIVEN = {"${{ github.token }}": "a-token", "${{ github.event.repository.default_branch }}": "main",
         "${{ inputs.work_branch }}": WORKFLOW[True]["workflow_call"]["inputs"]["work_branch"]["default"]}
RELEASE = "release-please--branches--main"
COMPARE = "compare/main...nightly"


def _pull(head, ref=RELEASE, repo="o/r"):
    """An open pull request as the list gives it; `repo` None is a fork that was deleted."""
    return {"number": 7, "head": {"sha": head, "ref": ref, "repo": repo and {"full_name": repo}}, "base": {"ref": "main"}}


def _status(head, state, text):
    """The stand-in's line for one status set on `head`."""
    return f"POST statuses/{head} context=release-guard state={state} description={text}"


@pytest.fixture
def gh(tmp_path):
    return Stub(tmp_path)


def _guard(gh):
    """The step in the repository `o/r`: its code, what it printed, the statuses it set."""
    env = {**os.environ, **{name: GIVEN[value] for name, value in STEP["env"].items()}, "GITHUB_REPOSITORY": "o/r",
           "GH_STATE": str(gh.dir), "PATH": f"{gh.bin}{os.pathsep}{os.environ['PATH']}"}
    done = subprocess.run(["bash", "-c", STEP["run"]], env=env, capture_output=True, text=True, check=False)
    calls = gh.dir / "calls"
    return done.returncode, done.stdout.strip(), calls.read_text().splitlines() if calls.exists() else []


def test_a_repository_with_no_release_pull_request_gets_no_status(gh):
    gh.write("pulls", [_pull(SHA, ref="feature"), _pull(OTHER, repo="fork/r"), _pull(OTHER, repo=None)])
    assert _guard(gh) == (0, "No release pull request is open.", [])


@pytest.mark.parametrize("ahead,state,text", [
    (0, "success", "main holds every commit of nightly."),
    (3, "failure", "nightly has 3 commit(s) that main lacks. Promote nightly before merging this."),
])
def test_every_release_pull_request_is_told_whether_the_work_branch_is_promoted(gh, ahead, state, text):
    gh.write("pulls", [_pull(SHA), _pull("f" * 40, repo="fork/r"), _pull(OTHER, ref=RELEASE + "--components--app")])
    gh.write(COMPARE, {"ahead_by": ahead, "behind_by": 1})
    assert _guard(gh) == (0, f"{state}: {text}", [_status(SHA, state, text), _status(OTHER, state, text)])


@pytest.mark.parametrize("answer", [None, {"behind_by": 1}], ids=["the API fails", "an answer with no count"])
def test_a_comparison_that_gives_no_count_sets_error_and_stops_the_job(gh, answer):
    gh.write("pulls", [_pull(SHA)])
    if answer:
        gh.write(COMPARE, answer)
    else:
        gh.fail(COMPARE)
    said = "Could not compare nightly with main."
    assert _guard(gh) == (1, f"::error::{said}\nerror: {said}", [_status(SHA, "error", said)])


def test_a_list_that_fails_stops_the_job_with_no_status_set(gh):
    gh.fail("pulls")
    gh.write(COMPARE, {"ahead_by": 0})
    assert _guard(gh) == (1, "::error::Could not list the open pull requests, so no status is set.", [])


def test_a_status_that_cannot_be_set_stops_the_job(gh):
    gh.write("pulls", [_pull(SHA), _pull(OTHER)])
    gh.write(COMPARE, {"ahead_by": 0})
    gh.fail(f"statuses/{SHA}")
    assert _guard(gh) == (1, "", [])


def test_the_runs_of_a_repository_set_their_statuses_one_at_a_time():
    assert JOB["concurrency"] == {"group": "release-guard", "queue": "max"}
