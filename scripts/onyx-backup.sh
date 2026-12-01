#!/usr/bin/env bash
#
# Encrypt the estate's recoverable state and replicate the ciphertext off the
# hosts it protects.
#
# The set is produced on the proxy because that is where the passphrase lives
# (`/root/.onyx-backups.key`, 600, with a second copy on i4). Plaintext is piped
# straight from the source host through gzip into gpg, so only ciphertext is ever
# written to disk here; the staging directory holds no plaintext and is removed at
# the end of the run.
#
# Each run writes one timestamped set, `YYYYMMDDTHHMMSSZ`, holding:
#
#   estate-data-<TS>.tar.gz.gpg   the running service's database snapshot, plus its
#                                 compose file, .env and ops
#   telno-app-db-<TS>.tar.gz.gpg  the telno application database, which lives on i1
#   telno-export-<TS>.tar.gz.gpg  the `telno` image, as `docker save` writes it
#   MANIFEST-<TS>.txt             sha256 of each, and what produced them
#   RESTORE.txt                   how to open the set
#
# and copies it to three places, none of which is the host that runs the service:
#
#   onyx:/mnt/onyx/backups/<TS>            the onyx pool
#   onyx:/mnt/onyx/main-pool/backups/<TS>  the USB disk inside onyx (tank shares
#                                          i1's physical disk; this one does not)
#   i4:/root/onyx-backups/<TS>             a separate machine, with the key copy
#
# Retention keeps the newest $KEEP sets at every destination and deletes older
# ones by name, so a partial set is never counted and a failed copy cannot prune
# away the last good one.
#
set -euo pipefail
umask 077

KEY=${ONYX_BACKUP_KEY:-/root/.onyx-backups.key}
STAGE=${ONYX_BACKUP_STAGE:-/var/lib/onyx-backups/stage}
KEEP=${ONYX_BACKUP_KEEP:-7}
TS=${TS:-$(date -u +%Y%m%dT%H%M%SZ)}

TELNO_HOST=${TELNO_HOST:-root@192.168.1.53}
TELNO_COMPOSE=${TELNO_COMPOSE:-/opt/telno/docker-compose.yml}
TELNO_SNAPSHOT=${TELNO_SNAPSHOT:-/opt/onyx-backups/telno-snapshot.sh}
ONYX_HOST=${ONYX_HOST:-root@192.168.1.51}
# The application database is on i1, so the host onyx runs on is also a source.
APP_DB_DIR=${APP_DB_DIR:-/root/telno-backups}
APP_SNAPSHOT=${APP_SNAPSHOT:-/opt/onyx-backups/telno-app-snapshot.sh}
ONYX_CONTAINER=${ONYX_CONTAINER:-onyx}
ONYX_DIR=${ONYX_DIR:-/mnt/onyx/backups}
ONYX_MIRROR_DIR=${ONYX_MIRROR_DIR:-/mnt/onyx/main-pool/backups}
OFFSITE_HOST=${OFFSITE_HOST:-root@192.168.1.54}
OFFSITE_DIR=${OFFSITE_DIR:-/root/onyx-backups}
# The host keys this job trusts, and the only ones. Installed from the repo by the
# README's install step; a run refuses to start if a host it must reach is absent.
KNOWN_HOSTS=${KNOWN_HOSTS:-/etc/onyx-backups/known_hosts}
NTFY_CONTAINER=${NTFY_CONTAINER:-}
NTFY_TOPIC=${NTFY_TOPIC:-estate}

# Host keys are pinned and a mismatch fails the run. This has to be on the command
# line: the proxy's /root/.ssh/config switches checking off for these addresses
# (`StrictHostKeyChecking no`, `UserKnownHostsFile /dev/null`) for the unattended
# estate checks, and `/dev/null` is why every nightly run logged a "Permanently
# added host" warning while verifying nothing. Command-line options win over that
# file, so a host answering with a different key is refused rather than used.
read -r -a SSH_OPTS <<<"${SSH_OPTS:--o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$KNOWN_HOSTS -o GlobalKnownHostsFile=/dev/null -o CheckHostIP=no}"
# shellcheck disable=SC2029  # the remote command expands these locally on purpose
ssh_run() { local host=$1; shift; ssh "${SSH_OPTS[@]}" "$host" "$@"; }

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }

# A failed alert must not fail the run; the journal is the record either way.
notify() {
  [ -n "$NTFY_CONTAINER" ] || return 0
  docker exec "$NTFY_CONTAINER" ntfy publish "$NTFY_TOPIC" "$1" >/dev/null 2>&1 \
    || log "alert failed to send"
}

WORK=
cleanup() { [ -n "$WORK" ] && rm -rf "$WORK"; }
on_error() {
  local rc=$?
  log "FAILED (exit $rc) at line $1; staged set not promoted"
  notify "onyx backup $TS failed (exit $rc) — journalctl -u onyx-backups"
  exit "$rc"
}
trap cleanup EXIT
trap 'on_error $LINENO' ERR

[ -r "$KEY" ] || { log "no passphrase at $KEY"; exit 1; }

