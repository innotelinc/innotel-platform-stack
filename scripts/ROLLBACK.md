# Rollback authentik to 2026.8.6

Written 2026-12-12. The live stack runs `ghcr.io/goauthentik/server:2026.11.0` in
the incus container `auth` on i2 (192.168.1.52).

Where this file is: `scripts/ROLLBACK.md` in the `innotelinc/innotel-platform-stack`
repo, next to the script that makes the backups, `scripts/authentik-update.sh`. The
backups it names exist only on i2, in `/var/lib/authentik-update/backups`. If you
work from another host, get them first:

    mkdir -p ./authentik-backups
    ssh root@192.168.1.52 'tar -C /var/lib/authentik-update/backups -c .' \
      | tar -C ./authentik-backups -x

## What you need

All three parts are in `/var/lib/authentik-update/backups` on i2 (root only):

| File | What it is |
|---|---|
| `pre-upgrade-20261211T165900Z.dump` | Database dump, 45 MB, made 2026-12-11 16:59, before the upgrade |
| `compose.yml.bak-20261211T165854` | Old compose file, pins `server:2026.8.6` on server and worker |
| `pre-upgrade-20261211T165900Z.list` | Table list of the dump, for a single-table restore only |

The image `ghcr.io/goauthentik/server:2026.8.6` (1.87 GB) is in the `auth` container.

Check it:

    incus exec auth -- docker images | grep 2026.8.6

The files also sit inside the container at `/opt/auth`. Use the copies on the host.
Every command below runs on the i2 host, not on your own machine: `incus` there
reaches the container, and the paths are on that host.

## Rule

Do not roll back the image alone. The 2026.11.0 release changed the database
layout, and those changes do not go backwards. You must restore the dump too.

## Steps

Run these on i2 as root. Stop after any step that prints an error.

1. Save the current state first, so you can go forward again:

       STAMP=$(date -u +%Y%m%dT%H%M%SZ)
       incus exec auth -- docker exec auth-authentik-postgres-1 \
         pg_dump -U authentik -Fc authentik > /var/lib/authentik-update/rollback-to-$STAMP.dump
       incus file pull auth/opt/auth/compose.yml /var/lib/authentik-update/compose.yml.$STAMP
       ls -l /var/lib/authentik-update/rollback-to-$STAMP.dump

2. Stop the app, keep the database and cache up:

       incus exec auth -- docker stop auth-authentik-server-1 auth-authentik-worker-1

3. Put the old compose file back. It is in JSON format; Docker Compose reads it:

       incus file push /var/lib/authentik-update/backups/compose.yml.bak-20261211T165854 \
         auth/opt/auth/compose.yml
       incus exec auth -- docker compose -f /opt/auth/compose.yml config | grep image

   You must see `ghcr.io/goauthentik/server:2026.8.6` two times.

4. Replace the database with the dump:

       incus exec auth -- docker exec auth-authentik-postgres-1 \
         dropdb -U authentik --if-exists authentik
       incus exec auth -- docker exec auth-authentik-postgres-1 \
         createdb -U authentik -E UTF8 -T template0 authentik
       incus exec auth -- docker exec -i auth-authentik-postgres-1 \
         pg_restore -U authentik -d authentik --no-owner --no-privileges \
         < /var/lib/authentik-update/backups/pre-upgrade-20261211T165900Z.dump
       echo rc=$?

   `rc=0` and no error lines means the load is good. This is the same load that
   passed the check below.

5. Start the stack:

       incus exec auth -- docker compose -f /opt/auth/compose.yml up -d
       incus exec auth -- docker ps

   Wait until server, worker and postgres say `healthy`.

6. Test it:
   - Open https://auth.innotel.us and sign in.
   - Check the LDAP outpost on i5 (incus container `monarch`) still answers.
   - Check an application that uses single sign-on.

7. Tell the users. The dump is from 2026-12-11 16:59 Eastern. Anything changed
   after that time is gone.

## Check done on 2026-12-12

- `pg_restore -l` listed 2,935 entries with no errors. Format CUSTOM, version 16.16.
- A test load into a scratch database on the live postgres gave:
  230 tables, 57 users, 49 groups, 64 applications, 11 tokens.
  The scratch database was then dropped.
- The live stack was not changed by the test.

## Keep these files private

The compose file holds passwords and tokens. Keep this folder root only:

    chmod 600 /var/lib/authentik-update/backups/*
    chmod 700 /var/lib/authentik-update/backups

Do not copy the files to a share or a ticket.

Each upgrade run also leaves its own files here: `authentik-<tag>-<stamp>.dump` and
`compose-<stamp>.yml`. `scripts/authentik-update.sh` keeps the last five of each. It
never deletes the three files named above.
