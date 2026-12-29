"""release-please.yml: the step that credits contributors, run in bash against a stand-in GitHub that holds one release."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_docker_build import NO_LIMIT, NO_SLEEP

STEPS = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/release-please.yml").read_text())["jobs"]["release"]["steps"]
STEP = next(s for s in STEPS if s.get("name") == "Credit the contributors in the release notes")

GH = r'''#!{python}
import json, os, pathlib, subprocess, sys
home = pathlib.Path(os.environ["GH_STATE"])
state = json.loads((home / "state.json").read_text())
call = sys.argv[2:]
def save(): (home / "state.json").write_text(json.dumps(state))
def lose(step):
    if state["down"].get(step, 0):
        state["down"][step] -= 1
        save()
        print('{{"message": "Server Error"}}')
        sys.exit("gh: Server Error (HTTP 502)")
def answer(data, jq="."): sys.exit(subprocess.run(["jq", "-r", jq], input=json.dumps(data), text=True).returncode)
if call == ["repos/o/r/releases/tags/v1.1.0"]:
    lose("release")
    answer(state["release"])
if call == ["-X", "POST", "repos/o/r/releases/generate-notes", "-f", "tag_name=v1.1.0", "--jq", ".body"]:
    lose("pulls")
    answer({{"name": "v1.1.0", "body": state["pulls"]}}, ".body")
if call == ["-X", "PATCH", "repos/o/r/releases/7", "--input", os.environ["RUNNER_TEMP"] + "/notes.json", "--silent"]:
    lose("edit")
    state["release"].update(json.loads(pathlib.Path(call[4]).read_text()))
    state["edits"] += 1
    save()
    sys.exit()
sys.exit(f"no answer for {{call}}")
'''

URL = "https://github.com/o/r/pull"
# The shape of a real answer of releases/generate-notes.
PULLS = f"""## What's Changed
* chore(deps): lock file maintenance by @renovate[bot] in {URL}/2
* fix(lidarr): count the waits in a row by @jo-smith in {URL}/3
* fix: undo "a change by @nobody in {URL}/1" by @sam in {URL}/4
* feat: a page of its own by @o in {URL}/5
* docs: say where it is by @jo-smith in {URL}/6

## New Contributors
* @sam made their first contribution in {URL}/4

**Full Changelog**: https://github.com/o/r/compare/v1.0.0...v1.1.0"""
NOTES = "## 1.1.0\n\n### Fixed\n\n- The sync waits for a busy server"


@pytest.fixture
def credit(tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()
    for name, text in (("gh", GH.format(python=sys.executable)), ("sleep", NO_SLEEP), ("timeout", NO_LIMIT)):
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    for name in ("GH_STATE", "TOOLS", "RUNNER_TEMP"):
        monkeypatch.setenv(name, str(tmp_path))
    given = {"${{ github.token }}": "a-token", "${{ github.repository }}": "o/r", "${{ github.repository_owner }}": "o",
             "${{ steps.release.outputs.tag_name }}": "v1.1.0"}

    def run(notes=NOTES, pulls=PULLS, down=None, times=1):
        """The exit code, the notes the release has afterwards, and how often it was edited."""
        state = tmp_path / "state.json"
        state.write_text(json.dumps({"release": {"id": 7, "body": notes}, "pulls": pulls, "down": down or {}, "edits": 0}))
        for _ in range(times):
            done = subprocess.run(["bash", "-c", STEP["run"]], env={**os.environ, **{k: given[v] for k, v in STEP["env"].items()}},
                                  capture_output=True, text=True, check=False)
        after = json.loads(state.read_text())
        return done.returncode, after["release"]["body"], after["edits"]
    return run


def test_the_notes_end_with_each_contributor_and_their_pull_requests(credit):
    assert credit() == (0, NOTES + "\n\n### Contributors\n\n- @jo-smith: #3, #6\n- @sam: #4", 1)


def test_a_second_run_adds_nothing(credit):
    assert credit(times=2)[2] == 1


@pytest.mark.parametrize(("notes", "added"), [
    ("- Waits for a busy server (@Jo-Smith)", "- @sam: #4"),
    ("- Waits for a busy server (@jo-smith-2)", "- @jo-smith: #3, #6\n- @sam: #4"),
    ("- Updates @sam/client, or write to me@sam.dev", "- @jo-smith: #3, #6\n- @sam: #4"),
])
def test_a_name_that_the_notes_give_is_not_added(credit, notes, added):
    assert credit(notes) == (0, f"{notes}\n\n### Contributors\n\n{added}", 1)


def test_a_release_of_the_owner_and_bots_alone_keeps_its_notes(credit):
    alone = "\n".join(line for line in PULLS.splitlines() if "@renovate[bot]" in line or "by @o " in line)
    assert credit(pulls=alone) == (0, NOTES, 0)


def test_a_release_without_notes_gets_the_credit(credit):
    assert credit(None) == (0, "\n\n### Contributors\n\n- @jo-smith: #3, #6\n- @sam: #4", 1)


@pytest.mark.parametrize("step", ["release", "pulls", "edit"])
def test_a_short_outage_is_waited_out_and_a_long_one_keeps_the_notes(credit, step):
    assert credit(down={step: 2}) == credit()
    assert credit(down={step: 3}) == (1, NOTES, 0)


def test_a_failed_credit_does_not_hold_back_the_image():
    assert STEP["continue-on-error"] is True
    assert STEP["if"] == "${{ steps.release.outputs.release_created == 'true' }}"
