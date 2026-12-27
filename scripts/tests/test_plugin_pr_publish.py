"""The PR publish workflow's Find and comment steps, run in bash with a stand-in gh that answers from JSON files."""
import json
import os
import re
import shutil
import subprocess
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/unraid-plugin-pr-publish.yml"
TEMPLATE = ROOT / "templates/caller-unraid-plugin-pr-publish.yml"
BUILD_WORKFLOW = ROOT / ".github/workflows/unraid-plugin-pr-build.yml"
BUILD_TEMPLATE = ROOT / "templates/caller-unraid-plugin-pr-build.yml"
SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER = "fedcba9876543210fedcba9876543210fedcba98"
WF = "88"

# api answers from $GH_STATE/api/<endpoint>.json through the real jq; writes are logged to $GH_STATE/calls,
# each with its fields in the order given: the text of a body, name=value for any other than created and per_page
GH = r"""#!/usr/bin/env bash
W=${GH_STATE:?}
[ "$1" = api ] || { echo "gh stand-in: no answer for $*" >&2; exit 2; }
shift
ep="" jqx=. method=GET body="" created="" per_page=30
while [ $# -gt 0 ]; do
  case $1 in
  --paginate) shift ;;
  --jq) jqx=$2; shift 2 ;;
  -X) method=$2; shift 2 ;;
  -f) case $2 in created=*) created=${2#created=} ;; per_page=*) per_page=${2#per_page=} ;;
      body=*) body="${body:+$body }${2#body=}" ;; *) body="${body:+$body }$2" ;; esac; shift 2 ;;
  *) ep=$1; shift ;;
  esac
done
ep=${ep#repos/o/r/}; ep=${ep%%\?*}
grep -qxF -- "$ep" "$W/fail502" 2>/dev/null && { echo "gh: Server Error (HTTP 502)" >&2; exit 1; }
grep -qxF -- "$ep" "$W/once502" 2>/dev/null && { rm "$W/once502"; echo "gh: Server Error (HTTP 502)" >&2; exit 1; }
grep -qxF -- "$ep" "$W/gone404" 2>/dev/null && { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
case $method in PATCH|POST|DELETE) echo "$method $ep $body" >>"$W/calls"; exit 0 ;; esac
f="$W/api/$ep.json"
# GitHub lists no comments as [], not a 404
[ -f "$f" ] || [[ "$ep" != issues/*/comments ]] || { jq -r "$jqx" <<<'[]'; exit; }
[ -f "$f" ] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
# the runs API lists only runs created in created=<from>..<to>, both ends included, per_page of them, and counts them all
[ -z "$created" ] || { jq --arg from "${created%..*}" --arg to "${created#*..}" --argjson n "$per_page" \
  '.workflow_runs |= map(select(.created_at >= $from and .created_at <= $to)) | .total_count = (.workflow_runs | length)
  | .workflow_runs |= .[:$n]' "$f" | jq -r "$jqx"; exit; }
jq -r "$jqx" "$f"
"""

NOPRESS = "refused=no press of the `test-build` label by `{}` in the 5 minutes before this run was created"
NOTFIRST = "refused=it is not the first run `{}` started after pressing the `test-build` label"
TWO = ("refused=`{}` started runs on more than one commit after pressing the `test-build` label, "
       "so the pressed commit is not known")
PUB = ["number=7", "unlabel=true"]


def refused(reason):
    """Not published, and the label comes off."""
    return [*PUB, reason]


def kept(reason):
    """Not published, and the label stays for its latest press's run."""
    return ["number=7", reason]


def _steps():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"]


LABEL_STEP = "Take the label off so the next build needs a new go"


def _step(key, value):
    return next(s for s in _steps() if s.get(key) == value)


