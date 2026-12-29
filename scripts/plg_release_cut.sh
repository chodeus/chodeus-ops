#!/usr/bin/env bash
# Cut a release on the current channel branch: stamp, render, build, commit, tag, GitHub release, verify.
# Env: CHANNEL BASE STABLE_BRANCH PLG CHANGELOG OPS GIT_USER GIT_EMAIL TZ DRY_RUN GH_TOKEN [PR_NUMBER] [BUILD_CMD]
set -euo pipefail

: "${CHANNEL:?}" "${BASE:?}" "${STABLE_BRANCH:?}" "${PLG:?}" "${CHANGELOG:?}" "${OPS:?}" "${GIT_USER:?}" "${GIT_EMAIL:?}" "${TZ:?}"
DRY_RUN="${DRY_RUN:-false}"
PR_NUMBER="${PR_NUMBER:-}"
read -ra BUILD <<< "${BUILD_CMD:-bash pkg_build.sh}"
PLGR="python3 $OPS/plg_release.py"
SCRATCH=$(mktemp -d)
trap 'rm -rf "$SCRATCH"' EXIT

. "$OPS/plg_release_git.sh"
plg_git_setup
git fetch --tags --force origin
git fetch --no-tags origin "+refs/heads/$STABLE_BRANCH:refs/remotes/origin/$STABLE_BRANCH"

version=$($PLGR next-version --channel "$CHANNEL" --tz "$TZ")
echo "release version: $version"

if [ "$CHANNEL" = stable ]; then
  $PLGR check --changelog "$CHANGELOG" --plg "$PLG" --channel stable --branch "$BASE" --require-nonempty --require-edited
else
  $PLGR check --changelog "$CHANGELOG" --plg "$PLG" --channel beta --branch "$BASE" --require-nonempty
  $PLGR check --changelog "$CHANGELOG" --plg "$PLG" --channel beta --branch "$BASE" --require-edited >/dev/null \
    || echo "::warning::beta notes still contain unedited seed bullets"
fi

beta_flag=()
[ "$CHANNEL" != beta ] || beta_flag=(--beta)
$PLGR stamp --changelog "$CHANGELOG" --version "$version" "${beta_flag[@]}"
$PLGR render --plg "$PLG" --changelog "$CHANGELOG" --channel "$CHANNEL"

rm -rf dist
# The plugin's own build script must not see the release token: strip it from the
# environment and from .git/config for the duration of the build.
plg_git_deauth
env -u GH_TOKEN "${BUILD[@]}" --version "$version" --branch "$BASE"
plg_git_auth
mapfile -t txz < <(find dist -maxdepth 1 -name '*.txz' -type f)
[ "${#txz[@]}" -eq 1 ] || { echo "::error::expected exactly one dist/*.txz, found ${#txz[@]}"; exit 1; }
xmllint --noout "$PLG"
# Stops a build that exited 0 without writing the manifest, which would still name the version before this one.
$PLGR check --changelog "$CHANGELOG" --plg "$PLG" --channel "$CHANNEL" --branch "$BASE" --expect-version "$version"

