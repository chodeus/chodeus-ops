"""release-backmerge.yml: its step, run in bash against a stand-in GitHub that keeps the branches in a real git repository."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_docker_build import NO_LIMIT, NO_SLEEP

WORKFLOW = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/release-backmerge.yml").read_text())
JOB = WORKFLOW["jobs"]["merge"]
STEP = JOB["steps"][-1]
# PyYAML reads the key `on` as True.
NIGHTLY = WORKFLOW[True]["workflow_call"]["inputs"]["work_branch"]["default"]
BUILD = "actions/workflows/publish.yml/dispatches ref=nightly"

# Answers `gh api` from $GH_STATE/o.git and $GH_STATE/state.json. As GitHub does: a move of a branch without force must keep its
# commits, a merge of a pull request is a real merge, and `refuse` stands for a required check that still runs.
GH = r'''#!{python}
import json, os, pathlib, re, subprocess, sys
home = pathlib.Path(os.environ["GH_STATE"])
state = json.loads((home / "state.json").read_text())
args, given, method, jq, end = sys.argv[2:], {{}}, "GET", ".", None
while args:
    word = args.pop(0)
    if word in ("-f", "-F"):
        name, _, value = args.pop(0).partition("=")
        given[name] = value
    elif word == "-X": method = args.pop(0)
    elif word == "--jq": jq = args.pop(0)
    elif word != "--paginate": end = word
end, _, query = end.removeprefix("repos/o/r/").partition("?")
query = dict(pair.split("=", 1) for pair in query.split("&") if pair)

def git(*words, ok=(0,)):
    done = subprocess.run(["git", "-C", str(home / "o.git"), *words], capture_output=True, text=True)
    assert done.returncode in ok, (words, done.stderr)
    return done.stdout.strip() if done.returncode == 0 else None
def head(name): return git("rev-parse", "-q", "--verify", f"refs/heads/{{name}}", ok=(0, 1))
def inside(old, new): return git("merge-base", "--is-ancestor", old, new, ok=(0, 1)) is not None
def save(): (home / "state.json").write_text(json.dumps(state))
def refuse(text):
    print(json.dumps({{"message": text}}), end="", flush=True)
    print(f"gh: {{text}} (HTTP 422)", file=sys.stderr)
    save(); sys.exit(1)
def answer(data=None):
    save()
    done = subprocess.run(["jq", "-r", jq], input=json.dumps(data), text=True)
    sys.exit(done.returncode)

if method != "GET":
    with open(home / "calls", "a") as log:
        print(method, end, *(f"{{k}}={{v}}" for k, v in given.items() if k not in ("title", "body")), file=log)
if state["down"].get(f"{{method}} {{end}}", 0) > 0:
    state["down"][f"{{method}} {{end}}"] -= 1
    refuse("Server Error")
# Somebody merges into nightly between two calls of the job.
if state["race"] == f"{{method}} {{end}}":
    state["race"] = None
    git("update-ref", "refs/heads/nightly", "refs/kept/race")

part = end.split("/")
if end == "git/matching-refs/tags/v":
    rows = [row.split() for row in (git("for-each-ref", "--format=%(refname) %(objectname)", "refs/tags/v*") or "").splitlines()]
    answer([{{"ref": name, "object": {{"sha": sha}}}} for name, sha in rows])
if part[0] == "compare":
    base, _, new = end.removeprefix("compare/").partition("...")
    base = head(base)
    rows = [row.strip("\n").split("\t", 4) for row in git("log", "--reverse", "--format=%H%x09%an%x09%P%x09%T%x09%B%x00", f"{{base}}..{{new}}").split("\0") if row.strip()]
    status = "identical" if base == new else "behind" if inside(new, base) else "ahead" if inside(base, new) else "diverged"
    # GitHub knows no account for a commit made with an unknown address.
    answer({{"status": status, "commits": [{{"author": None if by == "nobody" else {{"login": by}}, "parents": [{{"sha": one}} for one in parents.split()],
                                           "sha": sha, "commit": {{"message": text, "tree": {{"sha": tree}}}}}} for sha, by, parents, tree, text in rows]}})
if method == "PATCH" and end == "git/refs/heads/nightly":
    if state["refuse"] > 0:
        state["refuse"] -= 1
        if state["fails_later"]: state["down"][state["fails_later"]] = 3
        refuse(state["why"])
    if given["force"] != "true" and not inside(head("nightly"), given["sha"]): refuse("Update is not a fast forward")
    git("update-ref", "refs/heads/nightly", given["sha"]); answer()
if method == "POST" and end == "git/refs":
    if git("rev-parse", "-q", "--verify", given["ref"], ok=(0, 1)): refuse("Reference already exists")
    git("update-ref", given["ref"], given["sha"]); answer()
if method == "DELETE" and end.startswith("git/refs/heads/merge-back/"):
    git("update-ref", "-d", end.removeprefix("git/")); answer()
if method == "GET" and end == "pulls":
    answer([p for p in state["pulls"] if p["state"] == "open" and p["base"] == query["base"] and "o:" + p["head"] == query["head"]])
if method == "POST" and end == "pulls":
    assert head(given["head"]) and head(given["base"])
    state["pulls"].append({{"number": 7 + len(state["pulls"]), "state": "open", "head": given["head"], "base": given["base"], "title": given["title"]}})
    state["waiting"][head(given["head"])] = 41
    answer(state["pulls"][-1])
if part[0] == "pulls":
    pull = next(p for p in state["pulls"] if str(p["number"]) == part[1])
    mine, base = head(pull["head"]), head(pull["base"])
    tree = git("merge-tree", "--write-tree", base, mine, ok=(0, 1))
    behind = state["strict"] and not inside(base, mine)
    waits = behind or state["refuse"] > 0 or mine not in state["checked"]
    if method == "GET": answer({{**pull, "head": {{"sha": mine}}, "mergeable_state": "dirty" if tree is None else "behind" if behind else "blocked" if waits else "clean"}})
    if part[2] == "update-branch":
        assert given["expected_head_sha"] == mine and tree
        new = git("commit-tree", tree, "-p", mine, "-p", base, "-m", "update")
        git("update-ref", f"refs/heads/{{pull['head']}}", new)
        state["waiting"][new] = 42
        answer()
    assert part[2] == "merge" and given["merge_method"] == "merge"
    if given["sha"] != mine or tree is None or waits:
        state["refuse"] = max(0, state["refuse"] - 1)
        refuse("Pull Request is not mergeable")
    git("update-ref", f"refs/heads/{{pull['base']}}", git("commit-tree", tree, "-p", base, "-p", mine, "-m", "merge"))
    pull["state"] = "closed"
    answer()
if end == "actions/runs":
    run = state["waiting"].get(query["head_sha"])
    # A fork's pull request can have the same head commit.
    ours, fork = {{"id": run, "head_repository": {{"full_name": "o/r"}}}}, {{"id": 99, "head_repository": {{"full_name": "fork/r"}}}}
    answer({{"workflow_runs": [ours, fork] if run else []}})
if part[:2] == ["actions", "runs"] and part[3] == "approve":
    sha = next(sha for sha, run in state["waiting"].items() if str(run) == part[2])
    del state["waiting"][sha]
    # The approved run starts the checks of that commit, again if it had them.
    state["checked"].append(sha)
    state["refuse"] = 1
    answer()
if end == "actions/workflows/publish.yml/dispatches": answer()
sys.exit(f"no answer for {{method}} {{end}}")
'''


class Hub:
    """The repository `o/r`: nightly was promoted to main, and main then got the release commit that v1.1.0 names."""
    RELEASER = "github-actions[bot]"

    def __init__(self, tmp_path, monkeypatch):
        self.dir, self.tree = tmp_path, tmp_path / "tree"
        tools = tmp_path / "bin"
        tools.mkdir()
        for name, text in (("gh", GH.format(python=sys.executable)), ("sleep", NO_SLEEP), ("timeout", NO_LIMIT)):
            (tools / name).write_text(text)
            (tools / name).chmod(0o755)
        for name in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{name}_NAME", "o")
            monkeypatch.setenv(f"GIT_{name}_EMAIL", "t@example.com")
        monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("TOOLS", str(tmp_path))
        monkeypatch.setenv("GH_STATE", str(tmp_path))
        self.set(refuse=0, why='Required status check "slow" is expected.', strict=False, race=None, pulls=[], waiting={}, checked=[], down={}, fails_later=None)
        subprocess.run(["git", "init", "-q", "-b", "nightly", str(self.tree)], check=True)
        self.commit("feat: the app", {"app.txt": "one\ntwo\nthree\n", "version.txt": "1.0.0\n"})
        self.git("switch", "-q", "-c", "main")
        self.release = self.commit("chore(main): release 1.1.0", {"version.txt": "1.1.0\n"}, self.RELEASER)
        self.git("tag", "v1.1.0")
        self.set(checked=[self.release])
        self.git("clone", "-q", "--bare", ".", "../o.git")

    def git(self, *words):
        return subprocess.run(["git", "-C", str(self.tree), *words], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message, files, by="o"):
        for name, text in files.items():
            (self.tree / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "--allow-empty-message", f"--author={by} <t@example.com>", "-m", message)
        return self.git("rev-parse", "HEAD")

    def push(self, branch, message, files, by="o", ref=None):
        """A commit on top of `branch`, at the stand-in's `branch` or, to land later, at `ref`."""
        self.git("switch", "-q", branch)
        new = self.commit(message, files, by)
        self.git("push", "-q", "../o.git", f"HEAD:{ref or 'refs/heads/' + branch}")
        return new

    def next_release(self):
        """main gets the release commit that v1.1.1 names."""
        new = self.push("main", "chore(main): release 1.1.1", {"version.txt": "1.1.1\n"}, self.RELEASER)
        self.git("push", "-q", "../o.git", f"{new}:refs/tags/v1.1.1")
        return new

    def set(self, **values):
        path = self.dir / "state.json"
        path.write_text(json.dumps({**(json.loads(path.read_text()) if path.exists() else {}), **values}))

    def run(self, commit=None, event="push", branch="main"):
        """The step in a run of `commit`: its code, the output `stopped`, the writes it made."""
        given = {"${{ github.token }}": "a-token", "${{ github.event.repository.default_branch }}": "main",
                 "${{ inputs.work_branch }}": NIGHTLY, "${{ github.workflow_ref }}": "o/r/.github/workflows/publish.yml@refs/heads/main"}
        for name in ("calls", "sleeps", "output"):
            (self.dir / name).unlink(missing_ok=True)
        env = {**os.environ, **{name: given[value] for name, value in STEP["env"].items()}, "GITHUB_REPOSITORY": "o/r",
               "GITHUB_REPOSITORY_OWNER": "o", "GITHUB_SHA": commit or self.release, "GITHUB_OUTPUT": str(self.dir / "output"),
               "GITHUB_EVENT_NAME": event, "GITHUB_REF": f"refs/heads/{branch}"}
        done = subprocess.run(["bash", "-c", STEP["run"]], cwd=self.tree, env=env, capture_output=True, text=True, check=False, timeout=300)
        self.said = done.stdout + done.stderr
        lines = {name: (self.dir / name).read_text().splitlines() if (self.dir / name).exists() else [] for name in ("calls", "sleeps", "output")}
        self.sleeps = lines["sleeps"]
        return done.returncode, "\n".join(lines["output"]).removeprefix("stopped="), lines["calls"]

    def nightly(self):
        """The commits of nightly and its files, as the stand-in has them now."""
        self.git("fetch", "-q", "../o.git", "+refs/heads/nightly:refs/seen")
        files = self.git("ls-tree", "--name-only", "refs/seen").splitlines()
        return self.git("rev-list", "refs/seen").splitlines(), {name: self.git("show", f"refs/seen:{name}") for name in files}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    return Hub(tmp_path, monkeypatch)


