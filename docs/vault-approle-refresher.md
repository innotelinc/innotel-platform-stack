# The Vault token refresher on the two AppRole products

`ontrak` and `onyx` read `VAULT_TOKEN_FILE` **once, at start**. Both are switched to AppRole
credentials, but neither application speaks AppRole itself, so the switch is a writer for that
file rather than a change to the app: `scripts/vault-approle-token`, run every twenty minutes by
`vault-approle-token@<product>.{service,timer}` and installed on the guest that runs the product.

Two facts make this the placement:

- An AppRole login returns a token that lives **one hour**. Minting one by hand is the same
  outage as the static token it replaces, an hour later.
- The product logs in nowhere. Whatever is in the file at start is what it uses for its whole
  uptime, so the file must be correct before the container starts, not after it fails.

## What it does

1. Reads `VAULT_ROLE_ID`, `VAULT_SECRET_ID`, `VAULT_ADDR` and `TOKEN_PATH` from
   `/etc/vault-approle/<product>.env` (mode 0600) — the same credentials Cerulean issued,
   with the address rewritten to the Vault public name. The `vault:8200` in
   `cerulean/data/vault/approle/<product>.env` only resolves inside the Cerulean compose
   network; it is not usable from a guest.
2. Logs in, writes the token to a temporary file **in the target directory**, `chmod 600`,
   `chown --reference` the existing file (onyx's is not root's), and renames it into place, so
   a reader never sees a half-written token. `VAULT_TOKEN_OWNER=<uid:gid>` and
   `VAULT_TOKEN_MODE` (default `600`) are then applied to the result, so a token that had to
   be **created** is readable by the product too, not only one that already existed.
3. Calls `lookup-self` with the token it just wrote and **exits non-zero** if that is not 200.
   A dead `secret_id` is then a failed unit with a reason, not a file that looks refreshed.

## Install, per guest

Run on the guest that runs the product (both live on i1):

```sh
install -m 0755 scripts/vault-approle-token /usr/local/sbin/vault-approle-token
install -m 0644 systemd/vault-approle-token@.service /etc/systemd/system/
install -m 0644 systemd/vault-approle-token@.timer /etc/systemd/system/
install -d -m 0700 /etc/vault-approle
# The credentials, from the host that holds them:
#   /usr/src/projects/complete/1-primary/cerulean/data/vault/approle/<product>.env
# plus TOKEN_PATH=<the file the product mounts>, and VAULT_ADDR set to the public name.
# Add VAULT_TOKEN_OWNER=<uid:gid the product runs as> whenever that is not root.
$EDITOR /etc/vault-approle/<product>.env      # 0600, root
systemctl daemon-reload
systemctl enable --now vault-approle-token@<product>.timer
systemctl start vault-approle-token@<product>.service
systemctl show -p Result -p ExecMainStatus vault-approle-token@<product>.service
```

`Result=success` and `ExecMainStatus=0` are the verdict; "active (waiting)" on the timer only
says it will run again.

## Verify it is doing the job

```sh
# The file is newer than the last timer run, and the token in it authenticates:
systemctl list-timers 'vault-approle-token@*'
t=$(cat <TOKEN_PATH>); curl -s -o /dev/null -w '%{http_code}\n' \
  -H "X-Vault-Token: $t" https://secrets.<platform>.innotel.us/v1/auth/token/lookup-self
```

The heal is easiest to trust when it is done on purpose: overwrite the file with a revoked
token, run the service, and watch it come back with one that answers 200 — then restart the
product against the file it now holds.

## The file the product is already holding

A container that mounts the token file bind-mounts one **inode**, not a path. Replacing the
file with `mv` therefore leaves the running process reading the token that was there when it
started, however often the timer runs — measured on `.44` on 2026-12-01, where the API still
held a token the job had replaced sixteen minutes earlier, and only a restart picked up the
new one. So the refresher writes through the existing file (`cat tmp > $TOKEN_PATH`) and
falls back to `mv` only when there is no file to write through.

That makes two things worth checking, not one:

```sh
# The token reached the process, not just the host: same inode, same bytes.
stat -c '%i %s' <TOKEN_PATH>
docker exec <container> stat -c '%i %s' <path the product reads>
sha256sum <TOKEN_PATH>; docker exec <container> sha256sum <path the product reads>
```

and the reader has to be able to open it: the file is `0600`, so its owner must be the uid
the product runs as. `signara` runs as uid 100, and its token is `chown 100:101` — a
`root:root` token is mounted and unreadable, which looks exactly like no token at all. That is
why the owner is **declared** in the env (`VAULT_TOKEN_OWNER=100:101`) instead of repaired by
hand afterwards: without it, deleting the token and letting the timer recreate it produces a
`root:root` file the running product cannot read.

## The static token it replaces

Cerulean's bootstrap kept one static token per product under its own `data/vault/token/`, and
`VAULT_PRODUCT_TOKENS` decided which of them it minted and renewed. Once a product's file is
written by this refresher, that copy has no reader, so the migration is finished by:

1. removing the product from `VAULT_PRODUCT_TOKENS` in Cerulean's `.env` — otherwise the next
   start with a change-window admin token mints it again;
2. revoking the token and deleting the file.

Both were done for `ontrak` and `onyx` on 2026-12-01. The other products still read the static
tokens, and nine of them have no consumer at all — see `HUB-SETUP.md` in the operations
checkout.

## When it fails

`no approle creds in env` — the env file is missing a `role_id` or `secret_id`.
`approle login request failed` / `no client_token` — Vault is unreachable, sealed, or the
`secret_id` is dead. Re-issue the credential (`cerulean/docs/vault-approle.md`,
"Re-provisioning an AppRole") and the next run heals the file; only a product restart is then
needed, because the running container is still holding the token it read at start.
