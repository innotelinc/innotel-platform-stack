#!/bin/bash
# Keep the auth instance's Authentik server and worker on the newest release.
#
# WHY THIS EXISTS
# ---------------
# Nothing on the estate upgraded Authentik. Watchtower only moves untagged
# `:latest` images on monarch, and `monarch-update` manages the media services
# only, so the server and worker sat on 2026.8.6 across three releases until the
# move to 2026.11.0 was done by hand on 2026-12-11. The identity provider is the
# one service every other platform authenticates through, so "we will remember to
# look" is the wrong schedule for it.
#
# WHAT A RUN DOES
# ---------------
#   1. resolve the newest published release from GitHub;
#   2. compare it with the tag the compose project is running, and only ever move
#      forward — a lower published tag is left alone rather than installed over a
#      newer one;
#   3. dump the database and copy the compose file, and put both on the host in
#      AUTHENTIK_BACKUP_DIR, keeping the last five of each — the copies inside the
#      instance go with the instance, and that is when they are wanted;
#   4. rewrite the `ghcr.io/goauthentik/server:` tags, run `compose up -d`, and
#      wait for the readiness endpoint *and* the worker's health;
#   5. put the previous compose file back and restart when either does not settle.
#
# THE OUTPOST GOES WITH IT
# ------------------------
# The LDAP outposts are version-locked to the server they authenticate against —
# an outpost older than the server is exactly what left `jellyfin-ldap` failing
# with `403 Forbidden (Token invalid/expired)` after an earlier hop. So a run also
# moves the outpost image in monarch's compose file (and the `ips` group file that
# mirrors it), health-gated the same way and backed out the same way. Set
# AUTHENTIK_SYNC_OUTPOST=0 to leave the outpost to someone else; the run then only
# reports that the two have drifted apart.
#
# It runs on the i2 host, beside the instance, and reaches it through incus — the
# same shape as `coolify-update`. That host is where `auth` lives, so the timer
# belongs there, not inside an instance that a rebuild would take with it.
#
# Usage:
#   authentik-update             # upgrade if there is a newer release
#   authentik-update --dry-run   # say what would change
#
# Environment (/etc/innotel/authentik-update.env):
#   AUTHENTIK_INSTANCE        incus instance                     (default auth)
#   AUTHENTIK_COMPOSE_DIR     project directory inside it       (default /opt/auth)
#   AUTHENTIK_HEALTH_URL      readiness endpoint, overriding the address
#                             resolved from the instance       (default http://<instance>:9000/-/health/ready/)
#   AUTHENTIK_UPGRADE_TIMEOUT seconds to wait for it to settle  (default 900;
#                             two migrations on a 45 MB database plus the server
#                             start, measured at ~4 minutes for 2026.11.0)
#   AUTHENTIK_BACKUP_DIR      database dumps and compose copies (default /var/lib/authentik-update/backups)
#   AUTHENTIK_UPDATE_LOG      log file                          (default /var/log/authentik-update.log)
#   AUTHENTIK_SYNC_OUTPOST    1 to move the LDAP outpost too    (default 1)
#   AUTHENTIK_OUTPOST_HOST    host that runs monarch            (default 192.168.1.55)
#   AUTHENTIK_OUTPOST_INSTANCE  incus instance                  (default monarch)
#   AUTHENTIK_OUTPOST_DIR     its compose project               (default /usr/src/projects/complete/3-media/monarch)
#   ALERT_WEBHOOK_URL         JSON webhook a failure is POSTed to
#
# Install (timer: weekly, Sunday 04:40):
#   install -Dm755 authentik-update.sh /usr/local/sbin/authentik-update
#   install -Dm644 authentik-update.service /etc/systemd/system/authentik-update.service
#   install -Dm644 authentik-update.timer   /etc/systemd/system/authentik-update.timer
#   systemctl daemon-reload && systemctl enable --now authentik-update.timer
#
# Exit: 0 current or upgraded · 1 upgraded then rolled back · 2 precondition.
set -uo pipefail

INSTANCE=${AUTHENTIK_INSTANCE:-auth}
COMPOSE_DIR=${AUTHENTIK_COMPOSE_DIR:-/opt/auth}
HEALTH=${AUTHENTIK_HEALTH_URL:-}
TIMEOUT=${AUTHENTIK_UPGRADE_TIMEOUT:-900}
BACKUP_DIR=${AUTHENTIK_BACKUP_DIR:-/var/lib/authentik-update/backups}
LOG=${AUTHENTIK_UPDATE_LOG:-/var/log/authentik-update.log}
SYNC_OUTPOST=${AUTHENTIK_SYNC_OUTPOST:-1}
OUTPOST_HOST=${AUTHENTIK_OUTPOST_HOST:-192.168.1.55}
OUTPOST_INSTANCE=${AUTHENTIK_OUTPOST_INSTANCE:-monarch}
OUTPOST_DIR=${AUTHENTIK_OUTPOST_DIR:-/usr/src/projects/complete/3-media/monarch}
OUTPOST_GROUP=${AUTHENTIK_OUTPOST_GROUP:-/usr/src/projects/complete/ips/groups/3-media.yml}
KEEP=5
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