# Fail before anything is built or copied if the pin is missing, or if it does not
# cover a host this run has to reach — an unpinned host must not be reached at all.
[ -s "$KNOWN_HOSTS" ] || { log "no pinned host keys at $KNOWN_HOSTS"; exit 1; }
for h in "$TELNO_HOST" "$ONYX_HOST" "$OFFSITE_HOST"; do
  h=${h#*@}
  grep -q "^$h " "$KNOWN_HOSTS" \
    || { log "no pinned key for $h in $KNOWN_HOSTS"; exit 1; }
done

install -d -m 700 "$STAGE"

WORK="$STAGE/$TS"
install -d -m 700 "$WORK"

# Encrypt stdin to $1. Same parameters as the 2026-11-17 set, so either set opens
# with the same command and the same key file.
encrypt_to() {
  gpg --batch --quiet --yes --symmetric \
      --cipher-algo AES256 --s2k-digest-algo SHA512 --s2k-count 65011712 \
      --pinentry-mode loopback --passphrase-file "$KEY" > "$1"
}

log "run $TS: building estate data set"
ssh_run "$TELNO_HOST" "$TELNO_SNAPSHOT" \
  | gzip -6 \
  | encrypt_to "$WORK/estate-data-$TS.tar.gz.gpg"

# The compose file names the image it runs, and that tag changes with every release
# (`telno:2026-11-29-p0011b-loud-secret`). A hard-coded `telno:latest` was right until the
# first dated tag, and then failed every run with "No such image: telno:latest".
if [ -z "${IMAGE:-}" ]; then
  IMAGE=$(ssh_run "$TELNO_HOST" \
    "sed -n 's/^[[:space:]]*image:[[:space:]]*//p' '$TELNO_COMPOSE' | grep -m1 '^telno:'") \
    || { log "cannot read the telno image from $TELNO_COMPOSE"; exit 1; }
fi
[ -n "$IMAGE" ] || { log "no telno image in $TELNO_COMPOSE"; exit 1; }

log "run $TS: exporting $IMAGE"
ssh_run "$TELNO_HOST" "docker save '$IMAGE'" \
  | gzip -1 \
  | encrypt_to "$WORK/telno-export-$TS.tar.gz.gpg"

# The product state — numbers, trunks, extensions, listings, invoices — is not in
# the database the telno container keeps, which holds the voice control plane.
# The only copy of it sits on i1, so a set that omitted it would be a backup of
# the estate that leaves the estate's own data out.
log "run $TS: snapshotting the telno application database on ${ONYX_HOST#*@}"
ssh_run "$ONYX_HOST" "DB_DIR='$APP_DB_DIR' $APP_SNAPSHOT" \
  | gzip -6 \
  | encrypt_to "$WORK/telno-app-db-$TS.tar.gz.gpg"

chmod 600 "$WORK"/*.gpg

# A symmetric packet list proves both files are encrypted blobs and opens neither;
# gpg would have written an unencrypted stream this way instead and the run below
# would be shipping a plaintext archive.
for f in "$WORK"/*.gpg; do
  # Captured rather than piped into grep: gpg exits non-zero on an encrypted
  # packet it cannot open, and pipefail would read that as this check failing.
  packets=$(gpg --batch --list-packets "$f" 2>&1 || true)
  case $packets in
    *'encrypted with 1 passphrase'*) ;;
    *) log "not symmetrically encrypted: $f"; exit 1 ;;
  esac
done

{
  echo "# onyx backup manifest $TS"
  echo "# key: $KEY on $(hostname -f) (600); second copy at $OFFSITE_HOST:$KEY"
  ( cd "$WORK" && sha256sum ./*.gpg )
  echo "# estate-data: sqlite online backup of ${TELNO_HOST#*@} control-plane.db"
  echo "#              plus /opt/telno/docker-compose.yml, .env, ops"
  echo "# telno-app-db: sqlite online backup of the application database in"
  echo "#              ${ONYX_HOST#*@}:$APP_DB_DIR (the only copy of it)"
  echo "# telno-export: docker save $IMAGE from ${TELNO_HOST#*@}"
} > "$WORK/MANIFEST-$TS.txt"

cat > "$WORK/RESTORE.txt" <<EOF
onyx backup set $TS
===================

Ciphertext only, on purpose. The passphrase is at /root/.onyx-backups.key on
proxy.innotel.us and at /root/.onyx-backups.key on i4; it is never stored beside
the ciphertext.

Decrypt and inspect (nothing is written until you redirect it):
  gpg --batch --pinentry-mode loopback --passphrase-file KEY \\
      --decrypt estate-data-$TS.tar.gz.gpg | tar tzf -

Estate data -> a scratch directory:
  gpg ... --decrypt estate-data-$TS.tar.gz.gpg | tar xzf - -C /srv/telno-restore
  # control-plane.db is a complete SQLite database; check it with
  #   sqlite3 /srv/telno-restore/control-plane.db 'pragma integrity_check'

Telno application database -> a scratch directory:
  gpg ... --decrypt telno-app-db-$TS.tar.gz.gpg | tar xzf - -C /srv/telno-app
  # telno-pre-did-<TS>.db is the product database (numbers, trunks, extensions,
  # listings, invoices, tickets); SOURCE.txt records where it came from and what
  # it hashed to there. Check it with
  #   sqlite3 /srv/telno-app/telno-pre-did-*.db 'pragma integrity_check'

Telno image -> docker:
  gpg ... --decrypt telno-export-$TS.tar.gz.gpg | docker load
  # then start it with the docker-compose.yml and .env from the data set, and
  # bind control-plane.db into the telno_telno-data volume.

Prove a restore rather than trusting a listing: run the image against a copy of
the database in a scratch container and require /healthz to answer.
EOF

chmod 600 "$WORK"/*.txt
log "run $TS: manifest and restore notes written"

verify_hashes() {
  local where=$1 actual=$2 want
  want=$( cd "$WORK" && sha256sum ./*.gpg | awk '{print $1}' | sort )
  [ "$actual" = "$want" ] || { log "hash mismatch at $where"; return 1; }
  log "run $TS: verified at $where"
}

# onyx: push once to the pool and once to the USB disk. `incus file push` needs a
# host file, so the ciphertext is staged on i1 briefly and removed in the same
# script that reads it.
log "run $TS: copying to onyx"
ssh_run "$ONYX_HOST" "mkdir -p /tmp/onyx-push-$TS && chmod 700 /tmp/onyx-push-$TS"
scp -q "${SSH_OPTS[@]}" "$WORK"/* "$ONYX_HOST:/tmp/onyx-push-$TS/"

# Every `incus` call below takes stdin from /dev/null. This script arrives over ssh
# as `bash -s`, i.e. on stdin, and incus exec consumes stdin — the first call in
# the block would swallow the rest of the script and leave the set unpushed.
# shellcheck disable=SC2029
onyx_hashes=$(ssh "${SSH_OPTS[@]}" "$ONYX_HOST" \
  "TS='$TS' D='$ONYX_DIR' M='$ONYX_MIRROR_DIR' C='$ONYX_CONTAINER' bash -s" <<'REMOTE'
set -euo pipefail
incus exec "$C" -- mkdir -p "$D/$TS" "$M/$TS" < /dev/null
incus exec "$C" -- sh -c 'chmod 700 "$1" "$2"' sh "$D/$TS" "$M/$TS" < /dev/null
for f in /tmp/onyx-push-"$TS"/*; do
  b=$(basename "$f")
  incus file push "$f" "$C$D/$TS/$b" < /dev/null
  incus file push "$f" "$C$M/$TS/$b" < /dev/null
done
incus exec "$C" -- sh -c 'chmod 600 "$1"/* "$2"/*' sh "$D/$TS" "$M/$TS" < /dev/null
incus exec "$C" -- sh -c 'sha256sum "$1"/*.gpg' sh "$D/$TS" < /dev/null
rm -rf "/tmp/onyx-push-$TS"
REMOTE
)
verify_hashes onyx "$(printf '%s\n' "$onyx_hashes" | awk '{print $1}' | sort)"

# i4: a different machine from the service, the pool and the proxy.
log "run $TS: copying to i4"
ssh_run "$OFFSITE_HOST" "mkdir -p $OFFSITE_DIR/$TS && chmod 700 $OFFSITE_DIR $OFFSITE_DIR/$TS"
scp -q "${SSH_OPTS[@]}" "$WORK"/* "$OFFSITE_HOST:$OFFSITE_DIR/$TS/"
verify_hashes i4 \
  "$(ssh_run "$OFFSITE_HOST" "sha256sum $OFFSITE_DIR/$TS/*.gpg" | awk '{print $1}' | sort)"

# Retention, newest $KEEP. Only directory names that are exactly a timestamp are
# candidates, so the `backups` parent and anything a person left there are
# untouched. This runs only after the new set is copied and verified.
log "run $TS: applying retention (keep $KEEP)"
# shellcheck disable=SC2029
pruned=$(ssh "${SSH_OPTS[@]}" "$ONYX_HOST" \
  "TS='$TS' D='$ONYX_DIR' M='$ONYX_MIRROR_DIR' C='$ONYX_CONTAINER' KEEP='$KEEP' bash -s" <<'REMOTE'
set -uo pipefail
incus exec "$C" -- ls -1 "$D" < /dev/null | grep -E '^[0-9]{8}T[0-9]{6}Z$' | sort -r \
  | tail -n +$((KEEP + 1)) | while read -r d; do
      incus exec "$C" -- rm -rf "$D/$d" "$M/$d" < /dev/null && echo "$d"
    done || true
REMOTE
)
for d in $pruned; do log "pruned onyx $d"; done

pruned=$(ssh_run "$OFFSITE_HOST" "cd $OFFSITE_DIR && ls -1 | grep -E '^[0-9]{8}T[0-9]{6}Z\$' | sort -r | tail -n +$((KEEP + 1))" || true)
for d in $pruned; do
  ssh_run "$OFFSITE_HOST" "rm -rf $OFFSITE_DIR/$d"
  log "pruned i4 $d"
done

log "run $TS: done — $(cd "$WORK" && du -sh . | cut -f1) per destination, 3 destinations"
