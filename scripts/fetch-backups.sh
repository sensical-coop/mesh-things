#!/usr/bin/env bash
#
# Copy the encrypted backups of other servers to this one, so that they survive the loss
# of the server they back up, then prune copies older than $RETENTION_DAYS. Meant to run
# from cron on the monitor server, after the backups themselves:
#
#   0 4 * * * mkdir -p $HOME/backups && $HOME/meshtastic-things/scripts/fetch-backups.sh api=deploy@<host> broker=deploy@<host> >> $HOME/backups/fetch.log 2>&1
#
# It uses its own key, ~/.ssh/fetch_backups, which each server accepts only for reading
# its backups. Create it with ssh-keygen, and add to each server's authorized_keys:
#
#   restrict,from="<this server's address>",command="rrsync -ro /home/deploy/backups" ssh-ed25519 ...
#
set -uo pipefail
umask 077

[ $# -gt 0 ] || { echo "usage: $0 name=user@host..." >&2; exit 64; }

BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-7}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/fetch_backups}"

log() { echo "[$(date -Is)] $*"; }

status=0
for source in "$@"; do
	name="${source%%=*}"
	dir="$BACKUP_DIR/$name"
	mkdir -p "$dir"
	# No --delete and --ignore-existing: a server that is wiped or taken over must not be
	# able to remove or replace the copies already here.
	# Both limits, so that a stalled server cannot keep the others from being copied.
	if ! timeout 1h rsync -t --dirs --ignore-existing --timeout=120 \
		--exclude='*/' --include='*.age' --exclude='*' \
		-e "ssh -4 -i $SSH_KEY -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=20" \
		"${source#*=}:./" "$dir/"; then
		log "error: could not fetch the backups of $name"
		status=1
	fi
	# A date in the future would keep a copy past its limit. The new one is too old to count as recent.
	future=$(find "$dir" -maxdepth 1 -type f -name '*.age' -newermt '1 hour' -printf '%f ' -exec touch -d '27 hours ago' {} +)
	if [ -n "$future" ]; then
		log "error: backups of $name dated in the future, now dated 27 hours ago: $future"
		status=1
	fi
	# An hour short of the limit, so that a daily run never leaves a copy for an extra day.
	if ! find "$dir" -maxdepth 1 -type f -name '*.age' -mmin "+$((RETENTION_DAYS * 1440 - 60))" -delete; then
		log "error: could not delete the old backups of $name"
		status=1
	fi
	if [ -z "$(find "$dir" -maxdepth 1 -type f -name '*.age' -mmin -1560 -print -quit)" ]; then
		log "error: the newest backup of $name is more than 26 hours old"
		status=1
	fi
	log "$name: $(find "$dir" -maxdepth 1 -type f -name '*.age' | wc -l) backups, $(du -sh "$dir" | cut -f1)"
done
exit "$status"
