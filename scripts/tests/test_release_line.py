"""The release-line action's step, run in bash on temporary git repositories with a stand-in `gh`; its time limit and pauses, run in process."""
import json
import os
import re
import runpy
import subprocess
import time
from pathlib import Path

import pytest
import yaml

ACTION_DIR = Path(__file__).resolve().parents[2] / ".github/actions/release-line"
ACTION = yaml.safe_load((ACTION_DIR / "action.yml").read_text())
STEP = ACTION["runs"]["steps"][0]
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_COMMITTER_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
# The one call each tool gets from a step.
CALLS = {"gh": "api repos/chodeus/example/releases/latest",
         "docker": "buildx imagetools inspect ghcr.io/chodeus/example:latest --format {{json .Image}}"}
# A tool that answers its one call from the files a test wrote, after `<tool>.drops` dropped connections; any other call fails the step.
STAND_IN = """#!/usr/bin/env bash
tool=$(basename "$0")
if [ "$*" != "$(cat "$ANSWERS/$tool.call")" ] || [ ! -f "$ANSWERS/$tool.code" ]; then
  echo "unexpected $tool call: $*" >&2
  exit 64
fi
echo call >> "$ANSWERS/$tool.calls"
if [ "$(wc -l < "$ANSWERS/$tool.calls")" -le "$(cat "$ANSWERS/$tool.drops")" ]; then
  echo "connection reset by peer" >&2
  exit 1
fi
cat "$ANSWERS/$tool.out"
cat "$ANSWERS/$tool.err" >&2
exit "$(cat "$ANSWERS/$tool.code")"
"""
# What `gh api` prints, stdout then stderr, for a repository with no release.
NO_RELEASE = ('{"message":"Not Found","documentation_url":"https://docs.github.com/rest/releases/releases'
              '#get-the-latest-release","status":"404"}', "gh: Not Found (HTTP 404)\n")
A, B, C = (f"@sha256:{digit * 64}" for digit in "abc")


def _answer(tmp_path, tool, out, err="", code=0, drops=0):
    for name, text in (("out", out), ("err", err), ("code", str(code)), ("drops", str(drops))):
        (tmp_path / f"{tool}.{name}").write_text(text)


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV},
                          capture_output=True, text=True, check=True).stdout.strip()