class Stub:
    """A repository as the stand-in gh serves it, with open pull request #7 at fork:b."""

    def __init__(self, tmp_path):
        self.dir, self.api, self.bin = tmp_path, tmp_path / "api", tmp_path / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text(GH)
        (self.bin / "gh").chmod(0o755)
        # the runner's date is GNU's
        if shutil.which("gdate"):
            (self.bin / "date").symlink_to(shutil.which("gdate"))
        self.runs_set = False

    def write(self, endpoint, data):
        path = self.api / f"{endpoint}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def labelled(self, *events, head=SHA, labels=("bug", "test-build")):
        """Events are kind[:label]:login@HH:MM:SS on 2026-11-27."""
        names = [{"name": n} for n in labels]
        self.write("pulls", [{"number": 7, "head": {"sha": head}, "labels": names}])
        self.write("pulls/7", {"state": "open", "labels": names})
        rows = []
        for i, spec in enumerate(events, 1):
            kind, label, login, at = re.fullmatch(r"([^:@]+)(?::([^@:]+))?:([^@:]+)@(.+)", spec).groups()
            rows.append({"id": i, "event": kind, "actor": {"login": login}, "created_at": f"2026-11-27T{at}Z",
                         **({"label": {"name": label}} if label else {})})
        self.write("issues/7/events", rows)

    def runs(self, *specs, prs=None):
        """PR build's runs, as id/login/HH:MM:SS[/conclusion or running[/branch[/head repo]]][#head sha], newest first;
        prs maps a run id to its pull request when not #7."""
        rows = []
        for spec in specs:
            run, _, sha = spec.partition("#")
            f = run.split("/") + [None] * 3
            running = f[3] == "running"
            title = f"PR build #{(prs or {}).get(int(f[0]), 7)}"
            rows.append({"id": int(f[0]), "event": "pull_request", "display_title": title,
                         "head_branch": f[4] or "b", "head_sha": sha or SHA,
                         "head_repository": {"full_name": f[5] or "fork/r"}, "actor": {"login": f[1]},
                         "created_at": f"2026-11-27T{f[2]}Z", "status": "in_progress" if running else "completed",
                         "conclusion": None if running else f[3] or "success"})
        rows.sort(key=lambda r: -r["id"])
        self.write(f"actions/workflows/{WF}/runs", {"total_count": len(rows), "workflow_runs": rows})
        self.runs_set = True

    def role(self, login, permission):
        self.write(f"collaborators/{login}/permission", {"permission": permission})

    def fail(self, *endpoints, once=False):
        """A 502 from these endpoints on every call; with `once`, on the first such call only."""
        (self.dir / ("once502" if once else "fail502")).write_text("".join(f"{e}\n" for e in endpoints))

    def gone(self, *endpoints):
        (self.dir / "gone404").write_text("".join(f"{e}\n" for e in endpoints))

    def run(self, script, out, **env):
        out.write_text("")
        full = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "GH_STATE": str(self.dir),
                "GITHUB_REPOSITORY": "o/r", "GITHUB_OUTPUT": str(out), "HEAD_SHA": SHA, "LABEL": "test-build",
                "MARKER": "<!-- pr-build -->", "PRESSES": yaml.safe_load(WORKFLOW.read_text())["env"]["PRESSES"], **env}
        return subprocess.run(["bash", "-c", script], env=full, capture_output=True, text=True)

    def find(self, actor, at, run_id=900, conclusion="success", **env):
        """The Find step for run <run_id>; unless runs() set them, PR build lists only this run."""
        if not self.runs_set:
            self.runs(f"{run_id}/{actor}/{at}")
            self.runs_set = False
        out = self.dir / "out"
        event = {"HEAD": "fork:b", "RUN_ID": str(run_id), "EVENT_RUN_ID": str(run_id), "RUN_WORKFLOW": WF,
                 "RUN_ACTOR": actor, "RUN_CREATED": f"2026-11-27T{at}Z", "CONCLUSION": conclusion, "RUN_TITLE": "PR build #7",
                 "HEAD_REPO": "fork/r", "HEAD_BRANCH": "b"}
        p = self.run(_step("id", "pr")["run"], out, **{**event, **env})
        lines = out.read_text().splitlines()
        self.press = next((ln[6:] for ln in lines if ln.startswith("press=")), "")
        self.log = p.stdout + p.stderr
        return p.returncode, [ln for ln in lines if not ln.startswith("press=")]

    def unlabel(self, press):
        """The label step, after a Find step that named <press>; returns the label writes."""
        p = self.run(_step("name", LABEL_STEP)["run"], self.dir / "out", PR="7", PRESS=press)
        self.log = p.stdout + p.stderr
        self.off = (self.dir / "out").read_text().splitlines() == ["off=true"]
        calls = self.dir / "calls"
        return p.returncode, calls.read_text().splitlines() if calls.exists() else []


