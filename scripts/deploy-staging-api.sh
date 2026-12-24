#!/bin/bash
# Deploys one commit's api and pipeline images to staging, from the Deploy staging workflow.
# Install it once, outside the checkout it updates, as the only command GitHub Actions' key
# may run:
#
#   install -m 755 scripts/deploy-staging-api.sh ~/bin/deploy-staging-api
#   # in ~/.ssh/authorized_keys, on one line:
#   command="/home/deploy/bin/deploy-staging-api",restrict ssh-ed25519 AAAA... github-actions-staging-api
#
# The workflow passes the commit to deploy as its command. The checkout moves to that commit,
# so the compose files match the images. Once /health answers, the commit and both images'
# digests are recorded as the last verified release; if it does not, that release goes back.
# Migrations are not undone by going back, so a release that migrated stays migrated.
set -euo pipefail

SHA="${SSH_ORIGINAL_COMMAND:-${1:-}}"
if [[ ! "$SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Expected a full commit SHA, got: '$SHA'" >&2
  exit 2
fi

REPO="${API_REPO:-$HOME/mesh-things}"
API="ghcr.io/sensical-coop/mesh-things-api"
PIPELINE="ghcr.io/sensical-coop/mesh-things-pipeline"
HEALTH="${STAGING_API_HEALTH_URL:-https://api.staging.things.sensical.es/health}"
# "<commit> <api image@digest> <pipeline image@digest>" of the last release whose check passed.
VERIFIED="$HOME/.deploy-staging-api.verified"

# Manual Compose commands on staging take the same lock, so a deploy never moves the
# checkout under them.
exec 9>"$HOME/.deploy-staging-api.lock"
flock 9
cd "$REPO"

set_env() {
  if grep -q "^$1=" .env; then
    sed -i "s|^$1=.*|$1=$2|" .env
  else
    printf '\n%s=%s\n' "$1" "$2" >> .env
  fi
}

# Moves the checkout to a commit and runs its images, then checks the API answers.
run() {
  local commit=$1 api=$2 pipeline=$3
  # A rollback to a commit already here does not depend on reaching GitHub.
  git cat-file -e "$commit^{commit}" 2>/dev/null || git fetch --quiet origin || return 1
  # The key deploys reviewed work only, whoever holds it.
  if ! git merge-base --is-ancestor "$commit" origin/develop 2>/dev/null; then
    echo "$commit is not on develop" >&2
    return 1
  fi
  # Commits from before CI deploys always build their images, so they are deployed by hand.
  if ! git show "$commit:compose/api.yml" 2>/dev/null | grep -q 'API_IMAGE'; then
    echo "$commit predates CI deploys; deploy it by hand" >&2
    return 1
  fi
  git checkout --quiet --detach "$commit" || return 1
  set_env API_IMAGE "$api" || return 1
  set_env PIPELINE_IMAGE "$pipeline" || return 1
  # One at a time: the two images share their base layers, and pulling them in parallel
  # loses containerd's layer lease on staging. Compose pulls whatever else is missing.
  docker pull --quiet "$api" >/dev/null || return 1
  docker pull --quiet "$pipeline" >/dev/null || return 1
  docker compose up -d --no-build --wait --wait-timeout 300 || return 1
  curl --fail --silent --show-error --connect-timeout 5 --max-time 15 \
    --retry 10 --retry-all-errors --retry-delay 3 --retry-max-time 90 -o /dev/null "$HEALTH"
}

digest() {
  docker inspect --format '{{index .RepoDigests 0}}' "$1"
}

previous=$(cat "$VERIFIED" 2>/dev/null || true)
if run "$SHA" "$API:$SHA" "$PIPELINE:$SHA"; then
  printf '%s %s %s\n' "$SHA" "$(digest "$API:$SHA")" "$(digest "$PIPELINE:$SHA")" > "$VERIFIED.tmp"
  mv "$VERIFIED.tmp" "$VERIFIED"
  echo "Staging API runs $SHA"
  # Unused staging images only; the last verified ones can be pulled again by their digests.
  docker image prune -af --filter "label=org.opencontainers.image.source=https://github.com/sensical-coop/mesh-things" >/dev/null
  exit 0
fi

echo "Staging API failed on $SHA" >&2
if [ -n "$previous" ]; then
  read -r prev_commit prev_api prev_pipeline <<< "$previous"
  if run "$prev_commit" "$prev_api" "$prev_pipeline"; then
    echo "Back on $prev_commit" >&2
  else
    echo "Going back to $prev_commit failed too; staging needs a look" >&2
  fi
fi
exit 1
