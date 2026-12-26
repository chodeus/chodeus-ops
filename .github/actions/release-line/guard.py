"""Says whether a build of a release may move `latest`: not back to an earlier commit, and not with base images the branch has changed since."""
from __future__ import annotations

import json
import os
import re
import sys

from release_line import Fail, base_args, followed, git, main, patient, run, say

REVISION = "org.opencontainers.image.revision"


def taken(build_args: str, own: dict[str, str]) -> dict[str, str]:
    """The release's base images as this build takes them: its own values, replaced where a `build_args` line names one."""
    given = dict(pair.strip().split("=", 1) for pair in build_args.splitlines() if "=" in pair)
    return {name: given.get(name, value) for name, value in own.items()}


def published(image: str) -> str | None:
    """What the registry answers for `<image>:latest`, or None when it has no such tag."""
    done = run("docker", "buildx", "imagetools", "inspect", f"{image}:latest", "--format", "{{json .Image}}")
    if done.returncode == 0:
        return done.stdout
    # buildx writes a Docker Hub name in full, and may put other lines first.
    if done.stderr.strip().rsplit("\n", 1)[-1].endswith(f"{image}:latest: not found"):
        return None
    raise Fail(f"Could not read {image}:latest: {done.stderr.strip() or done.stdout.strip()[:200]}")


def revision(image: str, answer: str) -> str:
    """The one commit that every platform of `<image>:latest` was built from."""
    try:
        body = json.loads(answer)
        images = [body] if "config" in body else list(body.values())
        commits = {one["config"]["Labels"][REVISION] for one in images}
    except (ValueError, KeyError, TypeError, AttributeError):
        commits = set()
    if len(commits) != 1 or not re.fullmatch(r"[0-9a-f]{40}", str(min(commits))):
        raise Fail(f"{image}:latest names no single commit in its `{REVISION}` label, so the order of the two builds is unknown.")
    return commits.pop()


def guard() -> dict[str, str]:
    """The step's output: whether this build may move `latest`."""
    image, branch, dockerfile = (os.environ[name] for name in ("IMAGE", "BRANCH", "DOCKERFILE"))
    head = git("rev-parse", "HEAD")
    _, now = followed(head, branch, dockerfile)
    mine = taken(os.environ["BUILD_ARGS"], base_args(head, dockerfile))
    if mine != now:
        changed = ", ".join(sorted(name for name in now if mine[name] != now[name]))
        say("warning", f"{changed}: this build's value is not the one `{branch}` gives the release now, so the build leaves `latest` where it is. "
                       "A build started now takes that one.")
        return {"latest": "false"}
    answer = patient(lambda: published(image))
    if answer is None:
        return {"latest": "true"}
    commit = revision(image, answer)
    # 0: this build is of that commit or a later one. 1: it is not. Any other code: git could not compare the two.
    earlier = run("git", "merge-base", "--is-ancestor", commit, head).returncode
    if earlier not in (0, 1):
        raise Fail(f"{image}:latest was built from {commit}, which this checkout does not have, so the order of the two builds is unknown.")
    if earlier:
        say("warning", f"{image}:latest was built from {commit}, and this build ({head}) is not a later commit, so the build leaves `latest` where it is.")
    return {"latest": str(not earlier).lower()}


if __name__ == "__main__":
    sys.exit(main(guard))