MOVE = "PATCH git/refs/heads/nightly sha={} force=false"
MERGE = "PUT pulls/7/merge merge_method=merge sha={}"
WORK = {"new.txt": "being tested\n", "app.txt": "one\ntwo\nthree\nfour\n"}


def _branch(release, tag="v1.1.0"):
    return f"merge-back/{tag}-{release[:7]}"


def _opened(release, tag="v1.1.0"):
    return [f"POST git/refs ref=refs/heads/{_branch(release, tag)} sha={release}", f"POST pulls head={_branch(release, tag)} base=nightly"]


def test_a_nightly_that_did_not_move_becomes_the_release_commit(hub):
    result = hub.run()
    assert result == (0, "", [MOVE.format(hub.release), f"POST {BUILD}"])
    assert hub.nightly()[0][0] == hub.release
    assert hub.sleeps == []


def test_new_work_in_nightly_stays_and_the_release_is_added(hub):
    work = hub.push("nightly", "feat: being tested", WORK)
    before = hub.nightly()[0]
    result = hub.run()
    assert result == (0, "", [*_opened(hub.release), MERGE.format(hub.release), f"DELETE git/refs/heads/{_branch(hub.release)}", f"POST {BUILD}"])
    commits, files = hub.nightly()
    assert {*before, work, hub.release} <= set(commits)
    assert files == {"new.txt": "being tested", "app.txt": "one\ntwo\nthree\nfour", "version.txt": "1.1.0"}


