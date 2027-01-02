#!/bin/bash
# Prints the version in VERSION. Fails unless it is higher than every released one, or is
# the last one, released from this same commit. Run it from the root of the repository.
set -euo pipefail

version=$(< VERSION)
if ! [[ $version =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
  echo "::error::The version in VERSION has to look like 1.2.3, and it is $version." >&2
  exit 1
fi

tags=$(git ls-remote --tags --refs origin)
last=$(sed -nE 's|^.*refs/tags/v([0-9]+\.[0-9]+\.[0-9]+)$|\1|p' <<< "$tags" | sort -V | tail -1)
if [ "$version" = "$last" ]; then
  released=$(awk -v ref="refs/tags/v$version" '$2 == ref { print $1 }' <<< "$tags")
  if [ "$released" != "${GITHUB_SHA:-}" ]; then
    echo "::error::$version is already released. Raise the version in VERSION on develop." >&2
    exit 1
  fi
elif [ "$(printf '%s\n' "$last" "$version" | sort -V | tail -1)" != "$version" ]; then
  echo "::error::$last is already released, so $version is too low. Raise the version in VERSION on develop." >&2
  exit 1
fi
echo "$version"