mkdir -p "$BACKUP_DIR" "$(dirname "$LOG")" 2>/dev/null || true

log() { printf '%s %s\n' "$(date -Is)" "$*" | tee -a "$LOG"; }
warn() { printf '%s WARNING: %s\n' "$(date -Is)" "$*" | tee -a "$LOG" >&2; }
die() { # code, message
  local code=$1
  shift
  printf '%s ERROR: %s\n' "$(date -Is)" "$*" >&2
  exit "$code"
}

# Best effort on purpose: a broken alert channel must not hide the failure it is
# reporting — the line is already in the log either way.
alert() { # subject, body
  local subject=$1 body=$2 payload
  printf '%s ALERT: %s — %s\n' "$(date -Is)" "$subject" "$body" | tee -a "$LOG" >&2
  [ -n "${ALERT_WEBHOOK_URL:-}" ] || return 0
  payload=$(printf '%s' "$subject — $body" | tr '\n' ' ' | sed 's/\\/\\\\/g; s/"/\\"/g')
  curl -fsS --max-time 15 -X POST -H 'Content-Type: application/json' \
    -d "{\"text\":\"$payload\"}" "$ALERT_WEBHOOK_URL" >/dev/null ||
    warn "the alert webhook refused the POST — the failure is only in $LOG"
}

inct() { incus exec "$INSTANCE" -- "$@"; }
compose() { inct bash -c "cd '$COMPOSE_DIR' && docker compose $*"; }

# The release API, not the container registry: ghcr needs a token to list tags,
# while this answers anonymously and names the tag in the same shape the images
# use ("version/2026.11.0"). A rate-limited or offline answer is an error, never
# an assumed version.
latest() {
  curl -fsS --max-time 20 -H 'Accept: application/vnd.github+json' \
    https://api.github.com/repos/goauthentik/authentik/releases/latest 2>/dev/null |
    sed -n 's/.*"tag_name": *"version\/\([0-9][0-9.]*\)".*/\1/p' | head -1
}

running() {
  inct grep -hoE 'goauthentik/server:[0-9]+(\.[0-9]+)+' "$COMPOSE_DIR/compose.yml" 2>/dev/null |
    sed 's/.*://' | sort -u
}

# The address is asked for rather than written down: the instance gets a fresh
# DHCP lease when it is rebuilt, and a pinned address that has moved would fail
# the readiness check on a perfectly healthy upgrade and roll every release back.
health_url() {
  local addr
  if [ -n "$HEALTH" ]; then printf '%s' "$HEALTH"; return 0; fi
  # CSV quotes the whole multi-line address list, so the quotes come off before
  # the first line is taken: `"192.168.1.127 (eth0)` is what incus prints for a
  # container with more than one address.
  addr=$(incus list "$INSTANCE" -c 4 --format csv 2>/dev/null | tr -d '"' | head -1 | cut -d' ' -f1)
  [ -n "$addr" ] || return 1
  printf 'http://%s:9000/-/health/ready/' "$addr"
}

worker() {
  local id
  id=$(compose ps -q authentik-worker 2>/dev/null | head -1)
  [ -n "$id" ] || { echo missing; return; }
  inct docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$id" 2>/dev/null || echo missing
}

# Ready means both halves: the HTTP endpoint answers *and* the worker is healthy.
# A server that answers while its worker is still migrating does not process
# outpost connections, which is the failure this gate is for.
settled() {
  local deadline=$((SECONDS + TIMEOUT)) state url
  url=$(health_url) || url=
  while [ "$SECONDS" -lt "$deadline" ]; do
    if [ -n "$url" ] && curl -fsS -o /dev/null --max-time 5 "$url"; then
      state=$(worker)
      case $state in healthy | running) return 0 ;; esac
    fi
    sleep 10
  done
  return 1
}

backup_compose() {
  local stamp bak
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  bak="$COMPOSE_DIR/compose.yml.bak-$stamp"
  inct cp -a "$COMPOSE_DIR/compose.yml" "$bak" || return 1
  inct bash -c "ls -1t '$COMPOSE_DIR'/compose.yml.bak-* 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f" 2>/dev/null || true
  printf '%s\n' "$bak"
}