def test_work_that_lands_while_the_job_runs_stays(hub):
    work = hub.push("nightly", "feat: being tested", WORK, ref="refs/kept/race")
    hub.set(race="PATCH git/refs/heads/nightly")
    code, stopped, calls = hub.run()
    assert (code, stopped, calls[0]) == (0, "", MOVE.format(hub.release))
    commits, files = hub.nightly()
    assert {work, hub.release} <= set(commits)
    assert (files["new.txt"], files["version.txt"]) == ("being tested", "1.1.0")


def test_a_clash_leaves_nightly_as_it_is_and_names_the_pull_request(hub):
    hub.push("nightly", "feat: another version line", {"version.txt": "1.0.0-nightly\n"})
    before = hub.nightly()
    code, stopped, calls = hub.run()
    assert (code, stopped) == (1, "v1.1.0 is not in nightly: the two change the same lines. nightly is unchanged. "
                                  "Resolve the conflicts in #7, then merge it with a merge commit.")
    assert (hub.nightly(), f"POST {BUILD}" in calls) == (before, False)
    # A re-run finds the pull request that is open, and says the same.
    result = hub.run()
    assert result == (1, stopped, [MERGE.format(hub.release)])


@pytest.mark.parametrize("message,by", [('Revert "feat: the app" (#9)', "o"), ("fix: remove the new lines until they work", "o"),
                                        ("fix: go back", "nobody")])
