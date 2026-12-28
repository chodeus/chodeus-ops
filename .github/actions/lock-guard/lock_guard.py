"""Fails a pull request whose lock file change lowers a package from a version that a release-age limit took out."""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "release-line"))
from release_line import Fail, git, main, patient, run, say  # noqa: E402

LOCK, MANIFEST = "package-lock.json", "package.json"
VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?")
# A refresh works out its limit before it writes its commit.
SLACK = timedelta(hours=1)


def order(version: str) -> tuple | None:
    """Where semver puts a version among the others, or None for a text that is no version."""
    found = VERSION.fullmatch(version)
    if not found:
        return None
    pre = tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in found[4].split(".")) if found[4] else ()
    return tuple(int(number) for number in found.group(1, 2, 3)), not pre, pre


def line(version: str) -> tuple[int, ...]:
    """The line a version belongs to: its major, or below 1.0.0 its minor. A caret or tilde range picks within one line."""
    major, minor, _ = order(version)[0]
    return (major,) if major else (0, minor)


def versions(text: str, lock: str) -> dict[str, dict[str, set[str]]]:
    """Each package a lock file installs: every version of it that the lock holds, with the places that hold it."""
    try:
        packages = json.loads(text)["packages"]
    except (ValueError, KeyError, TypeError):
        packages = None
    if not isinstance(packages, dict):
        raise Fail(f"{lock} has no `packages` map, so the guard cannot read it: it reads the lock files of npm 7 and later.")
    found: dict[str, dict[str, set[str]]] = {}
    for path, entry in packages.items():
        _, installed, name = path.rpartition("node_modules/")
        version = entry.get("version") if isinstance(entry, dict) else None
        if installed and isinstance(version, str) and order(version):
            alias = entry.get("name")
            found.setdefault(alias if isinstance(alias, str) else name, {}).setdefault(version, set()).add(path)
    return found


def lowered(before: dict[str, dict[str, set[str]]], after: dict[str, dict[str, set[str]]]) -> list[tuple[str, str, str]]:
    """Each (package, version, older version): the lock dropped the version, and holds only older ones of its line or an older one in its place."""
    found = []
    for name in sorted(before.keys() & after.keys()):
        for was in sorted(before[name].keys() - after[name].keys(), key=order):
            left = [now for now in after[name] if line(now) == line(was)]
            older = [now for now in left if order(now) < order(was)]
            if len(older) < len(left):
                older = [now for now in older if after[name][now] & before[name][was]]
            if older:
                found.append((name, was, max(older, key=order)))
    return found


def published(name: str) -> dict:
    """When the registry says each version of a package was published. Empty when it has no such package or gives no dates."""
    done = run("npm", "view", name, "time", "--json")
    try:
        body = json.loads(done.stdout)
    except ValueError:
        body = None
    if done.returncode == 0:
        return body if isinstance(body, dict) else {}
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("code") == "E404":
        return {}
    reason = error.get("summary") if isinstance(error, dict) else None
    raise Fail(f"Could not read when {name} was published, so the guard cannot judge this pull request. Run the job again. "
               f"({reason or done.stderr.strip() or done.stdout.strip()[:200]})")


def moment(stamp: object) -> datetime | None:
    """The time a date of the registry names, or None when it names none."""
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None


def judge(lock: str, base: str, head: str, days: int) -> int:
    """Judge each package that the pull request lowers in one lock file; return how many were too young when the lock was written."""
    drops = lowered(versions(git("show", f"{base}:{lock}"), lock), versions(git("show", f"HEAD:{lock}"), lock))
    # The oldest author date: a rebase or a later commit must not make the lock look newer than its refresh.
    stamps = git("log", "--format=%at", f"{base}..{head}", "--", lock).split() or [git("log", "-1", "--format=%at", head)]
    written = datetime.fromtimestamp(min(map(int, stamps)), timezone.utc)
    stopped = 0
    for name, was, now in drops:
        when = moment(patient(lambda: published(name)).get(was))
        if when is None:
            say("warning", f"{lock}: {name} {was} -> {now}. The registry gives no date for {was}, so the guard does not judge this one.")
        elif when > written - timedelta(days=days) - SLACK:
            stopped += 1
            say("error", f"{lock}: {name} {was} -> {now}. {was} was published on {when:%Y-%m-%d}, under {days} days before this lock was "
                         f"written ({written:%Y-%m-%d}): a refresh with a release-age limit takes such a version out. "
                         f"A refresh after {when + timedelta(days=days):%Y-%m-%d %H:%M} UTC keeps it.")
    return stopped


def guard() -> dict[str, str]:
    """Judge every lock file that the pull request modifies and whose package.json it leaves alone."""
    days = os.environ["DAYS"]
    if not re.fullmatch(r"\d+", days):
        raise Fail(f"`{days}` is not a number of days: `days` takes a whole number.")
    parents = git("rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    if len(parents) != 2:
        raise Fail("HEAD is not the merge commit of a pull request: let actions/checkout take its default `ref`.")
    base, head = parents
    fields = git("diff", "--name-status", "--no-renames", "-z", base, "HEAD").split("\0")
    changed = dict(zip(fields[1::2], fields[::2]))
    locks = [path for path, status in sorted(changed.items())
             if status == "M" and path.rpartition("/")[2] == LOCK and path.removesuffix(LOCK) + MANIFEST not in changed]
    stopped = sum(judge(lock, base, head, int(days)) for lock in locks)
    if stopped:
        raise Fail(f"This pull request lowers {stopped} package version(s) that were under {days} days old when its lock was written. "
                   "Do not merge it: run the refresh again after the times above, or close it.")
    return {}


if __name__ == "__main__":
    sys.exit(main(guard) if os.environ.get("GITHUB_EVENT_NAME") == "pull_request" else 0)
