"""Fails a pull request whose lock file change lowers a package from a version that was too young when the lock was written."""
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
# A refresh works out its limit before it writes its commit. The stop names this hour in its text.
SLACK = timedelta(hours=1)


def order(version: str) -> tuple | None:
    """Where semver puts a version among the others, or None for a text that is no version."""
    found = VERSION.fullmatch(version)
    if not found:
        return None
    pre = tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in found[4].split(".")) if found[4] else ()
    return tuple(int(number) for number in found.group(1, 2, 3)), not pre, pre


def line(version: str) -> tuple[int, ...]:
    """The line a version belongs to: its major, or below 1.0.0 its minor."""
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
    """Each (package, version, older version): the lock dropped the version and an older one stands in for it."""
    found = []
    for name in sorted(before.keys() & after.keys()):
        held = after[name]
        for was in sorted(before[name].keys() - held.keys(), key=order):
            kin = [now for now in held if line(now) == line(was)]
            older = [now for now in kin if order(now) < order(was)]
            # Nothing of its line is left: an older version in its place. Newer ones are left too: an older one in a place new to it.
            if not kin:
                older = [now for now in held if order(now) < order(was) and held[now] & before[name][was]]
            elif len(older) < len(kin):
                older = [now for now in older if held[now] - before[name].get(now, set())]
            if older:
                found.append((name, was, max(older, key=order)))
    return found


def dated(body: object) -> tuple[dict, list | None] | None:
    """The dates and the versions in what `npm view <name> time versions --json` printed when it passed, or None for an answer that is not known."""
    # npm 12 puts the map in a list of one.
    if isinstance(body, list) and len(body) == 1 and isinstance(body[0], dict):
        body = body[0]
    # npm prints a map of the two fields only when the registry gives both.
    if isinstance(body, dict) and isinstance(body.get("time"), dict):
        held = body.get("versions")
        return body["time"], held if isinstance(held, list) else None
    # With no dates it prints the list of versions alone.
    if isinstance(body, list) and all(isinstance(version, str) for version in body):
        return {}, None
    return None


def published(name: str) -> tuple[dict, list | None]:
    """What the registry says of a package: when each version was published, and the versions it still has (None: it does not say)."""
    done = run("npm", "view", name, "time", "versions", "--json")
    try:
        body = json.loads(done.stdout)
    except ValueError:
        body = None
    if done.returncode == 0:
        read = dated(body)
        if read is None:
            raise Fail(f"npm gave an answer for {name} that the guard does not know, so it cannot judge this pull request. "
                       f"It printed: {done.stdout.strip()[:200] or 'nothing'}")
        return read
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("code") == "E404":
        return {}, None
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
    if not drops:
        return 0
    # The oldest author date: a rebase or a later commit must not make the lock look newer than its refresh.
    stamps = git("log", "--no-merges", "--format=%at", f"{base}..{head}", "--", lock).split()
    if not stamps:
        raise Fail(f"No commit of this pull request changed {lock} outside a merge, so the guard cannot tell when the lock was written. "
                   f"Take the file from the base branch, or change it in a commit of its own.")
    written = datetime.fromtimestamp(min(map(int, stamps)), timezone.utc)
    stopped = 0
    for name, was, now in drops:
        times, kept = patient(lambda: published(name))
        when = moment(times.get(was))
        if when is None:
            say("warning", f"{lock}: {name} {was} -> {now}. The registry gives no date for {was}, so the guard does not judge this one.")
        elif kept is not None and was not in kept:
            say("notice", f"{lock}: {name} {was} -> {now}. The registry no longer has {was}, so the guard does not judge this one.")
        elif when > written - timedelta(days=days) - SLACK:
            stopped += 1
            say("error", f"{lock}: {name} {was} -> {now}. {was} was published on {when:%Y-%m-%d %H:%M %Z}, less than {days} days and one hour "
                         f"before this lock was written ({written:%Y-%m-%d %H:%M %Z}): a refresh that waits {days} days for a release can "
                         f"take it out. It is {days} days old at {when + timedelta(days=days):%Y-%m-%d %H:%M %Z}.")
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
        raise Fail(f"This pull request lowers {stopped} package version(s) that were too young when its lock was written. Do not merge it: "
                   f"run the refresh again when each is {days} days old. If the older version is wanted, pin it in {MANIFEST}: "
                   f"a lock is not judged when the {MANIFEST} beside it changes too.")
    return {}


if __name__ == "__main__":
    sys.exit(main(guard) if os.environ.get("GITHUB_EVENT_NAME") == "pull_request" else 0)
