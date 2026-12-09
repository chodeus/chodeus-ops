#!/usr/bin/env bash
# Sourced, not executed. Merges another ref into HEAD between the channel branches; its files go in the caller's $SCRATCH.

# $1 = ref to merge, $2 = HEAD's channel, $3 = "never-released" when HEAD's changelog has no release. The .plg merges three ways and keeps
# HEAD's version, md5 and pluginURL (with $3, only pluginURL); CHANGES is rendered for $2; the changelog gains the other releases.
plg_merge() {
  local from=$1 channel=$2 base="${SCRATCH:?}/base.plg" ours="$SCRATCH/ours.plg" theirs="$SCRATCH/theirs.plg"
  local theirs_cl="$SCRATCH/theirs-changelog.md" flags=()
  [ "${3:-}" != never-released ] || flags=(--ours-never-released)
  git show "$(git merge-base HEAD "$from"):$PLG" > "$base"
  git show "HEAD:$PLG" > "$ours"
  git show "$from:$PLG" > "$theirs"
  git show "$from:$CHANGELOG" > "$theirs_cl"
  if ! git merge --no-ff --no-commit "$from" >/dev/null; then
    # a refused merge (an untracked file in the way) leaves no MERGE_HEAD and nothing unmerged to resolve
    git rev-parse -q --verify MERGE_HEAD >/dev/null || { echo "::error::could not merge $from"; return 1; }
    while IFS= read -r -d '' f; do
      case "$f" in
        "$PLG"|"$CHANGELOG") ;;
        *) echo "::error::merge conflict in $f — merge $from into $(git rev-parse --abbrev-ref HEAD) by hand"; return 1 ;;
      esac
    done < <(git diff -z --name-only --diff-filter=U)
  fi
  $PLGR merge-manifest --base "$base" --ours "$ours" --theirs "$theirs" --out "$PLG" "${flags[@]}"
  git show "HEAD:$CHANGELOG" > "$CHANGELOG"
  $PLGR merge-changelog --ours "$CHANGELOG" --theirs "$theirs_cl" --out "$CHANGELOG"
  $PLGR render --plg "$PLG" --changelog "$CHANGELOG" --channel "$channel"
  git add "$PLG" "$CHANGELOG"
}
