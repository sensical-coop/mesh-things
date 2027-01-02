#!/bin/bash
# Deploys one commit's images to production, from the Deploy production workflow. Staging is
# deployed by the infra repo. Install it once on the server, outside the checkout it updates, as
# the only command GitHub Actions' key may run:
#
#   install -m 755 scripts/deploy-api.sh ~/bin/deploy-api
#   # in ~/.ssh/authorized_keys, on one line:
#   command="/home/deploy/bin/deploy-api production",restrict ssh-ed25519 AAAA... github-actions-production-api
#
# From then on it replaces itself with the version in the commit it deploys.
#
# The workflow passes the commit to deploy as its command. The checkout moves to that commit,
# so the compose files match the images. Once /health answers, the commit and the images'
# digests are recorded as the last verified release; if it does not, that release goes back.
# The first run on a server has none to go back to, so deploy the commit it already runs.
# Migrations are not undone by going back, so a release that migrated stays migrated.
set -euo pipefail

SERVER="${1:-}"
SHA="${SSH_ORIGINAL_COMMAND:-${2:-}}"
if [[ ! "$SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Expected a full commit SHA, got: '$SHA'" >&2
  exit 2
fi

if [ "$SERVER" != production ]; then
  echo "Expected production, got: '$SERVER'" >&2
  exit 2
fi

BRANCH=main
SELF="$HOME/bin/deploy-api"
REPO="${API_REPO:-$HOME/meshtastic-things}"
HEALTH="${API_HEALTH_URL:-https://api.things.sensical.es/health}"
# In pairs: each published image, and the .env variable that names it.
IMAGES=(api pipeline quality-worker)
VARIABLES=(API_IMAGE PIPELINE_IMAGE QUALITY_WORKER_IMAGE)
REGISTRY="ghcr.io/sensical-coop/mesh-things"
# "<commit> <image@digest>...", in the order of IMAGES, of the last release whose check passed.
VERIFIED="$HOME/.deploy-$SERVER-api.verified"

# Manual Compose commands take the same lock, so a deploy never moves the checkout under them.
exec 9>"$HOME/.deploy-$SERVER-api.lock"
flock 9
cd "$REPO"

set_env() {
  if grep -q "^$1=" .env; then
    sed -i "s|^$1=.*|$1=$2|" .env
  else
    printf '\n%s=%s\n' "$1" "$2" >> .env
  fi
}

# Checks a commit may be deployed and gets its images, without changing what runs.
prepare() {
  local commit=$1 image
  shift
  # A rollback to a commit already here does not depend on reaching GitHub.
  git cat-file -e "$commit^{commit}" 2>/dev/null || git fetch --quiet origin || return 1
  # The key deploys reviewed work only, whoever holds it.
  if ! git merge-base --is-ancestor "$commit" "origin/$BRANCH" 2>/dev/null; then
    echo "$commit is not on $BRANCH" >&2
    return 1
  fi
  # Commits from before CI deploys always build their images, so they are deployed by hand.
  for image in "${VARIABLES[@]}"; do
    if ! git grep -q "$image" "$commit" -- compose; then
      echo "$commit predates CI deploys; deploy it by hand" >&2
      return 1
    fi
  done
  # One at a time: the images share their base layers, and pulling them in parallel loses
  # containerd's layer lease on staging.
  for image in "$@"; do
    docker pull --quiet "$image" >/dev/null || return 1
  done
}

# Moves the checkout to a commit and runs its images, then checks the API answers.
run() {
  local commit=$1 i
  shift
  git checkout --quiet --detach "$commit" || return 1
  for i in "${!VARIABLES[@]}"; do
    set_env "${VARIABLES[i]}" "${@:i+1:1}" || return 1
  done
  # Compose pulls whatever else is missing, and removes services the commit does not have.
  docker compose up -d --no-build --remove-orphans --wait --wait-timeout 300 || return 1
  curl --fail --silent --show-error --connect-timeout 5 --max-time 15 \
    --retry 10 --retry-all-errors --retry-delay 3 --retry-max-time 90 -o /dev/null "$HEALTH" || return 1
  # Compose does not notice changes in this mounted file, and git replaces it, so the container
  # keeps the old one: Caddy gets the new one on its input. An invalid one changes nothing. It
  # goes after the check, because a Caddy that Compose just replaced may not be listening before.
  docker exec -i caddy caddy reload --config - --adapter caddyfile < Caddyfile
}

# Prints the digest an image can be pulled again by, or fails when it has none.
digest() {
  docker inspect --format '{{index .RepoDigests 0}}' "$1" | grep '@sha256:'
}

release=("${IMAGES[@]/#/$REGISTRY-}")
release=("${release[@]/%/:$SHA}")
if ! prepare "$SHA" "${release[@]}"; then
  echo "$SHA was not deployed; ${SERVER} runs what it ran before" >&2
  exit 1
fi
# The commit is on main, so its version of this script is as reviewed as the rest of it.
git show "$SHA:scripts/deploy-api.sh" > "$SELF.tmp"
if ! cmp -s "$SELF.tmp" "$SELF"; then
  chmod 755 "$SELF.tmp"
  mv "$SELF.tmp" "$SELF"
  exec "$SELF" "$SERVER" "$SHA"
fi
rm "$SELF.tmp"
# Migrations are not undone by going back, so keep a copy from before them.
if ! scripts/backup.sh postgres; then
  echo "The backup failed, so $SHA was not deployed" >&2
  exit 1
fi

previous=$(cat "$VERIFIED" 2>/dev/null || true)
if run "$SHA" "${release[@]}"; then
  record=$SHA
  for image in "${release[@]}"; do
    if ! found=$(digest "$image"); then
      echo "${SERVER^} API runs $SHA, but $image has no digest, so it was not recorded" >&2
      exit 1
    fi
    record+=" $found"
  done
  echo "$record" > "$VERIFIED.tmp"
  mv "$VERIFIED.tmp" "$VERIFIED"
  echo "${SERVER^} API runs $SHA"
  # Unused published images only; the last verified ones can be pulled again by their digests.
  docker image prune -af --filter "label=org.opencontainers.image.source=https://github.com/sensical-coop/mesh-things" >/dev/null
  exit 0
fi

echo "${SERVER^} API failed on $SHA" >&2
if [ -n "$previous" ]; then
  read -r -a last <<< "$previous"
  if prepare "${last[@]}" && run "${last[@]}"; then
    echo "Back on ${last[0]}" >&2
  else
    echo "Going back to ${last[0]} failed too; $SERVER needs a look" >&2
  fi
else
  echo "There is no verified release to go back to; $SERVER needs a look" >&2
fi
exit 1
