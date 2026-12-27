#!/usr/bin/env bash
# smoke-reusables fixture for test_script: the scanned image runs, and a plain `docker build` starts FROM it.
set -euo pipefail

image="${1:?usage: test.sh <image>}"
# The scan job's checkout must leave no token in the git config for a test script to read. git's code 1 means no such key.
kept=$(git config --local --name-only --get-regexp '^(includeif\.|http\..*\.extraheader)' || [ $? -eq 1 ])
if [ -n "$kept" ]; then
  echo "The checkout kept its credentials: ${kept//$'\n'/ }" >&2
  exit 1
fi
test "$(docker run --rm "${image}" echo ran)" = ran
docker build --quiet --tag smoke-test-script - <<< "FROM ${image}" > /dev/null
docker image rm smoke-test-script > /dev/null
