"""Names the release that `latest` is built from and the base images its build takes."""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys

ARG_LINE = re.compile(r"\s*(?i:ARG)\s+([A-Z0-9_]+_IMAGE)=([^\s$\\]+)\s*$")
FROM_LINE = re.compile(r"\s*FROM\s", re.I)
TAG_VERSION = re.compile(r"v?(\d+)(?:\.(\d+))?[\d.]*(.*)$")
# Images that wait for a release at a new minor version too.
MINOR_HELD = ("python",)


class Fail(Exception):
    """A stop that the step reports as its error."""


def run(*cmd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)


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
    """The step's outputs: the release to build and its base images, or `build` false when there is no release."""
    tag = os.environ["TAG"] or newest_release(os.environ["GH_REPO"])
    branch, dockerfile = os.environ["BRANCH"], os.environ["DOCKERFILE"]
    if not tag:
        say("notice", "This repository has no release yet (drafts and pre-releases do not count), so there is nothing to build.")
        return {"tag": "", "version": "", "sha": "", "build_args": "", "build": "false"}
    if run("git", "check-ref-format", f"refs/tags/{tag}").returncode:
        raise Fail(f"`{tag}` is not a tag name.")
    found = run("git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    if found.returncode:
        raise Fail(f"This checkout has no tag `{tag}`.")
    tip = run("git", "show-ref", "--verify", "-s", f"refs/remotes/origin/{branch}")
    if tip.returncode:
        raise Fail(f"This checkout has no branch `{branch}` of origin: set the `branch` input.")
    sha, head = found.stdout.strip(), tip.stdout.strip()
    if not git("ls-tree", sha, "--", dockerfile):
        raise Fail(f"The release ({sha}) has no {dockerfile}.")
    args = resolve(sha, head, dockerfile)
    report(tag, branch, dockerfile, args, base_args(head, dockerfile))
    return {"tag": tag, "version": tag.removeprefix("v"), "sha": sha,
            "build_args": "\n".join(f"{name}={value}" for name, value in sorted(args.items())), "build": "true"}


def main() -> int:
    try:
        if git("rev-parse", "--is-shallow-repository") != "false":
            raise Fail("This checkout is shallow: give actions/checkout `fetch-depth: 0`.")
        outputs = plan()
    except (Fail, subprocess.TimeoutExpired) as stop:
        say("error", str(stop))
        return 1
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for name, value in outputs.items():
            mark = secrets.token_hex(16)
            out.write(f"{name}<<{mark}\n{value}\n{mark}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