def _commit(origin, images, tag=None, path="Dockerfile", text=None):
    """One commit on the origin's default branch: the Dockerfile with these base images, as the callers write it, or `text`."""
    if not origin.exists():
        origin.mkdir()
        _git(origin, "init", "-q", "-b", "main")
    args = "".join(f"ARG {name}={value}\n" for name, value in images.items())
    (origin / path).parent.mkdir(parents=True, exist_ok=True)
    (origin / path).write_text(text or f"# syntax=docker/dockerfile:1\n{args}FROM --platform=$BUILDPLATFORM ${{BASE_IMAGE}} AS fetch\n"
                               "ARG TARGETARCH\nARG LATER_IMAGE=never:1\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "change")
    if tag:
        _git(origin, "tag", "-a", "-m", "release", tag)
    return _git(origin, "rev-parse", "HEAD")


def _stage(tmp_path, *fetch_options, action=ACTION_DIR, at="origin/main", **inputs):
    """The checkout actions/checkout makes of the origin at `at`, the step of `action`, its output file, and the environment it gets."""
    spec = yaml.safe_load((action / "action.yml").read_text())
    assert set(inputs) <= set(spec["inputs"])
    work, out, tools = tmp_path / "work", tmp_path / "output", tmp_path / "bin"
    tools.mkdir()
    for tool, call in CALLS.items():
        (tools / tool).write_text(STAND_IN)
        (tools / tool).chmod(0o755)
        (tmp_path / f"{tool}.call").write_text(call)
    _git(tmp_path, "init", "-q", str(work))
    _git(work, "remote", "add", "origin", (tmp_path / "origin").as_uri())
    _git(work, "fetch", "-q", *fetch_options, "origin", "+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*")
    _git(work, "checkout", "-q", "--detach", at)
    known = {f"inputs.{name}": inputs.get(name, one.get("default", "")) for name, one in spec["inputs"].items()}
    known.update({"github.token": "a-token", "github.repository": "chodeus/example", "github.event.repository.default_branch": "main"})
    step = spec["runs"]["steps"][0]
    step_env = {key: next(filter(None, [known[name] for name in re.fullmatch(r"\$\{\{ (.+) \}\}", value)[1].split(" || ")]), "")
                for key, value in step["env"].items()}
    out.touch()
    return work, out, step, {**os.environ, **GIT_ENV, **step_env, "GITHUB_ACTION_PATH": str(action), "GITHUB_OUTPUT": str(out),
                             "ANSWERS": str(tmp_path), "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}


def _written(out):
    """A step's outputs as GitHub reads its file: `name=value` lines and `name<<delimiter` blocks."""
    found, lines = {}, out.read_text().splitlines()
    while lines:
        line = lines.pop(0)
        name, block, end = line.partition("<<")
        if block and "=" not in name:
            # GitHub fails a step whose block is never closed.
            assert end in lines, f"{name}: no line closes the block with {end}"
            close = lines.index(end)
            found[name], lines = "\n".join(lines[:close]), lines[close + 1:]
        else:
            name, _, found[name] = line.partition("=")
    return found


def _act(tmp_path, *fetch_options, **inputs):
    """Run the step as its action does; return the run and its outputs."""
    work, out, step, env = _stage(tmp_path, *fetch_options, **inputs)
    return subprocess.run(["bash", "-c", step["run"]], cwd=work, capture_output=True, text=True, check=False, env=env), _written(out)


def _act_without_waiting(tmp_path, monkeypatch, capsys, **inputs):
    """Run the step's script in process with its pauses only recorded; return its exit code, messages, pauses and outputs."""
    work, out, step, env = _stage(tmp_path, **inputs)
    script = Path(env["GITHUB_ACTION_PATH"], re.fullmatch(r'python3 "\$GITHUB_ACTION_PATH/(.+)"', step["run"])[1])
    sleep, pauses = time.sleep, []
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(work)
    monkeypatch.syspath_prepend(str(script.resolve().parent))
    # subprocess waits for a child through time.sleep too, a few milliseconds at a time: those waits stay real.
    monkeypatch.setattr(time, "sleep", lambda seconds: pauses.append(seconds) if seconds >= 1 else sleep(seconds))
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(str(script), run_name="__main__")
    return stop.value.code, capsys.readouterr().out.splitlines(), pauses, _written(out)


def test_a_repository_with_no_release_has_nothing_to_build(tmp_path):
    _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A})
    _answer(tmp_path, "gh", *NO_RELEASE, code=1)
    run, outputs = _act(tmp_path)
    assert (run.returncode, run.stdout) == (0, "::notice::This repository has no release yet (drafts and pre-releases do not count), "
                                               "so there is nothing to build.\n")
    assert outputs == {"tag": "", "version": "", "sha": "", "build_args": "", "build": "false"}


def test_the_newest_release_is_built_with_its_own_base_image_while_the_branch_has_not_moved(tmp_path):
    sha = _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.2.0")
    _answer(tmp_path, "gh", json.dumps({"tag_name": "v1.2.0", "name": "v1.2.0", "draft": False, "prerelease": False}))
    run, outputs = _act(tmp_path)
    assert (run.returncode, run.stdout) == (0, "")
    assert outputs == {"tag": "v1.2.0", "version": "1.2.0", "sha": sha, "build_args": f"BASE_IMAGE=alpine:3.25{A}", "build": "true"}


@pytest.mark.parametrize("released,later,built", [
    pytest.param("alpine:3.25" + A, ["alpine:3.25" + B], "alpine:3.25" + B, id="a new digest"),
    pytest.param("alpine:3.25" + A, ["alpine:3.25" + B, "alpine:3.25" + C], "alpine:3.25" + C, id="the newest of two digests"),
    pytest.param("alpine:3.25" + A, ["alpine:3.26" + B], "alpine:3.25" + A, id="a new alpine minor waits"),
    pytest.param("alpine:3.25.1" + A, ["alpine:3.25.2" + B], "alpine:3.25.2" + B, id="a new alpine patch"),
    pytest.param("alpine:3.25" + A, ["alpine:3.25" + B, "alpine:4.0" + C], "alpine:3.25" + B, id="a new major waits"),
    pytest.param("python:3.14-slim" + A, ["python:3.15-slim" + B], "python:3.14-slim" + A, id="a new python minor waits"),
    pytest.param("docker.io/library/python:3.14-slim" + A, ["docker.io/library/python:3.15-slim" + B],
                 "docker.io/library/python:3.14-slim" + A, id="python named with its registry waits too"),
    pytest.param("node:26.13.1-trixie-slim" + A, ["node:26.14.0-trixie-slim" + B], "node:26.14.0-trixie-slim" + B, id="a new node minor"),
    pytest.param("node:26.13.1-trixie-slim" + A, ["node:26.13.1-alpine" + B], "node:26.13.1-trixie-slim" + A, id="another suffix waits"),
    pytest.param("debian:trixie-slim" + A, ["debian:trixie-slim" + B, "debian:forky-slim" + C], "debian:trixie-slim" + B,
                 id="another named tag waits"),
    pytest.param("alpine:3.25" + A, ["ghcr.io/mirror/alpine:3.25" + B], "alpine:3.25" + A, id="another image name waits"),
])
def test_a_base_image_follows_the_default_branch_on_its_own_line_only(tmp_path, released, later, built):
    origin = tmp_path / "origin"
    _commit(origin, {"BASE_IMAGE": released}, tag="v1.0.0")
    for value in later:
        _commit(origin, {"BASE_IMAGE": value})
    run, outputs = _act(tmp_path, tag="v1.0.0")
    waits = f"::notice::BASE_IMAGE: `main` has {later[-1]}. The build of v1.0.0 keeps {built} until the next release."
    assert (run.returncode, run.stdout.splitlines()) == (0, [] if built == later[-1] else [waits])
    assert (outputs["build_args"], outputs["build"]) == (f"BASE_IMAGE={built}", "true")