# Each release names the one before it on its channel and how to go back to it. Installing a lower version
# needs "forced"; removing the plugin first would delete its settings (both remove scripts rm -rf them).
rollback_footer() {
  local pre=false prev stable="" path url cmd
  [ "$CHANNEL" = stable ] || pre=true
  # a failed lookup must stop the release, not ship it without this note: set -e does not reach into $( )
  prev=$(gh api --paginate "repos/$GITHUB_REPOSITORY/releases?per_page=100" \
      --jq '.[] | select((.draft | not) and .prerelease == '"$pre"' and (.tag_name | test("^v[0-9]{4}\\.[0-9]{2}\\.[0-9]{2}(\\.[0-9]+)?$"))) | .tag_name') \
    || { echo "could not list releases for the rollback note" >&2; return 1; }
  # every page, newest first: a run of betas can push the last stable release past the first
  prev="${prev%%$'\n'*}"
  if [ -n "$prev" ]; then
    # the tag goes into a URL and a pasted root command: only a release version shape may pass
    [[ "$prev" =~ ^v[0-9]{4}\.[0-9]{2}\.[0-9]{2}(\.[0-9]+)?$ ]] || { echo "unexpected release tag '$prev'" >&2; return 1; }
    # a # or ? in the manifest path must stay part of the path
    path=$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "$PLG") || return 1
    url="https://raw.githubusercontent.com/$GITHUB_REPOSITORY/$prev/$path"
    $PLGR verify-manifest --url "$url" >/dev/null \
      || { echo "the rollback note would point at $prev, which no longer installs" >&2; return 1; }
    printf -v cmd 'plugin install %q forced' "$url"
    printf '%s\n' "" "Rollback to $prev if this release breaks something for you. In a terminal on the server, this goes back and keeps your settings:" '```' "$cmd" '```'
  fi
  if [ "$CHANNEL" = beta ]; then
    # Before a plugin's first stable release there is nothing to go back to, and its stable branch may not install.
    stable=$(gh api --paginate "repos/$GITHUB_REPOSITORY/releases?per_page=100" \
        --jq '.[] | select((.draft | not) and .prerelease == false and (.tag_name | test("^v[0-9]{4}\\.[0-9]{2}\\.[0-9]{2}(\\.[0-9]+)?$"))) | .tag_name') \
      || { echo "could not list stable releases for the rollback note" >&2; return 1; }
  fi
  if [ -n "$stable" ]; then
    $PLGR verify-manifest --url "${STABLE_PLUGIN_URL:?}" >/dev/null \
      || { echo "the way back to stable would point at $STABLE_PLUGIN_URL, which does not install" >&2; return 1; }
    printf -v cmd 'plugin install %q forced' "$STABLE_PLUGIN_URL"
    printf '%s\n' "" "To leave the beta and go back to the stable release:" '```' "$cmd" '```'
  elif [ -z "$prev" ]; then
    return 0
  fi
  echo "Removing the plugin first would delete its settings. If Auto Update Applications covers this plugin, switch it off for it until the fix is out, or it will update again."
}

stable_plg="$SCRATCH/stable.plg"
git show "origin/$STABLE_BRANCH:$PLG" > "$stable_plg"
STABLE_PLUGIN_URL=$($PLGR entity --plg "$stable_plg" --name pluginURL)
notes="$SCRATCH/notes.md"
plugin_url=$($PLGR entity --plg "$PLG" --name pluginURL)
rollback=$(rollback_footer)
$PLGR notes --changelog "$CHANGELOG" --version "$version" --footer "Install / update URL: \`$plugin_url\`"$'\n'"$rollback" > "$notes"

git add "$PLG" "$CHANGELOG"
git commit -q -m "chore(release): v$version [skip ci]"

# Before the dry-run exit: later steps consume this output on both paths.
echo "version=$version" >> "${GITHUB_OUTPUT:-/dev/null}"

if [ "$DRY_RUN" = true ]; then
  echo "::notice::dry run — would push $BASE, tag v$version and publish ${txz[0]}"
  git show --stat HEAD
  cat "$notes"
  exit 0
fi

# Publish and verify the package before moving $BASE, so the manifest users fetch only ever
# points at an asset that checked out. A failure in here needs one command to undo; say which.
trap 'echo "::error::v$version may be tagged and released while '"$BASE"' is unchanged. Undo with: gh release delete v$version --cleanup-tag --yes  (if no release was created, just the tag: git push --delete origin v$version)"' ERR

git tag "v$version"
git push -q origin "v$version"

pre=()
[ "$CHANNEL" != beta ] || pre=(--prerelease)
gh release create "v$version" "${txz[0]}" --title "v$version" --notes-file "$notes" "${pre[@]}"

$PLGR check --changelog "$CHANGELOG" --plg "$PLG" --channel "$CHANNEL" --branch "$BASE" --verify-asset

git push -q origin "HEAD:$BASE"
trap - ERR

# Done with: left behind, its Unreleased would reach the next PR. Delete it only while it is what was merged (a refresh may have
# rebuilt it for a new PR), and warn unless ls-remote confirms it is gone (exit 2), as a repo that deletes merged branches has.
if [ -n "$PR_NUMBER" ]; then
  { merged_head=$(gh pr view "$PR_NUMBER" --json headRefOid --jq .headRefOid) \
    && git push -q --force-with-lease="refs/heads/release/$CHANNEL:$merged_head" origin ":refs/heads/release/$CHANNEL"; } \
    || { git ls-remote --exit-code --heads origin "refs/heads/release/$CHANNEL" >/dev/null; [ $? -eq 2 ]; } \
    || echo "::warning::left release/$CHANNEL in place"
fi

# Non-fatal: the release is already published and verified; a failed courtesy comment must not red the run.
if [ -n "$PR_NUMBER" ]; then
  { url=$(gh release view "v$version" --json url --jq .url) \
    && gh pr comment "$PR_NUMBER" --body "Released as [v$version]($url)." >/dev/null; } \
    || echo "::warning::could not comment on PR #$PR_NUMBER"
fi