@pytest.fixture
def gh(tmp_path):
    return Stub(tmp_path)


def test_reads_who_first_started_the_run_from_this_workflows_runs():
    env = _step("id", "pr")["env"]
    assert env["RUN_ACTOR"] == "${{ github.event.workflow_run.actor.login }}"
    assert env["RUN_WORKFLOW"] == "${{ github.event.workflow_run.workflow_id }}"


def test_only_the_run_the_find_step_names_takes_the_label_off():
    assert _step("name", LABEL_STEP)["if"] == \
        "always() && steps.pr.outputs.unlabel == 'true'"
    assert _step("name", LABEL_STEP)["env"]["PRESS"] == "${{ steps.pr.outputs.press }}"


def test_the_comment_runs_after_the_label_step_and_says_what_it_did():
    names = [step.get("name") for step in _steps()]
    assert names.index(LABEL_STEP) < names.index("Update the pull request comment")
    assert _step("name", LABEL_STEP)["id"] == "label"
    assert _step("name", "Update the pull request comment")["env"]["LABEL_OFF"] == "${{ steps.label.outputs.off == 'true' }}"


def test_the_presses_are_readable_and_the_caller_template_grants_that():
    assert yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["permissions"]["issues"] == "read"
    assert yaml.safe_load(TEMPLATE.read_text())["jobs"]["publish"]["permissions"]["issues"] == "read"


def test_the_caller_template_passes_every_finished_build_but_skipped_and_waiting_ones():
    assert yaml.safe_load(TEMPLATE.read_text())["jobs"]["publish"]["if"] == (
        "github.event.workflow_run.event == 'pull_request' && contains(fromJSON('[\"success\", \"failure\", "
        "\"cancelled\", \"timed_out\", \"startup_failure\", \"stale\", \"neutral\"]'),\n"
        "  github.event.workflow_run.conclusion)")


def test_builds_and_publishes_wait_in_the_called_workflows_where_another_labels_run_never_queues():
    for template in (TEMPLATE, BUILD_TEMPLATE):
        assert "concurrency" not in yaml.safe_load(template.read_text()), template.name
    assert yaml.safe_load(BUILD_WORKFLOW.read_text())["jobs"]["build"]["concurrency"] == {
        "group": "unraid-plugin-pr-build-${{ inputs.pr_number }}", "cancel-in-progress": False}
    assert yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["concurrency"] == {
        "group": "unraid-plugin-pr-publish-${{ inputs.head_owner }}:${{ inputs.head_branch }}", "queue": "max"}


def test_the_open_pull_requests_are_looked_up_by_owner_and_branch():
    assert yaml.safe_load(WORKFLOW.read_text())["env"]["HEAD"] == "${{ inputs.head_owner }}:${{ inputs.head_branch }}"


def test_the_find_step_reads_the_pull_request_from_the_run_name_the_build_caller_sets(gh):
    assert _step("id", "pr")["env"]["RUN_TITLE"] == "${{ github.event.workflow_run.display_title }}"
    title = yaml.safe_load(BUILD_TEMPLATE.read_text())["run-name"].replace("${{ github.event.pull_request.number }}", "7")
    gh.labelled("labeled:test-build:m@01:00:00")
    gh.role("m", "write")
    assert gh.find("m", "01:00:04", RUN_TITLE=title) == (0, PUB)