@pytest.mark.parametrize("released,later,says,built", [
    pytest.param({}, {"BASE_IMAGE": "alpine:3.25" + B}, "::warning::Dockerfile of v1.0.0 has no `ARG <NAME>_IMAGE=<image>` line before its first FROM whose value "
                 "is a whole image name (one built from another ARG does not count), so its base images wait for the next release.", "", id="no base image is named"),
    pytest.param({"BASE_IMAGE": "alpine:3.25" + A}, {"RUNTIME_IMAGE": "alpine:3.25" + B}, "::notice::BASE_IMAGE: `main` has no such ARG. "
                 f"The build of v1.0.0 keeps alpine:3.25{A} until the next release.", f"BASE_IMAGE=alpine:3.25{A}", id="the branch renamed it"),
])
def test_a_release_whose_base_image_cannot_follow_the_branch_says_so(tmp_path, released, later, says, built):
    origin = tmp_path / "origin"
    _commit(origin, released, tag="v1.0.0")
    _commit(origin, later)
    run, outputs = _act(tmp_path, tag="v1.0.0")
    assert (run.returncode, run.stdout.splitlines()) == (0, [says])
    assert (outputs["build_args"], outputs["build"]) == (built, "true")


def test_only_a_plain_base_image_line_before_the_first_from_counts(tmp_path):
    text = ('# ARG OLD_IMAGE=old:1\r\nARG PYTHON_VERSION=3.14\r\narg BASE_IMAGE="alpine:3.25"  \r\n'
            "ARG TOOL_IMAGE=python:${PYTHON_VERSION}-slim\r\nfrom ${BASE_IMAGE}\r\nARG LATER_IMAGE=never:1\r\n")
    _commit(tmp_path / "origin", {}, tag="v1.0.0", text=text)
    run, outputs = _act(tmp_path, tag="v1.0.0")
    assert (run.returncode, run.stdout, outputs["build_args"]) == (0, "", "BASE_IMAGE=alpine:3.25")


def test_each_base_image_is_resolved_by_itself_in_a_dockerfile_that_is_not_at_the_root(tmp_path):
    origin, path = tmp_path / "origin", "deploy/docker/Dockerfile"
    _commit(origin, {"NODE_IMAGE": "node:26.13.1-trixie-slim" + A, "BASE_IMAGE": "python:3.14-slim" + A}, tag="v2.0.0", path=path)
    _commit(origin, {"NODE_IMAGE": "node:26.14.0-trixie-slim" + B, "BASE_IMAGE": "python:3.15-slim" + B}, path=path)
    run, outputs = _act(tmp_path, tag="v2.0.0", dockerfile=path)
    assert (run.returncode, outputs["build_args"]) == (0, f"BASE_IMAGE=python:3.14-slim{A}\nNODE_IMAGE=node:26.14.0-trixie-slim{B}")


