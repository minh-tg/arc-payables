#!/usr/bin/env bash
# Copies the newest backup to another place, encrypted. Run it on the host, for example from cron.
#
#   BACKUP_RECIPIENT  The public key of an age key pair (age1...). The private key stays off this server, so
#                     someone who breaks into it cannot read the copies.
#   BACKUP_TARGET     A directory on another disk, or user@host:directory over ssh.
#
# Exits with an error when the copy did not arrive. See docs/operations.md for the restore test.
set -euo pipefail
: "${BACKUP_RECIPIENT:?Set BACKUP_RECIPIENT to your age public key (age1...)}"
: "${BACKUP_TARGET:?Set BACKUP_TARGET to a directory, or to user@host:directory}"
COMPOSE_FILE="${COMPOSE_FILE:-$(cd "$(dirname "$0")" && pwd)/docker-compose.yml}"
# "docker compose" works as well.
read -ra compose <<<"${COMPOSE:-podman-compose}"
in_job() { "${compose[@]}" -f "$COMPOSE_FILE" exec -T backup "$@" </dev/null; }

manifest="$(in_job sh -c 'ls /app/backups/*.manifest.json 2>/dev/null | tail -n 1' | tr -d '\r')"
name="$(basename "$manifest" .manifest.json)"
if [[ ! "$name" =~ ^arc-payables-[0-9A-Za-z-]+$ ]]; then echo "There is no backup to copy." >&2; exit 1; fi
file="$name.tar.age"

encrypted() { in_job tar -C /app/backups -cf - "$name.sqlite3" "$name.manifest.json" | age -r "$BACKUP_RECIPIENT"; }

# Written under another name first, so a copy that broke off never looks like a finished one.
# shellcheck disable=SC2029,SC2088  # The folder is for the other side, and so is its ~.
if [[ "$BACKUP_TARGET" == *:* ]]; then
  host="${BACKUP_TARGET%%:*}"
  folder="${BACKUP_TARGET#*:}"
  # ssh starts in the home directory, and a quoted ~ would be a directory with that name.
  if [[ "$folder" == "~" || "$folder" == "~/" ]]; then folder=.; fi
  folder="$(printf '%q' "${folder#"~/"}")"
  if ssh "$host" "test -e $folder/$file" </dev/null; then echo "$file is already there."; exit 0; fi
  if ! encrypted | ssh "$host" "umask 077 && cat > $folder/.$file.partial"; then
    ssh "$host" "rm -f $folder/.$file.partial" </dev/null || true
    echo "The copy did not arrive." >&2; exit 1
  fi
  ssh "$host" "mv $folder/.$file.partial $folder/$file" </dev/null
else
  if [ -e "$BACKUP_TARGET/$file" ]; then echo "$file is already there."; exit 0; fi
  umask 077
  if ! encrypted > "$BACKUP_TARGET/.$file.partial"; then
    rm -f "$BACKUP_TARGET/.$file.partial"
    echo "The copy did not arrive." >&2; exit 1
  fi
  mv "$BACKUP_TARGET/.$file.partial" "$BACKUP_TARGET/$file"
fi
echo "Copied $file to $BACKUP_TARGET."
