#!/bin/bash
# Pin every Python dependency of each image, transitive ones included, with hashes.
# The images install from these locks, so builds are reproducible and scanners audit
# what is deployed.
#
#   scripts/lock-deps.sh            # follow changed requirements, keep every other pin
#   scripts/lock-deps.sh --upgrade  # move every pin to the newest allowed version
#
# The Python version is the images' own: 3.11, for the python:3.11-slim images.
set -euo pipefail
cd "$(dirname "$0")/../server"

UPGRADE=()
[ "${1:-}" = --upgrade ] && UPGRADE=(--upgrade)

lock() {
  local out=$1 python=$2
  shift 2
  uv pip compile --quiet --universal --generate-hashes --python-version "$python" \
    --custom-compile-command "scripts/lock-deps.sh" "${UPGRADE[@]}" "$@" -o "$out"
  echo "Wrote server/$out" >&2
}

BUILD=build-requirements.txt
lock requirements.lock 3.11 requirements.txt $BUILD mesh_things/pyproject.toml --extra codec
lock api/requirements.lock 3.11 api/requirements.txt $BUILD mesh_things/pyproject.toml --extra codec
lock monitor/requirements.lock 3.11 monitor/requirements.txt $BUILD mesh_things/pyproject.toml --extra codec
lock quality_worker/requirements.lock 3.11 quality_worker/requirements.txt $BUILD mesh_things/pyproject.toml
# The root tests' environment: the root lock's pins plus the test-only packages.
lock requirements-test.lock 3.11 requirements.txt requirements-test.txt $BUILD \
  mesh_things/pyproject.toml --extra codec -c requirements.lock