def test_ci_runs_these_tests_when_a_file_they_read_changes():
    on = yaml.safe_load((ROOT / ".github/workflows/scripts-tests.yml").read_text())[True]
    for event in ("push", "pull_request"):
        # An event with no paths filter runs the tests on every change.
        paths = (on[event] or {}).get("paths", ["**"])
        for path in (WORKFLOW, TEMPLATE, BUILD_WORKFLOW, BUILD_TEMPLATE, ROOT / ".github/workflows/scripts-tests.yml"):
            assert any(fnmatch(str(path.relative_to(ROOT)), p) for p in paths), (event, path.name)


def test_the_press_run_is_published_and_takes_the_label_off(gh):
    gh.labelled("labeled:test-build:m@01:00:00")
    gh.role("m", "write")
    assert gh.find("m", "01:00:04") == (0, PUB)
    assert gh.press == "2026-11-27T01:00:00Z m"
    assert gh.unlabel(gh.press) == (0, ["DELETE issues/7/labels/test-build "])
    assert gh.off


@pytest.mark.parametrize("events, fail, want", [
    (["labeled:test-build:m@01:00:00", "unlabeled:test-build:m@01:02:00", "labeled:test-build:m@01:02:05"], False, []),
    (["labeled:test-build:m@01:00:00", "unlabeled:test-build:k@01:02:00"], False, ["DELETE issues/7/labels/test-build "]),
    (["labeled:test-build:m@01:00:00", "labeled:test-build:k@01:02:05"], True, ["DELETE issues/7/labels/test-build "]),
    (["labeled:test-build:m@01:00:00", "labeled:test-build:k@01:00:00"], False, ["DELETE issues/7/labels/test-build "]),
], ids=["pressed again", "only taken off", "unreadable", "two presses in one second"])
def test_pressed_again_while_this_run_published_the_label_stays_for_that_press(gh, events, fail, want):
    gh.labelled(*events)
    if fail:
        gh.fail("issues/7/events")
    assert gh.unlabel("2026-11-27T01:00:00Z m") == (0, want)
    assert gh.off == bool(want)
    if not want:
        assert "The test-build label was added again since; it stays for that press's run." in gh.log
    if fail:
        assert "::warning::Could not read the test-build presses again; taking the label off as the Find step decided." in gh.log


def test_a_failed_presses_lookup_takes_the_label_off_without_a_second_read(gh):
    # readable again by now, with a newer press: a second read would keep the label
    gh.labelled("labeled:test-build:m@01:00:00", "labeled:test-build:k@01:02:05")
    assert gh.unlabel("") == (0, ["DELETE issues/7/labels/test-build "])
    assert gh.off


def test_a_label_already_off_counts_as_off_and_a_failed_removal_does_not(gh):
    gh.gone("issues/7/labels/test-build")
    assert gh.unlabel("") == (0, [])
    assert gh.off and "The test-build label was already off." in gh.log
    gh.gone()
    gh.fail("issues/7/labels/test-build")
    assert gh.unlabel("") == (1, [])
    assert not gh.off


@pytest.mark.parametrize("actor, head, conclusion", [("c", SHA, "success"), ("c", OTHER, "success"),
                                                     ("c", SHA, "failure"), ("k", SHA, "success")],
                         ids=["a contributor", "the head moved on", "a failed run", "a maintainer"])
def test_a_run_its_starter_never_pressed_for_leaves_the_comment_and_the_label(gh, actor, head, conclusion):
    gh.labelled("labeled:test-build:m@01:00:00", f"head_ref_force_pushed:{actor}@01:02:00", head=head)
    gh.role("m", "write")
    gh.role("c", "read")
    gh.role("k", "write")
    assert gh.find(actor, "01:02:01", conclusion=conclusion) == (0, [])
    assert f"{actor} did not press the test-build label before this run; nothing to publish." in gh.log