def test_a_shallow_checkout_stops_the_step(tmp_path):
    origin = tmp_path / "origin"
    _commit(origin, {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.0.0")
    _commit(origin, {"BASE_IMAGE": "alpine:3.25" + B})
    run, outputs = _act(tmp_path, "--depth=1", tag="v1.0.0")
    assert (run.returncode, outputs) == (1, {})
    assert run.stdout == "::error::This checkout is shallow: give actions/checkout `fetch-depth: 0`.\n"


@pytest.mark.parametrize("out,err,code,shown", [
    ("", "error connecting to api.github.com\n", 1, "error connecting to api.github.com"),
    ('{"message":"API rate limit exceeded","status":"403"}', "gh: API rate limit exceeded (HTTP 403)\n", 1,
     "gh: API rate limit exceeded (HTTP 403)"),
    ('{"name":"v1.0.0"}', "", 0, '{"name":"v1.0.0"}'),
])
def test_a_release_lookup_that_names_no_tag_in_three_tries_stops_the_step(tmp_path, monkeypatch, capsys, out, err, code, shown):
    _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.0.0")
    _answer(tmp_path, "gh", out, err, code)
    failed = f"Could not read the newest release of chodeus/example: {shown}"
    done, calls = _act_without_waiting(tmp_path, monkeypatch, capsys), (tmp_path / "gh.calls").read_text().count("call")
    assert (done, calls) == ((1, [f"::notice::{failed} (the next try is in 5 seconds)", f"::notice::{failed} (the next try is in 15 seconds)",
                                  f"::error::{failed}"], [5, 15], {}), 3)


def test_a_release_lookup_that_answers_on_its_third_try_is_used(tmp_path, monkeypatch, capsys):
    sha = _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.2.0")
    _answer(tmp_path, "gh", json.dumps({"tag_name": "v1.2.0"}), drops=2)
    failed = "::notice::Could not read the newest release of chodeus/example: connection reset by peer"
    done = _act_without_waiting(tmp_path, monkeypatch, capsys)
    assert done == (0, [f"{failed} (the next try is in 5 seconds)", f"{failed} (the next try is in 15 seconds)"], [5, 15],
                    {"tag": "v1.2.0", "version": "1.2.0", "sha": sha, "build_args": f"BASE_IMAGE=alpine:3.25{A}", "build": "true"})


def test_a_release_lookup_that_does_not_answer_is_tried_again(tmp_path, monkeypatch, capsys):
    sha = _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.2.0")
    _answer(tmp_path, "gh", json.dumps({"tag_name": "v1.2.0"}))
    answer, hung = subprocess.run, []

    def hang_once(cmd, **options):
        if cmd[0] != "gh" or hung:
            return answer(cmd, **options)
        hung.append(cmd)
        raise subprocess.TimeoutExpired(cmd, options["timeout"])
    monkeypatch.setattr(subprocess, "run", hang_once)
    done = _act_without_waiting(tmp_path, monkeypatch, capsys)
    assert done == (0, ["::notice::Command '('gh', 'api', 'repos/chodeus/example/releases/latest')' timed out after 120 seconds "
                        "(the next try is in 5 seconds)"], [5],
                    {"tag": "v1.2.0", "version": "1.2.0", "sha": sha, "build_args": f"BASE_IMAGE=alpine:3.25{A}", "build": "true"})


NOTHING = "::notice::This push changed no base image that the build of v1.0.0 takes, so there is nothing to build."
WAITS = f"::notice::BASE_IMAGE: `main` has alpine:4.0{C}. The build of v1.0.0 keeps alpine:3.25{B} until the next release."


@pytest.mark.parametrize("pushed,before,built,says", [
    pytest.param({"BASE_IMAGE": "alpine:3.25" + B, "APP_VERSION": "2"}, None, "alpine:3.25" + B, [NOTHING], id="another line of the Dockerfile"),
    pytest.param({"BASE_IMAGE": "alpine:4.0" + C}, None, "alpine:3.25" + B, [WAITS, NOTHING], id="a base image on a line that waits"),
    pytest.param({"BASE_IMAGE": "alpine:3.25" + C}, None, "alpine:3.25" + C, [], id="a new digest"),
    pytest.param({"BASE_IMAGE": "alpine:3.25" + B, "APP_VERSION": "2"}, "0" * 40, "alpine:3.25" + B, [],
                 id="another line, from a commit the checkout does not have"),
])
def test_a_push_is_built_unless_it_is_known_to_have_changed_no_base_image_the_build_takes(tmp_path, pushed, before, built, says):
    origin = tmp_path / "origin"
    sha = _commit(origin, {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.0.0")
    earlier = _commit(origin, {"BASE_IMAGE": "alpine:3.25" + B})
    _commit(origin, pushed)
    _answer(tmp_path, "gh", json.dumps({"tag_name": "v1.0.0"}))
    run, outputs = _act(tmp_path, before=before or earlier)
    assert (run.returncode, run.stdout.splitlines()) == (0, says)
    assert outputs == {"tag": "v1.0.0", "version": "1.0.0", "sha": sha, "build_args": f"BASE_IMAGE={built}",
                       "build": str(NOTHING not in says).lower()}


def test_a_push_that_brings_the_release_itself_is_built(tmp_path):
    origin = tmp_path / "origin"
    before = _commit(origin, {"BASE_IMAGE": "alpine:3.25" + A})
    sha = _commit(origin, {"BASE_IMAGE": "alpine:3.25" + A, "APP_VERSION": "2"}, tag="v1.0.0")
    _answer(tmp_path, "gh", json.dumps({"tag_name": "v1.0.0"}))
    run, outputs = _act(tmp_path, before=before)
    assert (run.returncode, run.stdout) == (0, "")
    assert outputs == {"tag": "v1.0.0", "version": "1.0.0", "sha": sha, "build_args": f"BASE_IMAGE=alpine:3.25{A}", "build": "true"}


def test_a_release_that_the_run_names_is_built_whatever_its_push_changed(tmp_path):
    origin = tmp_path / "origin"
    sha = _commit(origin, {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.0.0")
    before = _commit(origin, {"BASE_IMAGE": "alpine:3.25" + A, "APP_VERSION": "2"})
    _commit(origin, {"BASE_IMAGE": "alpine:3.25" + A, "APP_VERSION": "3"})
    run, outputs = _act(tmp_path, tag="v1.0.0", before=before)
    assert (run.returncode, run.stdout) == (0, "")
    assert outputs == {"tag": "v1.0.0", "version": "1.0.0", "sha": sha, "build_args": f"BASE_IMAGE=alpine:3.25{A}", "build": "true"}


@pytest.mark.parametrize("given,error", [
    ({"tag": "v9.9.9"}, "This checkout has no tag `v9.9.9`."),
    ({"tag": "v1.0.0^"}, "`v1.0.0^` is not a tag name."),
    ({"tag": "v1.0.0", "dockerfile": "deploy/Dockerfile"}, "The release ({sha}) has no deploy/Dockerfile."),
    ({"tag": "v1.0.0", "branch": "trunk"}, "This checkout has no branch `trunk` of origin: set the `branch` input."),
    ({"before": "main"}, "`main` is not a commit id: `before` takes `github.event.before`."),
])
def test_an_input_the_checkout_cannot_answer_stops_the_step(tmp_path, given, error):
    sha = _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.0.0")
    _answer(tmp_path, "gh", json.dumps({"tag_name": "v1.0.0"}))
    run, outputs = _act(tmp_path, **given)
    assert (run.returncode, outputs) == (1, {})
    assert run.stdout == f"::error::{error.format(sha=sha)}\n"


def test_a_command_that_does_not_answer_stops_the_step(monkeypatch, capsys):
    def hang(cmd, **options):
        raise subprocess.TimeoutExpired(cmd, options["timeout"])
    monkeypatch.setattr(subprocess, "run", hang)
    code, said = runpy.run_path(str(ACTION_DIR / "release_line.py"))["main"](), capsys.readouterr().out
    assert (code, said) == (1, "::error::Command '('git', 'rev-parse', '--is-shallow-repository')' timed out after 120 seconds\n")


def test_a_message_escapes_what_github_would_decode(tmp_path):
    origin = tmp_path / "origin"
    _commit(origin, {"BASE_IMAGE": "alpine:3.25"}, tag="v1.0.0")
    _commit(origin, {"BASE_IMAGE": "alpine:4.0%0A::error::x"})
    run, _ = _act(tmp_path, tag="v1.0.0")
    assert run.stdout == ("::notice::BASE_IMAGE: `main` has alpine:4.0%250A::error::x. "
                          "The build of v1.0.0 keeps alpine:3.25 until the next release.\n")


def test_the_action_declares_the_outputs_the_step_writes(tmp_path):
    _commit(tmp_path / "origin", {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.0.0")
    _, outputs = _act(tmp_path, tag="v1.0.0")
    assert {name: spec["value"] for name, spec in ACTION["outputs"].items()} == {
        name: f"${{{{ steps.{STEP['id']}.outputs.{name} }}}}" for name in outputs}


def test_an_output_block_that_was_never_closed_is_not_read_as_an_output(tmp_path):
    (tmp_path / "out").write_text("first=1\nrules<<EOF\ntype=sha\n")
    with pytest.raises(AssertionError, match="rules: no line closes the block with EOF"):
        _written(tmp_path / "out")
