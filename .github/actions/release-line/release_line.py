"""Names the release that `latest` is built from and the base images its build takes."""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from typing import Callable, TypeVar

ARG_LINE = re.compile(r"\s*(?i:ARG)\s+([A-Z0-9_]+_IMAGE)=([^\s$\\]+)\s*$")
FROM_LINE = re.compile(r"\s*FROM\s", re.I)
TAG_VERSION = re.compile(r"v?(\d+)(?:\.(\d+))?[\d.]*(.*)$")
# Images that wait for a release at a new minor version too: it brings another Python.
MINOR_HELD = ("python", "alpine")
# Seconds before the second and the third try of a remote read.
PAUSES = (5, 15)
T = TypeVar("T")


class Fail(Exception):
    """A stop that the step reports as its error."""


def run(*cmd: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)
    except subprocess.TimeoutExpired as hung:
        raise Fail(str(hung)) from hung


def git(*args: str) -> str:
    done = run("git", *args)
    if done.returncode:
        raise Fail(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def say(level: str, text: str) -> None:
    """Print one workflow command. GitHub decodes %, CR and LF in it, so they go out escaped."""
    for raw, escaped in (("%", "%25"), ("\r", "%0D"), ("\n", "%0A")):
        text = text.replace(raw, escaped)
    print(f"::{level}::{text}")


def patient(read: Callable[[], T]) -> T:
    """The answer of a remote read. One that fails or does not answer runs again after each pause; the last failure stands."""
    for pause in PAUSES:
        try:
            return read()
        except Fail as stop:
            say("notice", f"{stop} (the next try is in {pause} seconds)")
            time.sleep(pause)
    return read()


def base_args(commit: str, dockerfile: str) -> dict[str, str]:
    """The `ARG <NAME>_IMAGE=` values before the first FROM that are whole image names. Empty when the commit has no such file."""
    found: dict[str, str] = {}
    if not git("ls-tree", commit, "--", dockerfile):
        return found
    for text in git("show", f"{commit}:{dockerfile}").splitlines():
        if FROM_LINE.match(text):
            break
        arg = ARG_LINE.match(text)
        if arg:
            found[arg[1]] = arg[2].strip("\"'")
    return found


def line(reference: str) -> tuple[str | None, ...]:
    """The line a base image is on: its name, major and tag suffix, with its minor where that is held; a tag that is no version counts whole."""
    image = reference.split("@")[0]
    name, _, tag = image.rpartition(":")
    version = TAG_VERSION.match(tag)
    if not version:
        return (image,)
    major, minor, suffix = version.groups()
    return (name, major, minor if name.rsplit("/", 1)[-1] in MINOR_HELD else None, suffix)


def resolve(release: str, head: str, dockerfile: str) -> dict[str, str]:
    """Each base image of the release, at the newest value its line has from the release up to `head`."""
    own = base_args(release, dockerfile)
    args, waiting = dict(own), set(own)
    for commit in git("rev-list", "--first-parent", "--topo-order", f"{release}..{head}", "--", dockerfile).split():
        there = base_args(commit, dockerfile)
        for name in [n for n in waiting if n in there and line(there[n]) == line(own[n])]:
            args[name] = there[name]
            waiting.discard(name)
    return args


def pushed_nothing(release: str, before: str, dockerfile: str, args: dict[str, str]) -> bool:
    """Whether a push onto `before`, a commit that had the release already, left the release's base images as they were. No `before`: False."""
    if not before:
        return False
    if not re.fullmatch(r"[0-9a-f]{40}", before):
        raise Fail(f"`{before}` is not a commit id: `before` takes `github.event.before`.")
    # A commit this checkout does not have (a new branch, a forced push), or one that does not hold the release, filters nothing.
    if run("git", "merge-base", "--is-ancestor", release, before).returncode:
        return False
    return resolve(release, before, dockerfile) == args


def followed(release: str, branch: str, dockerfile: str) -> tuple[str, dict[str, str]]:
    """The commit origin's `branch` is at in this checkout, and the base images that branch gives the release now."""
    tip = run("git", "show-ref", "--verify", "-s", f"refs/remotes/origin/{branch}")
    if tip.returncode:
        raise Fail(f"This checkout has no branch `{branch}` of origin: set the `branch` input.")
    if not git("ls-tree", release, "--", dockerfile):
        raise Fail(f"The release ({release}) has no {dockerfile}.")
    head = tip.stdout.strip()
    return head, resolve(release, head, dockerfile)


def newest_release(repo: str) -> str | None:
    """The tag of the latest release (never a draft or a pre-release), or None when the repository has none."""
    done = run("gh", "api", f"repos/{repo}/releases/latest")
    try:
        body = json.loads(done.stdout)
    except ValueError:
        body = {}
    if done.returncode == 0 and body.get("tag_name"):
        return body["tag_name"]
    if done.returncode and body.get("status") == "404":
        return None
    raise Fail(f"Could not read the newest release of {repo}: {done.stderr.strip() or done.stdout.strip()[:200]}")


def report(tag: str, branch: str, dockerfile: str, args: dict[str, str], ahead: dict[str, str]) -> None:
    """Say which base images of the release do not follow the branch."""
    if not args:
        say("warning", f"{dockerfile} of {tag} has no `ARG <NAME>_IMAGE=<image>` line before its first FROM whose value is a whole image name "
                       "(one built from another ARG does not count), so its base images wait for the next release.")
    for name, value in sorted(args.items()):
        there = ahead.get(name)
        if there is None or line(there) != line(value):
            say("notice", f"{name}: `{branch}` has {there or 'no such ARG'}. The build of {tag} keeps {value} until the next release.")


def plan() -> dict[str, str]:
    """The step's outputs: the release and its base images, with `build` false when there is nothing to build."""
    repo, branch, dockerfile, before = (os.environ[name] for name in ("GH_REPO", "BRANCH", "DOCKERFILE", "BEFORE"))
    named = os.environ["TAG"]
    tag = named or patient(lambda: newest_release(repo))
    if not tag:
        say("notice", "This repository has no release yet (drafts and pre-releases do not count), so there is nothing to build.")
        return {"tag": "", "version": "", "sha": "", "build_args": "", "build": "false"}
    if run("git", "check-ref-format", f"refs/tags/{tag}").returncode:
        raise Fail(f"`{tag}` is not a tag name.")
    found = run("git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    if found.returncode:
        raise Fail(f"This checkout has no tag `{tag}`.")
    sha = found.stdout.strip()
    head, args = followed(sha, branch, dockerfile)
    report(tag, branch, dockerfile, args, base_args(head, dockerfile))
    # A release that the run names is built whatever its push changed.
    build = bool(named) or not pushed_nothing(sha, before, dockerfile, args)
    if not build:
        say("notice", f"This push changed no base image that the build of {tag} takes, so there is nothing to build.")
    return {"tag": tag, "version": tag.removeprefix("v"), "sha": sha,
            "build_args": "\n".join(f"{name}={value}" for name, value in sorted(args.items())), "build": str(build).lower()}


def write_outputs(outputs: dict[str, str]) -> None:
    """Add the step's outputs to its file, each between two random marks."""
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for name, value in outputs.items():
            mark = secrets.token_hex(16)
            out.write(f"{name}<<{mark}\n{value}\n{mark}\n")


def main(step: Callable[[], dict[str, str]] = plan) -> int:
    """Run a step on a full checkout: write its outputs, or report its stop as the error."""
    try:
        if git("rev-parse", "--is-shallow-repository") != "false":
            raise Fail("This checkout is shallow: give actions/checkout `fetch-depth: 0`.")
        outputs = step()
    except Fail as stop:
        say("error", str(stop))
        return 1
    write_outputs(outputs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