@pytest.mark.parametrize("at, want", [("01:05:00", (0, PUB)), ("01:05:01", (1, refused(NOPRESS.format("m")))),
                                      ("01:00:00", (0, PUB)), ("00:59:59", (0, []))])
def test_a_run_counts_from_its_press_second_to_300_s_after(gh, at, want):
    gh.labelled("labeled:test-build:m@01:00:00")
    gh.role("m", "write")
    assert gh.find("m", at) == want


def test_pressed_twice_each_press_run_is_the_go_and_the_first_leaves_the_label(gh):
    gh.labelled("labeled:test-build:m@00:40:00", "unlabeled:test-build:m@00:50:00", "labeled:test-build:m@01:00:00")
    gh.role("m", "write")
    assert gh.find("m", "00:40:20") == (0, ["number=7"])
    assert gh.find("m", "01:00:20") == (0, PUB)


def test_a_newer_press_by_another_maintainer_keeps_the_label_for_its_run(gh):
    gh.labelled("labeled:test-build:m@01:00:00", "labeled:test-build:k@01:00:30")
    gh.role("m", "write")
    assert gh.find("m", "01:00:04") == (0, ["number=7"])


@pytest.mark.parametrize("events, runs, want", [
    (["labeled:test-build:m@01:00:00"], ["900/m/01:06:00"], refused(NOPRESS.format("m"))),
    (["labeled:test-build:m@01:00:00"], ["899/m/01:00:04/running", "900/m/01:06:00"], kept(NOTFIRST.format("m"))),
    (["labeled:test-build:m@01:00:00", "labeled:test-build:k@01:05:30"], ["900/m/01:06:00"],
     kept(NOPRESS.format("m"))),
], ids=["no run came first", "the press run is still building", "a newer press"])
def test_a_run_over_5_minutes_after_the_press_is_refused_and_only_a_first_run_takes_the_label_off(gh, events, runs, want):
    gh.labelled(*events)
    gh.role("m", "write")
    gh.runs(*runs)
    assert gh.find("m", "01:06:00") == (1, want)


def test_two_presses_in_one_second_only_one_run_takes_the_label_off(gh):
    gh.labelled("labeled:test-build:m@01:00:00", "labeled:test-build:k@01:00:00")
    gh.role("m", "write")
    gh.role("k", "write")
    gh.runs("899/k/01:00:03", "900/m/01:00:04")
    assert gh.find("m", "01:00:04") == (0, PUB)
    assert gh.find("k", "01:00:03", run_id=899) == (0, ["number=7"])


@pytest.mark.parametrize("head, want", [(SHA, (0, PUB)), (OTHER, (1, refused("refused=the pull request has moved on to fedcba9 since")))],
                         ids=["at the head", "the head moved on"])
def test_two_pull_requests_from_one_head_the_labelled_one_is_judged(gh, head, want):
    gh.labelled("labeled:test-build:m@01:00:00", head=head)
    gh.role("m", "write")
    gh.write("pulls", [{"number": 8, "head": {"sha": head}, "labels": []},
                       {"number": 7, "head": {"sha": head}, "labels": [{"name": "test-build"}]}])
    gh.write("pulls/8", {"state": "open", "labels": []})
    assert gh.find("m", "01:00:04") == want