# The compose copy above sits in the instance's rootfs. A rebuild of `auth` takes
# it along, and a rebuild is exactly when the old compose file is wanted, so each
# run also leaves one on the host beside the dumps, under the same five-run
# rotation. The names are `compose-<stamp>.yml`: the `compose.yml.bak-*` files
# already on the host are the hand-made rollback point, and this never touches
# them. A failed copy is a warning, not a stop: the run's own rollback still has
# the copy inside the instance.
publish_compose_backup() { # container path of the compose backup
  local src=$1 dest stamp
  stamp=$(basename "$src" | sed 's/^compose\.yml\.bak-//')
  dest=$BACKUP_DIR/compose-$stamp.yml
  if incus file pull "$INSTANCE$src" "$dest" >>"$LOG" 2>&1 && [ -s "$dest" ]; then
    chmod 600 "$dest" 2>/dev/null || true
    log "compose backup on the host: $dest ($(du -h "$dest" | cut -f1))"
  else
    rm -f "$dest"
    warn "could not copy the compose backup to the host; the only copy is $src inside $INSTANCE"
    return 1
  fi
  # The stamp may or may not end in Z: `backup_compose` writes `compose.yml.bak-<stamp>`
  # with a plain `%Y%m%dT%H%M%SZ`, but a file copied out by hand does not have to.
  # So match on the shape only; `compose.yml.bak-*` starts with a dot and never matches.
  find "$BACKUP_DIR" -maxdepth 1 -name 'compose-[0-9]*T[0-9]*.yml' -printf '%T@ %p\n' 2>/dev/null |
    sort -rn | tail -n +$((KEEP + 1)) | cut -d' ' -f2- | xargs -r rm -f
}

backup_db() { # release tag
  local dump
  dump=$BACKUP_DIR/authentik-$1-$(date -u +%Y%m%dT%H%M%SZ).dump
  if compose exec -T authentik-postgres pg_dump -U authentik authentik >"$dump" 2>>"$LOG" &&
    [ -s "$dump" ]; then
    log "database dump: $dump ($(du -h "$dump" | cut -f1))"
  else
    rm -f "$dump"
    die 1 "the database dump failed; refusing to upgrade"
  fi
  find "$BACKUP_DIR" -maxdepth 1 -name 'authentik-*.dump' -printf '%T@ %p\n' 2>/dev/null |
    sort -rn | tail -n +$((KEEP + 1)) | cut -d' ' -f2- | xargs -r rm -f
}

set_tags() { # release tag
  local before
  before=$(inct grep -cE 'goauthentik/server:[0-9]+(\.[0-9]+)+' "$COMPOSE_DIR/compose.yml")
  inct sed -i "s|ghcr.io/goauthentik/server:[0-9][0-9.]*|ghcr.io/goauthentik/server:$1|g" \
    "$COMPOSE_DIR/compose.yml" || return 1
  log "moved $before image reference(s) to $1"
}

# --- the outpost ------------------------------------------------------------
# Reached over ssh because it is a different host and a different instance; if
# either is unreachable the run says so and carries on, since the server has
# already been upgraded by then and leaving it unreported would be worse.
remote_outpost() { ssh -o BatchMode=yes -o ConnectTimeout=8 "root@$OUTPOST_HOST" "incus exec $OUTPOST_INSTANCE -- bash -c \"$1\"" 2>/dev/null; }

outpost_tag() { remote_outpost "grep -hoE 'goauthentik/ldap:[0-9]+(\.[0-9]+)+' '$1' 2>/dev/null | head -1 | sed 's|.*:||'"; }

outpost_set() { # release tag
  local f
  for f in "$OUTPOST_DIR/docker-compose.yml" "$OUTPOST_GROUP"; do
    remote_outpost "test -f '$f' && sed -i 's|goauthentik/ldap:[0-9][0-9.]*|goauthentik/ldap:$1|g' '$f'" ||
      warn "could not rewrite $f on $OUTPOST_HOST"
  done
}

outpost_state() {
  remote_outpost "docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' authentik-ldap 2>/dev/null"
}

outpost_settled() {
  local deadline=$((SECONDS + TIMEOUT)) state
  while [ "$SECONDS" -lt "$deadline" ]; do
    state=$(outpost_state)
    [ "$state" = healthy ] && return 0
    sleep 10
  done
  return 1
}