@pytest.mark.parametrize("moved", [False, True], ids=["nightly did not move", "nightly moved"])
def test_a_commit_made_by_hand_on_main_waits_for_a_person_in_a_pull_request(hub, message, by, moved):
    hub.push("main", message, {"app.txt": "one\n"}, by)
    release = hub.next_release()
    if moved:
        hub.push("nightly", "feat: being tested", {"new.txt": "being tested\n"})
    before = hub.nightly()
    code, stopped, calls = hub.run(release)
    assert (code, calls, hub.nightly()) == (1, _opened(release, "v1.1.1"), before)
    assert stopped == (f"v1.1.1 is not in nightly, which is unchanged: main has a change made by hand ({message}). "
                       "Check in #7 that it takes nothing out of nightly, then merge it with a merge commit.")
    # A re-run opens no second pull request, and says the same.
    result = hub.run(release)
    assert result == (1, stopped, [])


def test_a_commit_made_by_hand_with_no_title_is_named_by_its_id(hub):
    commit = hub.push("main", "", {"app.txt": "one\n"})
    release = hub.next_release()
    before = hub.nightly()
    code, stopped, _ = hub.run(release)
    assert (code, hub.nightly()) == (1, before)
    assert f"main has a change made by hand ({commit})" in stopped


def _promote(hub, *options):
    hub.git("switch", "-q", "main")
    hub.git("merge", "-q", "--no-ff", "--no-commit", *options, "nightly")