def test_two_labelled_pull_requests_from_one_head_pressed_seconds_apart_each_run_is_judged_as_its_name_says(gh):
    # m pressed #8, then #7 two seconds later, before #8's run was created
    gh.labelled("labeled:test-build:m@01:00:02")
    gh.role("m", "write")
    names = [{"name": "test-build"}]
    gh.write("pulls", [{"number": 8, "head": {"sha": SHA}, "labels": names},
                       {"number": 7, "head": {"sha": SHA}, "labels": names}])
    gh.write("issues/8/events", [{"id": 9, "event": "labeled", "actor": {"login": "m"},
                                  "created_at": "2026-11-27T01:00:00Z", "label": {"name": "test-build"}}])
    gh.runs("900/m/01:00:03", "901/m/01:00:04", prs={900: 8})
    assert gh.find("m", "01:00:03", run_id=900, RUN_TITLE="PR build #8") == (0, ["number=8", "unlabel=true"])
    assert gh.find("m", "01:00:04", run_id=901) == (0, PUB)


@pytest.mark.parametrize("title", ["Fix the age filter", "", "PR build #", "PR build #07", "PR build #7 ", "PR build #7x",
                                   "Re: PR build #7", "pr build #7", "PR build 7"])
def test_a_run_not_named_for_its_pull_request_fails_before_any_lookup(gh, title):
    gh.labelled("labeled:test-build:m@01:00:00")
    gh.role("m", "write")
    gh.fail("pulls")
    assert gh.find("m", "01:00:04", RUN_TITLE=title) == (1, [])
    assert "::error::this PR build run is not named 'PR build #<number>'" in gh.log


@pytest.mark.parametrize("pulls", [
    [{"number": 7, "head": {"sha": SHA}, "labels": [{"name": "test-build"}]}],
    [{"number": 8, "head": {"sha": SHA}, "labels": [{"name": "bug"}]},
     {"number": 7, "head": {"sha": SHA}, "labels": [{"name": "test-build"}]}],
], ids=["not open at this head", "without the label"])
def test_a_run_named_for_another_pull_request_judges_that_one(gh, pulls):
    gh.labelled("labeled:test-build:m@01:00:00")
    gh.role("m", "write")
    gh.write("pulls", pulls)
    assert gh.find("m", "01:00:04", RUN_TITLE="PR build #8") == (0, [])
    assert "Pull request #8 is not open at fork:b with the test-build label; nothing to publish." in gh.log


def test_pressed_again_within_5_minutes_the_latest_press_is_named(gh):
    gh.labelled("labeled:test-build:m@01:00:00", "unlabeled:test-build:m@01:00:20", "labeled:test-build:m@01:00:30")
    gh.role("m", "write")
    gh.runs("899/m/01:00:02/cancelled", "900/m/01:00:32")
    assert gh.find("m", "01:00:32") == (0, PUB)
    assert gh.press == "2026-11-27T01:00:30Z m"


def test_pressed_again_within_seconds_the_cancelled_first_run_is_noted_and_leaves_the_label(gh):
    gh.labelled("labeled:test-build:m@01:00:00", "unlabeled:test-build:m@01:00:03", "labeled:test-build:m@01:00:06")
    gh.role("m", "write")
    gh.runs("899/m/01:00:02/cancelled", "900/m/01:00:08")
    assert gh.find("m", "01:00:08") == (0, PUB)
    assert gh.find("m", "01:00:02", run_id=899, conclusion="cancelled") == (1, kept("refused=the build ended as `cancelled`"))


def test_another_labels_press_is_no_go(gh):
    gh.labelled("labeled:test-build:m@00:30:00", "labeled:bug:m@01:00:00")
    gh.role("m", "write")
    assert gh.find("m", "01:00:03") == (1, refused(NOPRESS.format("m")))