sync_outpost() { # old server tag, new server tag
  local current
  if [ "$SYNC_OUTPOST" != 1 ]; then
    current=$(outpost_tag "$OUTPOST_DIR/docker-compose.yml")
    [ "$current" = "$1" ] || [ "$current" = "$2" ] ||
      warn "the LDAP outpost is still on '$current' while the server is on $2 — AUTHENTIK_SYNC_OUTPOST=0 leaves that to you"
    return 0
  fi
  current=$(outpost_tag "$OUTPOST_DIR/docker-compose.yml")
  if [ -z "$current" ]; then
    warn "cannot read the outpost tag on $OUTPOST_HOST/$OUTPOST_INSTANCE; its version is now unverified"
    return 0
  fi
  if [ "$current" = "$2" ]; then
    log "the LDAP outpost is already on $2"
    return 0
  fi
  if [ "$DRY" = 1 ]; then
    log "would move the LDAP outpost $current -> $2"
    return 0
  fi

  log "moving the LDAP outpost $current -> $2"
  outpost_set "$2"
  remote_outpost "cd '$OUTPOST_DIR' && docker compose up -d authentik-ldap" >>"$LOG" 2>&1 ||
    warn "recreating the outpost reported an error; checking its health anyway"
  if outpost_settled; then
    log "the LDAP outpost is on $2 and healthy"
    return 0
  fi

  warn "the outpost did not settle on $2; putting $current back"
  outpost_set "$current"
  remote_outpost "cd '$OUTPOST_DIR' && docker compose up -d authentik-ldap" >>"$LOG" 2>&1 || true
  if outpost_settled; then
    alert "Authentik $2 is running but the LDAP outpost was rolled back to $current" \
      "the outpost did not become healthy on the new release; it is serving again on the old one"
  else
    alert "the LDAP outpost is unhealthy after a rollback" \
      "monarch's authentik-ldap needs a person now (see $LOG)"
  fi
  return 1
}

# --- the run ---------------------------------------------------------------
[ "$(id -u)" = 0 ] || die 2 "run as root: it reads $COMPOSE_DIR through incus and writes $BACKUP_DIR"
command -v incus >/dev/null 2>&1 || die 2 "no incus on PATH"
command -v flock >/dev/null 2>&1 || die 2 "no flock on PATH"
exec 9>"${AUTHENTIK_LOCK:-/run/lock/authentik-update.lock}" || die 2 "cannot open the lock file"
flock -n 9 || die 2 "another run still holds the lock"

tags=$(running)
[ -n "$tags" ] || die 2 "cannot read a server tag from $COMPOSE_DIR/compose.yml in $INSTANCE"
if [ "$(printf '%s\n' "$tags" | wc -l)" -gt 1 ]; then
  die 2 "the server and worker disagree on their tag ($(printf '%s' "$tags" | tr '\n' ' ')); fix compose.yml first"
fi
cur=$tags
new=$(latest)
[ -n "$new" ] || die 2 "cannot resolve the latest Authentik release from GitHub"

if [ "$cur" = "$new" ]; then
  log "server and worker are already at $new"
  sync_outpost "$new" "$new"
  exit 0
fi
if [ "$(printf '%s\n%s\n' "$cur" "$new" | sort -V | tail -1)" != "$new" ]; then
  log "published release is $new, running $cur; not downgrading"
  exit 0
fi
if [ "$DRY" = 1 ]; then
  log "would upgrade $cur -> $new"
  sync_outpost "$cur" "$new"
  exit 0
fi

log "upgrading $cur -> $new"
bak=$(backup_compose) || die 1 "could not copy compose.yml; refusing to upgrade"
backup_db "$new"
publish_compose_backup "$bak"
set_tags "$new" || { inct cp -a "$bak" "$COMPOSE_DIR/compose.yml"; die 2 "could not rewrite compose.yml; it was left as it was"; }

if ! compose up -d >>"$LOG" 2>&1; then
  warn "compose up failed; putting $cur back"
  inct cp -a "$bak" "$COMPOSE_DIR/compose.yml"
  compose up -d >>"$LOG" 2>&1 || warn "the restart back on $cur also failed"
  settled || warn "the stack is not settled even on $cur — a person needs to look at it now"
  alert "Authentik $cur -> $new failed at compose up and was rolled back" "see $LOG on $(hostname)"
  exit 1
fi

if ! settled; then
  warn "the stack did not settle on $new within ${TIMEOUT}s; rolling back to $cur"
  inct cp -a "$bak" "$COMPOSE_DIR/compose.yml"
  compose up -d >>"$LOG" 2>&1 || warn "the restart back on $cur also failed"
  if settled; then
    alert "Authentik $new did not settle and was rolled back to $cur" "it is running on $cur again; see $LOG on $(hostname)"
  else
    alert "Authentik is not settled on $new or on $cur" "the identity provider needs a person now; compose.yml is back on $cur (see $LOG)"
  fi
  exit 1
fi

log "now on $new, server ready and worker healthy"
sync_outpost "$cur" "$new" || exit 0
log "done"