def test_a_clean_promotion_does_not_stop_the_release(hub):
    hub.push("nightly", "revert: the app", {"app.txt": "one\n"})
    _promote(hub)
    hub.commit("chore: promote nightly to main", {})
    release = hub.next_release()
    result = hub.run(release)
    assert result == (0, "", [MOVE.format(release), f"POST {BUILD}"])


@pytest.mark.parametrize("conflict", [False, True], ids=["left out in the merge", "lost in a conflict solved by hand"])
def test_a_promotion_that_leaves_out_work_of_nightly_waits_for_a_person(hub, conflict):
    hub.push("nightly", "feat: being tested", {**WORK, **({"version.txt": "1.0.0-nightly\n"} if conflict else {})})
    _promote(hub, *(["-X", "ours"] if conflict else []))
    hub.commit("chore: promote nightly to main", {} if conflict else {"app.txt": "one\ntwo\nthree\n"})
    release = hub.next_release()
    before = hub.nightly()
    code, stopped, calls = hub.run(release)
    assert (code, calls, hub.nightly()) == (1, _opened(release, "v1.1.1"), before)
    assert "main has a change made by hand (chore: promote nightly to main)" in stopped


def test_a_pull_request_that_cannot_be_opened_is_named_with_the_reason(hub):
    hub.push("main", "fix: a hotfix", {"fix.txt": "fixed\n"})
    release = hub.next_release()
    hub.set(down={"POST pulls": 1})
    result = hub.run(release)
    assert result[:2] == (1, "v1.1.1 is not in nightly, which is unchanged: main has a change made by hand (fix: a hotfix). "
                             "The pull request for it could not be opened (Server Error (HTTP 422)). Re-run this job.")


def test_a_push_to_main_that_is_no_release_changes_nothing(hub):
    commit = hub.push("main", "chore(deps): a new digest", {"app.txt": "two\n"}, "renovate[bot]")
    before = hub.nightly()
    result = hub.run(commit)
    assert result == (0, "", [])
    assert hub.nightly() == before


@pytest.mark.parametrize("event,branch", [("workflow_dispatch", "nightly"), ("push", "nightly"), ("workflow_dispatch", "main")])
def test_the_build_it_started_and_any_run_but_a_push_to_main_starts_no_build_again(hub, event, branch):
    hub.run()
    assert hub.nightly()[0][0] == hub.release
    result = hub.run(event=event, branch=branch)
    assert result == (0, "", [])


def test_a_pull_request_and_branch_left_by_an_earlier_cut_of_the_release_are_not_taken_for_it(hub):
    hub.push("nightly", "feat: being tested", WORK)
    old = _branch(hub.release)
    hub.git("push", "-q", "../o.git", f"{hub.release}:refs/heads/{old}")
    hub.set(pulls=[{"number": 7, "state": "open", "head": old, "base": "nightly"}])
    again = hub.push("main", "chore(deps): a new digest", {"fix.txt": "fixed\n"}, "renovate[bot]")
    hub.git("push", "-q", "-f", "../o.git", f"{again}:refs/tags/v1.1.0")
    hub.set(checked=[hub.release, again])
    result = hub.run(again)
    assert result == (0, "", [*_opened(again), MERGE.format(again).replace("pulls/7", "pulls/8"), f"DELETE git/refs/heads/{_branch(again)}", f"POST {BUILD}"])
    commits, files = hub.nightly()
    assert again in commits
    assert (files["fix.txt"], files["new.txt"]) == ("fixed", "being tested")