@pytest.mark.parametrize("runs, run_id, want", [
    # a later run after the press's own may build a later commit
    (["899/m/01:00:02/cancelled", "900/m/01:01:00"], 900, (1, kept(NOTFIRST.format("m")))),
    (["899/m/01:00:01/skipped", "900/m/01:00:02"], 900, (0, PUB)),
    (["898/m/00:59:59", "899/m/01:00:01/success/other", "900/m/01:00:02"], 900, (0, PUB)),
    (["898/c/01:00:01", "899/m/01:00:01/success/b/other/r", "900/m/01:00:02"], 900, (0, PUB)),
    ([f"898/m/00:59:58#{OTHER}", f"899/c/01:00:01#{OTHER}", f"901/m/01:00:09#{OTHER}", "900/m/01:00:04"], 900, (0, PUB)),
    ([f"899/m/01:00:03#{OTHER}", "900/m/01:00:04"], 900, (1, refused(TWO.format("m")))),
    ([*(f"{i}/m/01:00:02/success/other" for i in range(801, 900)), "900/m/01:00:04"], 900, (0, PUB)),
], ids=["a later run", "an earlier skipped run", "before the press or another branch",
        "someone else or another fork's branch", "other commits outside the range",
        "an earlier event's run on the old commit", "a full page"])
def test_the_first_run_its_presser_started_on_this_head_after_the_press(gh, runs, run_id, want):
    gh.labelled("labeled:test-build:m@01:00:00")
    gh.role("m", "write")
    gh.runs(*runs)
    assert gh.find("m", runs[-1].split("/")[2].split("#")[0], run_id=run_id) == want


def test_the_press_run_skipped_and_a_later_labels_run_built_another_commit(gh):
    gh.labelled("labeled:test-build:m@01:00:00", "labeled:bug:m@01:01:00")
    gh.role("m", "write")
    gh.runs(f"899/m/01:00:03/skipped#{OTHER}", "900/m/01:01:03")
    assert gh.find("m", "01:01:03") == (1, refused(TWO.format("m")))


def test_more_runs_since_the_press_than_one_page_holds_is_refused(gh):
    gh.labelled("labeled:test-build:m@01:00:00", "labeled:bug:m@01:01:00")
    gh.role("m", "write")
    gh.runs(f"899/m/01:00:03/skipped#{OTHER}", *(f"{i}/m/01:00:30/success/other" for i in range(900, 1000)),
            "1000/m/01:01:03")
    assert gh.find("m", "01:01:03", run_id=1000) == (1, refused(
        "refused=the runs `m` started since pressing the `test-build` label do not fit on one page, so the first one is not known"))


@pytest.mark.parametrize("events, want", [
    (["labeled:test-build:m@01:00:00"], refused("refused=the pull request has moved on to fedcba9 since")),
    (["labeled:test-build:m@01:00:00", "unlabeled:test-build:m@01:02:00", "labeled:test-build:m@01:03:00"],
     kept("refused=the pull request has moved on to fedcba9 since")),
], ids=["the latest press", "a newer press"])
def test_new_commits_since_the_press_are_refused_and_noted(gh, events, want):
    gh.labelled(*events, head=OTHER)
    gh.role("m", "write")
    assert gh.find("m", "01:00:04") == (1, want)


def test_new_commits_and_no_label_is_nothing_to_publish(gh):
    gh.labelled("labeled:test-build:m@01:00:00", head=OTHER, labels=("bug",))
    gh.role("m", "write")
    assert gh.find("m", "01:00:04") == (0, [])
    assert "Pull request #7 is not open at fork:b with the test-build label; nothing to publish." in gh.log


@pytest.mark.parametrize("permission, want", [
    ("read", (1, refused("refused=the `test-build` label was added by `m`, who cannot ask for a test build"))),
    ("write", (0, PUB)), ("admin", (0, PUB))])
def test_only_a_press_by_write_or_admin_is_the_go(gh, permission, want):
    gh.labelled("labeled:test-build:m@01:00:00")
    gh.role("m", permission)
    assert gh.find("m", "01:00:05") == want


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_the_press_build_that_did_not_succeed_is_noted_and_takes_the_label_off(gh, conclusion):
    gh.labelled("labeled:test-build:m@01:00:00")
    gh.role("m", "write")
    assert gh.find("m", "01:00:04", conclusion=conclusion) == (1, refused(f"refused=the build ended as `{conclusion}`"))


