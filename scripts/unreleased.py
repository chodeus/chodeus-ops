#!/usr/bin/env python3
"""Finds the changes on a default branch that no release has a week after their commit, in each repository that release-please cuts.

Usage: unreleased.py --owner chodeus   (writes the step outputs `title` and `text`, both empty when there is nothing to post)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from functools import partial
from pathlib import Path
from typing import Any

from active_repos import SKIP_REPOS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/actions/release-line"))
from release_line import Fail, base_args, git, line, patient, run, say, write_outputs  # noqa: E402

DAYS = 7
# Titles of one repository, and the letters of each: notify-discord.yml cuts the whole text at 4096.
TITLES, LETTERS = 3, 90
# Files of the repository that are not part of its app.
REPO_ONLY = re.compile("|".join((
    r"\.(?!dockerignore$|npmrc$)", r"(docs|unraid)/", r"(.*/)?(tests?|fixtures)/", r"(renovate|release-please-config)\.json$", r"(requirements-dev\.txt|ruff\.toml)$",
    r"(docker-)?compose[^/]*\.ya?ml$", r"[^/]+\.(xml|png)$", r".*\.md$", r"(.*/)?test_[^/]+$", r".*\.(test|spec)\.\w+$")))
# A blank line or a comment of a Dockerfile; `# syntax=` and its like, and `#!`, are neither.
SILENT = re.compile(r"\s*(#(?!!|\s*\w+\s*=).*)?$")
QUERY = """query($owner: String!, $endCursor: String) { repositoryOwner(login: $owner) {
  repositories(first: 100, after: $endCursor, isArchived: false, ownerAffiliations: OWNER) {
    pageInfo { hasNextPage endCursor }
    nodes { name url defaultBranchRef { name } latestRelease { tagName }
      config: object(expression: "HEAD:release-please-config.json") { oid }
      pullRequests(states: OPEN, labels: ["autorelease: pending"], first: 1) { nodes { number url } } } } } }"""


def released_repos(owner: str) -> list[dict[str, Any]]:
    """The owner's active repositories with a release-please config and a release."""
    done = run("gh", "api", "graphql", "--paginate", "-f", f"query={QUERY}", "-f", f"owner={owner}",
               "--jq", ".data.repositoryOwner.repositories.nodes[] | tojson")
    if done.returncode:
        raise Fail(f"Could not read the repositories of {owner}: {done.stderr.strip()}")
    repos = [json.loads(row) for row in done.stdout.splitlines()]
    cut = [repo for repo in repos if repo["config"] and repo["latestRelease"] and repo["name"] not in SKIP_REPOS]
    if not cut:
        raise Fail(f"No repository of {owner} has a release-please config and a release, so nothing was checked.")
    return cut


def recipe(commit: str, dockerfile: str) -> str:
    """The Dockerfile without its comments and blank lines, each base image cut down to its line: `latest` takes a newer image of the same line with no release."""
    text = git("show", f"{commit}:{dockerfile}")
    for value in base_args(commit, dockerfile).values():
        text = text.replace(value, str(line(value)))
    return "\n".join(row for row in text.splitlines() if not SILENT.match(row))


def needs_release(before: str, after: str) -> bool:
    """Whether `after` differs from `before` in something that `latest` gets only with a release."""
    fields = git("diff-tree", "-r", "-z", "--no-renames", "--name-status", before, after).split("\0")
    for status, path in zip(fields[::2], fields[1::2]):
        if REPO_ONLY.match(path):
            continue
        if status != "M" or Path(path).name != "Dockerfile" or recipe(before, path) != recipe(after, path):
            return True
    return False


def waiting(repo: dict[str, Any]) -> list[tuple[int, str]]:
    """The age in days and the title of each commit since the newest release that needs a release, oldest first. None when they cancel out."""
    home, tag, branch = os.getcwd(), f"refs/tags/{repo['latestRelease']['tagName']}", f"refs/heads/{repo['defaultBranchRef']['name']}"
    with tempfile.TemporaryDirectory() as clone:
        git("clone", "--quiet", "--bare", "--filter=blob:none", "--", repo["url"], clone)
        os.chdir(clone)
        try:
            if not needs_release(tag, branch):
                return []
            rows = [row.split(" ", 2) for row in git("log", "--no-merges", "--format=%H %ct %s", f"{tag}..{branch}", "--").split("\n") if row]
            found = [(int((time.time() - int(when)) // 86400), title) for commit, when, title in rows if needs_release(f"{commit}^", commit)]
        finally:
            os.chdir(home)
    return sorted(found, key=lambda change: -change[0])


def entry(repo: dict[str, Any], changes: list[tuple[int, str]]) -> str:
    """What the post says of one repository."""
    tag, pulls = repo["latestRelease"]["tagName"], repo["pullRequests"]["nodes"]
    link = f"{repo['url']}/compare/{tag}...{repo['defaultBranchRef']['name']}"
    titles = [f"• {title if len(title) <= LETTERS else title[:LETTERS - 1] + '…'}" for _, title in changes[:TITLES]]
    if len(changes) > TITLES:
        titles.append(f"• and {len(changes) - TITLES} more")
    way = (f"To release: merge [#{pulls[0]['number']}]({pulls[0]['url']})." if pulls else
           "No release pull request is open. A commit with `Release-As: X.Y.Z` in its message opens one.")
    count = f"{len(changes)} change{'s' if len(changes) > 1 else ''}"
    return "\n".join([f"**{repo['name']}**: [{count} since {tag}]({link}), the oldest {changes[0][0]} days old", *titles, way])


def report(owner: str) -> dict[str, str]:
    """The post: the repositories that could not be read, then those with a change that waits too long."""
    unread, found = [], []
    for repo in patient(partial(released_repos, owner)):
        try:
            changes = patient(partial(waiting, repo))
        except Fail as stop:
            say("warning", f"{repo['name']}: {stop}")
            unread.append(f"⚠️ {repo['name']} could not be read, so changes may wait there.")
            continue
        say("notice", f"{repo['name']}: {len(changes)} waiting since {repo['latestRelease']['tagName']}, the oldest {changes[0][0] if changes else 0} days old.")
        if changes and changes[0][0] >= DAYS:
            found.append(entry(repo, changes))
    title = "📦 Changes wait for a release" if found else "📦 Not every repository was checked for waiting changes" if unread else ""
    return {"title": title, "text": "\n\n".join(unread + found)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--owner", required=True)
    try:
        write_outputs(report(ap.parse_args().owner))
    except Fail as stop:
        say("error", str(stop))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
