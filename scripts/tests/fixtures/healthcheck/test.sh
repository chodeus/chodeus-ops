#!/usr/bin/env bash
# smoke-reusables fixture for test_script: the scanned image runs, and a plain `docker build` starts FROM it.
set -euo pipefail

image="${1:?usage: test.sh <image>}"
test "$(docker run --rm "${image}" echo ran)" = ran
docker build --quiet --tag smoke-test-script - <<< "FROM ${image}" > /dev/null
docker image rm smoke-test-script > /dev/null