@pytest.mark.parametrize("moved", [False, True], ids=["nightly did not move", "nightly moved"])
def test_it_waits_for_a_required_check_that_still_runs_and_starts_none_again(hub, moved):
    if moved:
        hub.push("nightly", "feat: being tested", WORK)
    hub.set(refuse=2)
    code, stopped, calls = hub.run()
    assert (code, stopped, hub.sleeps, calls[-1]) == (0, "", ["30", "30"], f"POST {BUILD}")
    assert [call for call in calls if "approve" in call] == []
    assert hub.release in hub.nightly()[0]


def test_a_branch_that_wants_its_pull_requests_up_to_date_gets_an_updated_one_with_its_runs_approved(hub):
    work = hub.push("nightly", "feat: being tested", WORK)
    hub.set(strict=True)
    code, stopped, calls = hub.run()
    assert (code, stopped, calls[-1]) == (0, "", f"POST {BUILD}")
    assert [call.split()[1] for call in calls if "update-branch" in call or "approve" in call] == ["pulls/7/update-branch", "actions/runs/42/approve"]
    assert {work, hub.release} <= set(hub.nightly()[0])


def test_after_30_minutes_of_refusals_it_stops_with_the_last_reason_on_one_line(hub):
    hub.set(refuse=99, why='Repository rule violations found\n\nRequired status check "slow" is expected.\n')
    before = hub.nightly()
    code, stopped, calls = hub.run()
    assert (code, len(calls), len(hub.sleeps), hub.nightly()) == (1, 60, 60, before)
    assert stopped == ('v1.1.0 is not in nightly, which is unchanged: GitHub refused it for 30 minutes '
                       '(Repository rule violations found  Required status check "slow" is expected.  (HTTP 422)). Re-run this job.')


def test_a_move_that_only_the_last_try_got_through_counts(hub):
    hub.set(refuse=59)
    result = hub.run()
    assert (result[0], result[1], result[2][-1]) == (0, "", f"POST {BUILD}")
    assert hub.nightly()[0][0] == hub.release


def test_a_comparison_that_goes_down_while_the_job_waits_stops_it(hub):
    hub.set(refuse=1, fails_later=f"GET compare/nightly...{hub.release}")
    before = hub.nightly()
    result = hub.run()
    assert result[:2] == (1, "Could not compare nightly with v1.1.0, so nightly may not have it. Re-run this job.")
    assert hub.nightly() == before


def test_a_re_run_after_the_release_is_in_nightly_starts_the_build_again(hub):
    hub.set(down={f"POST {BUILD.split()[0]}": 3})
    result = hub.run()
    assert result[:2] == (1, "nightly has v1.1.0, but its image build did not start. Re-run this job.")
    result = hub.run()
    assert result == (0, "", [f"POST {BUILD}"])


@pytest.mark.parametrize("endpoint,said", [
    ("git/matching-refs/tags/v", "Could not read the release tags, so nightly did not get this commit. Re-run this job."),
    ("compare/nightly...{}", "Could not compare nightly with v1.1.0, so nightly did not get it. Re-run this job."),
])
def test_a_read_that_fails_once_is_made_again_and_one_that_fails_three_times_stops_the_job(hub, endpoint, said):
    endpoint = f"GET {endpoint.format(hub.release)}"
    before = hub.nightly()
    hub.set(down={endpoint: 3})
    result = hub.run()
    assert result == (1, said, [])
    assert hub.nightly() == before
    hub.set(down={endpoint: 1})
    result = hub.run()
    assert (result[0], hub.sleeps, hub.nightly()[0][0]) == (0, ["5"], hub.release)
