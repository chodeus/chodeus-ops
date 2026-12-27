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
# Nor may an earlier step leave it in a file: setup-trivy's checkout writes one there when it installs trivy.
for left in "${RUNNER_TEMP:-}"/git-credentials-*.config; do
  if [ -e "$left" ]; then
    echo "A step left the job's token in ${left}" >&2
    exit 1
  fi
done
# The leg scans the build that carries the labels of `plan`: its revision is the commit of this checkout.
revision=$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "${image}")
if [ "$revision" != "$(git rev-parse HEAD)" ]; then
  echo "The image names '${revision}' as its commit, and the checkout is at $(git rev-parse HEAD)" >&2
  exit 1
fi
test "$(docker run --rm "${image}" echo ran)" = ran
docker build --quiet --tag smoke-test-script - <<< "FROM ${image}" > /dev/null
docker image rm smoke-test-script > /dev/null
