#!/usr/bin/env bash
# After a stable release: merge stable into beta and re-render its CHANGES. Beta keeps its release fields once its changelog has a release.
# Env: BASE BETA_BRANCH PLG CHANGELOG OPS GIT_USER GIT_EMAIL VERSION DRY_RUN
set -euo pipefail

: "${BASE:?}" "${BETA_BRANCH:?}" "${PLG:?}" "${CHANGELOG:?}" "${OPS:?}" "${GIT_USER:?}" "${GIT_EMAIL:?}" "${VERSION:?}"
DRY_RUN="${DRY_RUN:-false}"
PLGR="python3 $OPS/plg_release.py"
SCRATCH=$(mktemp -d)
trap 'rm -rf "$SCRATCH"' EXIT

. "$OPS/plg_release_git.sh"
. "$OPS/plg_release_merge.sh"
plg_git_setup
git fetch --no-tags origin "+refs/heads/$BASE:refs/remotes/origin/$BASE" "+refs/heads/$BETA_BRANCH:refs/remotes/origin/$BETA_BRANCH"
git switch -q -C "$BETA_BRANCH" "origin/$BETA_BRANCH"

# No release of either channel in beta's changelog: beta has no version or md5 to keep and takes the stable release's.
beta_cl="$SCRATCH/beta-changelog.md"
git show "origin/$BETA_BRANCH:$CHANGELOG" > "$beta_cl"
beta_last=$($PLGR last-version --changelog "$beta_cl" --channel beta)
never=()
[ -n "$beta_last" ] || never=(never-released)
plg_merge "origin/$BASE" beta "${never[@]}"
$PLGR check --changelog "$CHANGELOG" --plg "$PLG" --channel beta --branch "$BETA_BRANCH"

# --allow-empty: an already-merged base leaves nothing staged, and that is not a failure.
git commit -q --allow-empty -m "chore(release): merge $BASE into $BETA_BRANCH after v$VERSION [skip ci]"

if [ "$DRY_RUN" = true ]; then
  echo "::notice::dry run — would push $BETA_BRANCH"
  git show --stat HEAD
  exit 0
fi
git push -q origin "HEAD:$BETA_BRANCH"
