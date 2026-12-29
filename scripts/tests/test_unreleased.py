"""The weekly check for changes that wait for a release: the workflow's own step on real git repositories, with a stand-in `gh`."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from test_docker_build import GIT_ENV, _git, _worked, _written

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import unreleased  # noqa: E402

JOBS = yaml.safe_load((ROOT / ".github/workflows/weekly-digest.yml").read_text())["jobs"]
FIND = next(step for step in JOBS["unreleased"]["steps"] if step.get("id") == "find")
# Answers the one GraphQL call from a file, after as many dropped connections as `drops` has lines.
GH = """#!/usr/bin/env bash
[ "$1 $2 $3" = "api graphql --paginate" ] || { echo "unexpected call: $*" >&2; exit 64; }
if [ -s "$ANSWERS/drops" ]; then sed -i.bak 1d "$ANSWERS/drops"; echo "connection reset by peer" >&2; exit 1; fi
cat "$ANSWERS/repos"
"""
OLD, NEW = (f"alpine:3.24@sha256:{digit * 64}" for digit in "ab")
DOCKERFILE = "ARG BASE_IMAGE={}\nFROM ${{BASE_IMAGE}}\nRUN {}\n"
NO_PULL = "No release pull request is open. A commit with `Release-As: X.Y.Z` in its message opens one."


def _commit(origin, title, files, days=30):
    """One commit, `days` old, that writes these files; None removes one."""
    for name, text in files.items():
        path = origin / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text) if text is not None else path.unlink()
    _git(origin, "add", "-A")
    when = f"{int(time.time()) - days * 86400 - 60} +0000"
    subprocess.run(["git", "commit", "-q", "-m", title], cwd=origin, env={**os.environ, **GIT_ENV, "GIT_COMMITTER_DATE": when}, check=True)


def _repo(tmp_path, name="app", pull=None, **node):
    """A repository released as v1.0.0, and its node as GitHub gives it."""
    origin = tmp_path / name
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _commit(origin, "chore(main): release 1.0.0", {"Dockerfile": DOCKERFILE.format(OLD, "true"), "quoted/Dockerfile": DOCKERFILE.format(f'"{OLD}"', "true"),
                                                   "app.py": "0", "README.md": "0"}, days=60)
    _git(origin, "tag", "v1.0.0")
    pulls = [{"number": pull, "url": f"https://example.invalid/pull/{pull}"}] if pull else []
    return origin, {"name": name, "url": origin.as_uri(), "defaultBranchRef": {"name": "main"}, "latestRelease": {"tagName": "v1.0.0"},
                    "config": {"oid": "1"}, "pullRequests": {"nodes": pulls}, **node}


@pytest.fixture
def check(tmp_path, monkeypatch):
    """Answers with these nodes and gives the environment of the step."""
    def answer(*nodes, drops=0):
        tools = tmp_path / "bin"
        tools.mkdir()
        (tools / "gh").write_text(GH)
        (tools / "gh").chmod(0o755)
        (tmp_path / "repos").write_text("".join(json.dumps(node) + "\n" for node in nodes))
        (tmp_path / "drops").write_text("\n" * drops)
        (tmp_path / "output").touch()
        for name, value in {**GIT_ENV, "ANSWERS": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "output"),
                            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}.items():
            monkeypatch.setenv(name, value)
    return answer


def _text(tmp_path):
    """The text that the step hands to the post, once its title is checked against it."""
    subprocess.run(["bash", "-c", FIND["run"]], cwd=ROOT, check=True, capture_output=True)
    out = _written(tmp_path / "output")
    assert out["title"] == ("📦 Changes wait for a release" if out["text"] else "")
    return out["text"]


def _in_process(tmp_path, monkeypatch, capsys):
    """The script's exit code, the lines it printed and its outputs, with no wait between its tries."""
    monkeypatch.setattr("release_line.PAUSES", (0, 0))
    monkeypatch.setattr(sys, "argv", ["unreleased.py", "--owner", "chodeus"])
    code = unreleased.main()
    return code, capsys.readouterr().out.splitlines(), _written(tmp_path / "output")


@pytest.mark.parametrize("pull,way", [(None, NO_PULL), (7, "To release: merge [#7](https://example.invalid/pull/7).")])
def test_a_change_that_waits_a_week_is_posted_with_the_way_to_release_it(tmp_path, check, pull, way):
    origin, node = _repo(tmp_path, pull=pull)
    _commit(origin, "fix: a thing (#5)", {"app.py": "1"}, days=7)
    check(node)
    assert _text(tmp_path) == (f"**app**: [1 change since v1.0.0]({node['url']}/compare/v1.0.0...main), the oldest 7 days old\n"
                               f"• fix: a thing (#5)\n{way}")