@pytest.mark.parametrize("endpoint, events, want, pressed", [
    ("issues/7/events", [], PUB, ""),
    (f"actions/workflows/{WF}/runs", [], PUB, "2026-11-27T01:00:00Z m"),
    (f"actions/workflows/{WF}/runs", ["labeled:test-build:k@01:00:30"], ["number=7"], ""),
    ("collaborators/m/permission", [], PUB, "2026-11-27T01:00:00Z m"),
], ids=["presses", "runs", "runs, with a newer press", "permission"])
def test_a_failed_lookup_fails_and_is_noted(gh, endpoint, events, want, pressed):
    gh.labelled("labeled:test-build:m@01:00:00", *events)
    gh.role("m", "write")
    gh.fail(endpoint)
    assert gh.find("m", "01:00:04") == (1, want)
    assert gh.press == pressed


def test_no_label_is_nothing_to_publish(gh):
    gh.labelled("labeled:test-build:m@01:00:00", labels=("bug",))
    gh.role("m", "write")
    assert gh.find("m", "01:00:04") == (0, [])
    assert "Pull request #7 is not open at fork:b with the test-build label; nothing to publish." in gh.log


@pytest.mark.parametrize("env", [{"EVENT_RUN_ID": "901"}, {"RUN_WORKFLOW": ""}, {"RUN_ACTOR": ""}, {"RUN_CREATED": ""}],
                         ids=["another run", "no workflow", "no actor", "no created time"])
def test_a_call_without_that_runs_workflow_run_event_stops_before_any_lookup(gh, env):
    gh.labelled("labeled:test-build:m@01:00:00")
    gh.role("m", "write")
    assert gh.find("m", "01:00:04", **env) == (1, [])
    assert "::error::call this from PR build's workflow_run event" in gh.log


LOGS = "([build log](https://github.com/o/r/actions/runs/900), [publish log](https://github.com/o/r/actions/runs/42))"
KEPT = "The `test-build` label is still on; if no new build follows, remove it and add it again."


@pytest.mark.parametrize("refusal, unlabel, verified, want", [
    ("the `test-build` label was added by `t`, who cannot ask for a test build", "true", "false",
     f"The build of 0123456 was not published: the `test-build` label was added by `t`, who cannot ask for a test build"
     f" {LOGS}. A maintainer can check its commits and add the `test-build` label again."),
    ("no press", "false", "false", f"The build of 0123456 was not published: no press {LOGS}. {KEPT}"),
    ("", "true", "false", f"The build of 0123456 was not published {LOGS}. Add the `test-build` label again to retry."),
    ("", "false", "false", f"The build of 0123456 was not published {LOGS}. {KEPT}"),
    ("", "true", "true", "It installs over the current release and the next real release supersedes it. "
                         "Add the `test-build` label again for a new build."),
    ("", "false", "true", f"It installs over the current release and the next real release supersedes it. {KEPT}"),
], ids=["refused", "refused, label kept", "failed", "failed, label kept", "published", "published, label kept"])
def test_the_comment_says_why_and_what_happens_to_the_label(gh, refusal, unlabel, verified, want):
    gh.write("issues/7/comments", [{"id": 77, "user": {"login": "github-actions[bot]"}, "body": "<!-- pr-build -->\nx"}])
    p = gh.run(_step("name", "Update the pull request comment")["run"], gh.dir / "out", PR="7", VERSION="v1",
               INSTALL_URL="https://i", VERIFIED=verified, CLOSED="false", REFUSED=refusal, LABEL_OFF=unlabel,
               RUN_ID="900", GITHUB_RUN_ID="42")
    calls = (gh.dir / "calls").read_text()
    assert p.returncode == 0
    assert calls.startswith("PATCH issues/comments/77 <!-- pr-build -->\n")
    assert calls.rstrip("\n").splitlines()[-1] == want
