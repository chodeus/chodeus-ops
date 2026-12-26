"""The release-line guard's step, run in bash on temporary git repositories with a stand-in `docker`; its pauses, run in process."""
import json

import pytest
import yaml
from test_release_line import ACTION_DIR, CALLS, A, B, C, _act, _act_without_waiting, _answer, _commit

GUARD = ACTION_DIR / "guard"
IMAGE = "ghcr.io/chodeus/example"
# What `docker buildx imagetools inspect` prints, stdout then stderr, for a tag the registry does not have.
NO_TAG = ("", f"ERROR: {IMAGE}:latest: not found\n")


def _built_from(*commits):
    """What the registry answers for an image built from these commits, one to a platform; one commit: an image of one platform."""
    images = {f"linux/{arch}": {"architecture": arch, "os": "linux", "config": {"Labels": {"org.opencontainers.image.revision": commit}}}
              for arch, commit in zip(("amd64", "arm64"), commits)}
    return json.dumps(images if len(images) > 1 else images["linux/amd64"])


def _releases(tmp_path):
    """An origin with two releases; return their commits, the earlier first."""
    origin = tmp_path / "origin"
    return (_commit(origin, {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.0.0"),
            _commit(origin, {"BASE_IMAGE": "alpine:3.25" + A, "APP_VERSION": "2"}, tag="v1.1.0"))


@pytest.mark.parametrize("platforms", [1, 2])
def test_a_build_of_the_commit_latest_was_built_from_may_move_it(tmp_path, platforms):
    earlier, _ = _releases(tmp_path)
    _answer(tmp_path, "docker", _built_from(*[earlier] * platforms))
    run, outputs = _act(tmp_path, action=GUARD, at=earlier, image=IMAGE, build_args=f"BASE_IMAGE=alpine:3.25{A}")
    assert (run.returncode, run.stdout, outputs) == (0, "", {"latest": "true"})


def test_a_build_of_a_later_commit_may_move_latest(tmp_path):
    earlier, later = _releases(tmp_path)
    _answer(tmp_path, "docker", _built_from(earlier, earlier))
    run, outputs = _act(tmp_path, action=GUARD, at=later, image=IMAGE)
    assert (run.returncode, run.stdout, outputs) == (0, "", {"latest": "true"})


def test_a_build_of_an_earlier_commit_leaves_latest_where_it_is(tmp_path):
    earlier, later = _releases(tmp_path)
    _answer(tmp_path, "docker", _built_from(later, later))
    run, outputs = _act(tmp_path, action=GUARD, at=earlier, image=IMAGE)
    assert (run.returncode, outputs) == (0, {"latest": "false"})
    assert run.stdout == (f"::warning::{IMAGE}:latest was built from {later}, and this build ({earlier}) is not a later commit, "
                          "so the build leaves `latest` where it is.\n")


@pytest.mark.parametrize("image,answer", [
    pytest.param(IMAGE, NO_TAG[1], id="the name as given"),
    pytest.param("chodeus/example", "ERROR: docker.io/chodeus/example:latest: not found\n", id="a Docker Hub name, which buildx writes in full"),
    pytest.param(IMAGE, "WARNING: a line that buildx puts first\n" + NO_TAG[1], id="a line before the answer"),
])
def test_the_first_build_of_an_image_may_publish_latest(tmp_path, monkeypatch, image, answer):
    earlier, _ = _releases(tmp_path)
    monkeypatch.setitem(CALLS, "docker", CALLS["docker"].replace(IMAGE, image))
    _answer(tmp_path, "docker", "", answer, code=1)
    run, outputs = _act(tmp_path, action=GUARD, at=earlier, image=image)
    assert (run.returncode, run.stdout, outputs) == (0, "", {"latest": "true"})


@pytest.mark.parametrize("branch_has,build_args,latest", [
    pytest.param("alpine:3.25" + B, f"BASE_IMAGE=alpine:3.25{A}", "false", id="the value from before a new digest"),
    pytest.param("alpine:3.25" + B, "", "false", id="no value, after a new digest"),
    pytest.param("alpine:3.25" + B, f"SMOKE_ARG=passed\n  BASE_IMAGE=alpine:3.25{B}\n", "true", id="the new digest, among other arguments"),
    pytest.param("alpine:4.0" + C, f"BASE_IMAGE=alpine:3.25{A}", "true", id="its own value, while the branch is on a line that waits"),
    pytest.param("alpine:4.0" + C, f"BASE_IMAGE=alpine:4.0{C}", "false", id="a value from a line that waits"),
])
def test_only_a_build_with_the_base_images_the_branch_gives_now_may_move_latest(tmp_path, branch_has, build_args, latest):
    origin = tmp_path / "origin"
    release = _commit(origin, {"BASE_IMAGE": "alpine:3.25" + A}, tag="v1.0.0")
    _commit(origin, {"BASE_IMAGE": branch_has})
    if latest == "true":
        _answer(tmp_path, "docker", _built_from(release, release))
    run, outputs = _act(tmp_path, action=GUARD, at=release, image=IMAGE, build_args=build_args)
    behind = ("::warning::BASE_IMAGE: this build's value is not the one `main` gives the release now, so the build leaves `latest` "
              "where it is. A build started now takes that one.")
    assert (run.returncode, run.stdout.splitlines(), outputs) == (0, [] if latest == "true" else [behind], {"latest": latest})


@pytest.mark.parametrize("answer", [
    pytest.param(json.dumps({"architecture": "amd64", "config": {"Labels": None}}), id="no labels"),
    pytest.param(json.dumps({"architecture": "amd64", "config": {"Labels": {"maintainer": "someone"}}}), id="labels without a revision"),
    pytest.param(json.dumps({"architecture": "amd64", "config": {"Labels": {"org.opencontainers.image.revision": "HEAD"}}}), id="a label that is no commit id"),
    pytest.param(_built_from("a" * 40, "b" * 40), id="two platforms from two commits"),
    pytest.param("", id="no answer"),
    pytest.param("[]", id="a list"),
])
def test_a_latest_that_names_no_single_commit_stops_the_step(tmp_path, answer):
    earlier, _ = _releases(tmp_path)
    _answer(tmp_path, "docker", answer)
    run, outputs = _act(tmp_path, action=GUARD, at=earlier, image=IMAGE)
    assert (run.returncode, outputs) == (1, {})
    assert run.stdout == (f"::error::{IMAGE}:latest names no single commit in its `org.opencontainers.image.revision` label, "
                          "so the order of the two builds is unknown.\n")


def test_a_latest_from_a_commit_the_checkout_does_not_have_stops_the_step(tmp_path):
    earlier, _ = _releases(tmp_path)
    _answer(tmp_path, "docker", _built_from("f" * 40, "f" * 40))
    run, outputs = _act(tmp_path, action=GUARD, at=earlier, image=IMAGE)
    assert (run.returncode, outputs) == (1, {})
    assert run.stdout == (f"::error::{IMAGE}:latest was built from {'f' * 40}, which this checkout does not have, "
                          "so the order of the two builds is unknown.\n")


@pytest.mark.parametrize("fetch_options,given,error", [
    ((), {"branch": "trunk"}, "This checkout has no branch `trunk` of origin: set the `branch` input."),
    ((), {"dockerfile": "deploy/Dockerfile"}, "The release ({built}) has no deploy/Dockerfile."),
    (("--depth=1",), {}, "This checkout is shallow: give actions/checkout `fetch-depth: 0`."),
])
def test_an_input_the_checkout_cannot_answer_stops_the_guard(tmp_path, fetch_options, given, error):
    _, built = _releases(tmp_path)
    run, outputs = _act(tmp_path, *fetch_options, action=GUARD, image=IMAGE, **given)
    assert (run.returncode, run.stdout, outputs) == (1, f"::error::{error.format(built=built)}\n", {})


@pytest.mark.parametrize("refused", [
    pytest.param("ERROR: failed to authorize: failed to fetch anonymous token: unexpected status from GET request to https://ghcr.io/token: 403 Forbidden",
                 id="the registry refuses the read"),
    pytest.param(f"ERROR: {IMAGE}@sha256:{'0' * 64}: not found", id="the tag is there, a part of the image is not"),
])
def test_a_registry_that_does_not_answer_in_three_tries_stops_the_step(tmp_path, monkeypatch, capsys, refused):
    earlier, _ = _releases(tmp_path)
    _answer(tmp_path, "docker", "", refused + "\n", 1)
    failed = f"Could not read {IMAGE}:latest: {refused}"
    done, calls = _act_without_waiting(tmp_path, monkeypatch, capsys, action=GUARD, at=earlier, image=IMAGE), (tmp_path / "docker.calls").read_text().count("call")
    assert (done, calls) == ((1, [f"::notice::{failed} (the next try is in 5 seconds)", f"::notice::{failed} (the next try is in 15 seconds)",
                                  f"::error::{failed}"], [5, 15], {}), 3)


def test_the_guard_declares_the_output_the_step_writes(tmp_path):
    earlier, _ = _releases(tmp_path)
    _answer(tmp_path, "docker", *NO_TAG, code=1)
    _, outputs = _act(tmp_path, action=GUARD, at=earlier, image=IMAGE)
    action = yaml.safe_load((GUARD / "action.yml").read_text())
    assert {name: spec["value"] for name, spec in action["outputs"].items()} == {
        name: f"${{{{ steps.{action['runs']['steps'][0]['id']}.outputs.{name} }}}}" for name in outputs}