def test_a_change_of_under_a_week_is_not_posted(tmp_path, check):
    origin, node = _repo(tmp_path)
    _commit(origin, "fix: a thing", {"app.py": "1"}, days=6)
    check(node)
    assert _text(tmp_path) == ""


@pytest.mark.parametrize("files", [
    {".github/workflows/ci.yml": "1"}, {".coderabbit.yaml": "1"}, {"docs/guide.html": "1"}, {"README.md": "1"}, {"tests/test_app.py": "1"},
    {"web/page.test.tsx": "1"}, {"web/src/test/setup.js": "1", "lib/fixtures/a.json": "1"}, {"renovate.json": "1"}, {"release-please-config.json": "1"}, {"requirements-dev.txt": "1"},
    {"test_smoke.py": "1", "ruff.toml": "1"}, {"compose.yaml": "1", "docker-compose.dev.yml": "1"}, {"app.xml": "1", "logo.png": "1", "unraid/app.xml": "1"},
    {"Dockerfile": DOCKERFILE.format(NEW, "true")}, {"Dockerfile": DOCKERFILE.format(NEW, "true"), "README.md": "1"},
    {"quoted/Dockerfile": DOCKERFILE.format(f'"{NEW}"', "true")}, {"Dockerfile": "# A note.\n" + DOCKERFILE.format(OLD, "true").replace("\n", "\n  # Another.\n", 1)},
    {"Dockerfile": DOCKERFILE.format(OLD, "true") + "\n# The last line.\n"},
], ids=lambda files: "+".join(files))
def test_a_change_that_no_release_has_to_bring_is_not_posted(tmp_path, check, files):
    origin, node = _repo(tmp_path)
    _commit(origin, "chore: a thing", files)
    check(node)
    assert _text(tmp_path) == ""


@pytest.mark.parametrize("files", [
    {"requirements.txt": "1"}, {"app/docs.py": "1", "app/latest_run.py": "1"}, {".dockerignore": "1"}, {"web/logo.png": "1"}, {"app.py": None}, {"deploy/Dockerfile": DOCKERFILE.format(OLD, "true")},
    {"Dockerfile": DOCKERFILE.format("alpine:4.0", "true")}, {"Dockerfile": DOCKERFILE.format(NEW, "false")},
    {"Dockerfile": DOCKERFILE.format(NEW, "true"), "app.py": "1"}, {"Dockerfile": "# syntax=docker/dockerfile:1\n" + DOCKERFILE.format(OLD, "true")},
], ids=["a library", "files named much like docs and tests", "what the build leaves out", "a picture of the app", "a removed file", "a new Dockerfile", "a new major base", "a new step with a new base", "code with a new base", "a new Dockerfile syntax"])
def test_a_change_that_only_a_release_brings_is_posted(tmp_path, check, files):
    origin, node = _repo(tmp_path)
    _commit(origin, "chore: a thing", files)
    check(node)
    assert "• chore: a thing\n" in _text(tmp_path)


def test_changes_that_cancel_out_are_not_posted(tmp_path, check):
    origin, node = _repo(tmp_path)
    _commit(origin, "fix: a thing", {"app.py": "1"})
    _commit(origin, "revert: a thing", {"app.py": "0"})
    check(node)
    assert _text(tmp_path) == ""


def test_an_odd_title_and_an_odd_file_name_are_read_whole(tmp_path, check):
    origin, node = _repo(tmp_path)
    _commit(origin, "fix: one\u2028title", {"app.py": "1"})
    _commit(origin, "docs: a page", {"docs/café \"1\".html": "1"})
    check(node)
    # _written breaks a line at U+2028 too.
    assert _text(tmp_path).splitlines()[1:-1] == ["• fix: one", "title"]


def test_the_post_counts_every_waiting_change_and_names_the_oldest_three(tmp_path, check):
    origin, node = _repo(tmp_path)
    for age in range(16, 9, -1):
        _commit(origin, f"fix: {age} " + "x" * 100, {"app.py": str(age)}, days=age)
    _commit(origin, "fix: new", {"app.py": "new"}, days=0)
    check(node)
    lines = _text(tmp_path).splitlines()
    assert "[8 changes since v1.0.0]" in lines[0] and lines[0].endswith("the oldest 16 days old")
    assert lines[1:-1] == [*(f"• fix: {age} {'x' * 81}…" for age in range(16, 13, -1)), "• and 5 more"]


def test_a_change_that_came_in_with_a_merge_commit_is_posted_by_its_own_title(tmp_path, check):
    origin, node = _repo(tmp_path)
    _git(origin, "checkout", "-q", "-b", "nightly")
    _commit(origin, "fix: from nightly", {"app.py": "1"}, days=9)
    _git(origin, "checkout", "-q", "main")
    _git(origin, "merge", "-q", "--no-ff", "-m", "Merge nightly", "nightly")
    check(node)
    assert [line for line in _text(tmp_path).splitlines() if line[0] == "•"] == ["• fix: from nightly"]


def test_only_a_repository_that_release_please_releases_is_read(tmp_path, check):
    origin, node = _repo(tmp_path)
    _commit(origin, "fix: a thing", {"app.py": "1"})
    gone = {**node, "url": (tmp_path / "gone").as_uri()}
    check({**gone, "name": "plugin", "config": None}, {**gone, "name": "new", "latestRelease": None}, {**gone, "name": "sbam"}, node)
    assert _text(tmp_path).startswith("**app**: [1 change since")


def test_a_repository_that_cannot_be_read_is_named_before_those_that_wait(tmp_path, check, monkeypatch, capsys):
    origin, node = _repo(tmp_path)
    _commit(origin, "fix: a thing", {"app.py": "1"})
    check({**node, "name": "lost", "url": (tmp_path / "gone").as_uri()}, node)
    home = os.getcwd()
    code, said, out = _in_process(tmp_path, monkeypatch, capsys)
    first, _, rest = out["text"].partition("\n\n")
    assert (code, first, os.getcwd()) == (0, "⚠️ lost could not be read, so changes may wait there.", home)
    assert out["title"] == "📦 Changes wait for a release"
    assert rest.startswith("**app**: [1 change since")
    assert [line.split(":")[2] for line in said] == ["notice", "notice", "warning", "notice"]


def test_a_release_whose_tag_is_gone_counts_as_unread_not_as_nothing_waiting(tmp_path, check, monkeypatch, capsys):
    _, node = _repo(tmp_path, latestRelease={"tagName": "v9.9.9"})
    check(node)
    assert _in_process(tmp_path, monkeypatch, capsys)[2] == {
        "title": "📦 Not every repository was checked for waiting changes", "text": "⚠️ app could not be read, so changes may wait there."}


def test_a_release_ahead_of_the_branch_leaves_nothing_waiting(tmp_path, check):
    origin, node = _repo(tmp_path, latestRelease={"tagName": "v1.1.0"})
    _commit(origin, "fix: a thing", {"app.py": "1"})
    _git(origin, "tag", "v1.1.0")
    _git(origin, "reset", "-q", "--hard", "v1.0.0")
    check(node)
    assert _text(tmp_path) == ""


def test_a_dropped_read_of_the_list_is_tried_again(tmp_path, check, monkeypatch, capsys):
    origin, node = _repo(tmp_path)
    _commit(origin, "fix: a thing", {"app.py": "1"})
    check(node, drops=2)
    code, _, out = _in_process(tmp_path, monkeypatch, capsys)
    assert (code, out["text"].splitlines()[1]) == (0, "• fix: a thing")


@pytest.mark.parametrize("drops,error", [
    (3, "Could not read the repositories of chodeus: connection reset by peer"),
    (0, "No repository of chodeus has a release-please config and a release, so nothing was checked."),
])
def test_a_list_that_is_unread_or_empty_fails_the_job(tmp_path, check, monkeypatch, capsys, drops, error):
    check(drops=drops)
    code, said, out = _in_process(tmp_path, monkeypatch, capsys)
    assert (code, said[-1], out) == (1, f"::error::{error}", {})


@pytest.mark.parametrize("result,text,posts,status,starts", [
    ("success", "", "false", "warning", ""), ("success", "**app**", "true", "warning", "**app**"),
    ("failure", "", "true", "failure", "This week nothing says"),
])
def test_the_reminder_goes_out_for_waiting_changes_and_for_a_failed_check_alone(result, text, posts, status, starts):
    job, known = JOBS["remind"], {"needs.unreleased.result": result, "needs.unreleased.outputs.text": text, "needs.unreleased.outputs.title": "a title"}
    assert job["if"].startswith("${{ always() && (")
    given = {name: _worked(value, known) for name, value in job["with"].items()}
    assert _worked(job["if"].replace("always() && ", ""), known) == posts
    assert (given["status"], given["description"][:len(starts)]) == (status, starts)
    assert given["title"] == ("📦 The check for changes that wait for a release failed" if result == "failure" else "a title")
