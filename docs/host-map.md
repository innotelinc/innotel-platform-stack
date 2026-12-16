# Host map — the addresses that answer

Verified live on **2026-12-12** over SSH to each address, by reading `incus list` and
`incus storage list` on the host that owns each container. The estate is **five Incus
hosts**: `i5` (`.55`) runs five containers, `i2` and `i4` were rebuilt on 2026-11-28 (which
is why neither has its old pools any more — `check-estate-inventory.py` records the pools
each host actually has), and `monarch`, `coolify`, `signara`, `atheniq`, `rizzaura` and
`sage` do not live where the previous version of this page said they did. This page
records where each product actually runs, because a placement written in a roadmap is
only worth what a login to that host confirms.

| Address | Hostname | Kind | What runs there | Verified |
|---|---|---|---|---|
| `192.168.1.51` | `i1` | Incus host (bare metal, 4c / 14.9 GiB; ZFS `tank` + `incus`) | Five containers: `mail` `.15`, `ontrak` `.21`, `onyx` `.60`, `vault` `.73`, `workloads` `.113`. Its root filesystem is the tightest in the estate (~63 % of 98 G). | `incus list`, `incus storage list` |
| `192.168.1.15` | `mail` | container on `i1` | `bulwark` (webmail) in Docker, plus the mail host's own listeners. | `incus exec mail -- docker ps` |
| `192.168.1.21` | `ontrak` | container on `i1` | The OnTrak family, 27 containers: portal, family app/training/sync-api, Genie on `:3400`, family sentinel and Guacamole. | `incus exec ontrak -- docker ps` |
| `192.168.1.60` | `onyx` | container on `i1` | The estate's object store (`onyx-platform`: objectstore, api, appd, davd, storaged, backupd), with the USB `main-pool` disk; console `:2080`, backup mirror `:2091`. | `incus exec onyx -- docker ps` |
| `192.168.1.73` | `vault` | container on `i1` | Vaultwarden, Linkwarden (with its postgres and meilisearch), the atheniq console and registrar SSO. | `incus exec vault -- docker ps` |
| `192.168.1.113` | `workloads` | container on `i1` | `mintmark-web`. | `incus exec workloads -- docker ps` |
| `192.168.1.52` | `i2` | Incus host (4c / 26.8 GiB; one `dir` pool, `tank`, on the 455 G root) | **Rebuilt on 2026-11-28.** Five containers — `auth` `.127`, `genie-preview` `.24`, `nas` `.89`, `regcache` `.79`, `subscribe` `.58` — and 29 host-Docker containers. (The `helper-sudo` helper was removed on 2026-12-16.) | `incus list`, `incus storage list` |
| `192.168.1.127` | `auth` | container on `i2` | Authentik — server, worker, postgres, redis. The estate's IdP: `auth.innotel.us`, outpost `:9000`. | `incus exec auth -- docker ps` |
| `192.168.1.24` | `genie-preview` | container on `i2` | `ontrak-preview`'s Genie build. | `incus exec genie-preview -- docker ps` |
| `192.168.1.89` | `nas` | container on `i2` | The SMB/NAS host: smbd on `:139`/`:445`, HTTP `:80`, `:8099`; no Docker workloads. | `ss -ltn`, `systemctl is-active smbd` |
| `192.168.1.79` | `regcache` | container on `i2` | `registry` — the estate's image registry. | `incus exec regcache -- docker ps` |
| `192.168.1.58` | `subscribe` | container on `i2` | `subscribe-portal`. | `incus exec subscribe -- docker ps` |
| `192.168.1.53` | `i3` | Incus host (bare metal, 4c / 15 GiB; ZFS `incus` 362 G + `tank`) | Six containers: `apps` `.124`, `blueprint` `.76`, `distro` `.61`, `genesis` `.66`, `haproxy` `.126`, `magnate` `.57`. `rizzaura` `.62` and `sage` `.94` left for `i4`. | `incus list`, `incus storage list` |
| `192.168.1.124` | `apps` | container on `i3` | Empty: no Docker workloads, and no listener beyond systemd-resolved. Its address was DHCP until 2026-11-29 and is now pinned in `/etc/netplan/10-lxc.yaml`. | `ss -ltn`, `ip -4 addr` |
| `192.168.1.76` | `blueprint` | container on `i3` | The `blueprint` app on `:8787`. | `ss -ltn` |
| `192.168.1.61` | `distro` | container on `i3` | `distro-control-plane` on `:20140` (`/health` → 200). | `incus exec distro -- docker ps` |
| `192.168.1.66` | `genesis` | container on `i3` | `genesis`. | `incus exec genesis -- docker ps` |
| `192.168.1.126` | `haproxy` | container on `i3` | The estate's haproxy: `:80` plus stats on `:8404`. | `ss -ltn` |
| `192.168.1.57` | `magnate` | container on `i3` | `magnate` (Next.js, `:3002`) with its `vault-tunnel` to the proxy host. | `incus exec magnate -- docker ps`, `systemctl is-active vault-tunnel` |
| `192.168.1.62` | `rizzaura` | container on `i4` | `rizz-community`, `rizz-admin`, `rizz-rankings`, `rizz-api` and `rizz-app`. | `incus exec rizzaura -- docker ps` |
| `192.168.1.94` | `sage` | container on `i4` | The sage app on `:443` (`node /opt/sage/server.mjs`, served as `https://sage.innotel.tech`), plus kokoro and stt on loopback-only `:8880`/`:8881`. Its public door moved to the Coolify host (`192.168.1.85:8791`) on 2026-12-12; the container itself still runs on `i4`. | `ss -ltn` |
| `192.168.1.54` | `i4` | Incus host (4c / 26.8 GiB; one `dir` pool, `tank`) | **Rebuilt on 2026-11-28.** Eight containers — `atheniq` `.59`, `copilotkit` `.114`, `dns` `.74`, `proxy` `.71`, `rizzaura` `.62`, `sage` `.94`, `terminal` `.22`, `vpn` `.43`. | `incus list`, `incus storage list` |
| `192.168.1.114` | `copilotkit` | container on `i4` | The k3d CopilotKit cluster (moved here from `i5` on 2026-11-28); web `:34283`, api `:33005`. | `incus exec copilotkit -- docker ps` |
| `192.168.1.71` | `proxy` | container on `i4` | The edge, 19 containers: `cerulean-npm` (with its db and backup UI), Technitium DNS, `cerulean-vault`, `omniroute` behind `gateway-sso`, the metrics stack (Prometheus/Grafana/node-exporter), `ntfy` host-networked on `:2586`, orion SSO and the deploy listener. | `incus exec proxy -- docker ps` |
| `192.168.1.74` | `dns` | container on `i4` | `technitium` with `technitium-sso` and its redis: DNS on `:53`, console `:5380`/`:53443`, SSO on `:14015`. | `incus exec dns -- docker ps` |
| `192.168.1.22` | `terminal` | container on `i4` | `termix` on `:8080`, `guacd` `:4822`, `zapit` `:5150`, `zapit-landing` `:8081`. | `incus exec terminal -- docker ps` |
| `192.168.1.43` | `vpn` | container on `i4` | The WireGuard VPN (`wg0`, 10.7.0.2) with listeners on `:10000`, `:8833` and `:5349`. | `ss -ltn`, `ip -4 addr` |
| `192.168.1.55` | `i5` | Incus host (bare metal, 8c / 30.3 GiB; ZFS `incus` 1.70 T) | Five containers: `atlas` `.90`, `coolify` `.85`, `monarch` `.56`, `signara` `.44`, `telno-turn` `.96`. It is the most committed host in the estate (~75 % of RAM in Incus limits). | `incus list`, `incus storage list` |
| `192.168.1.59` | `atheniq` | container on `i4` | 22 containers: the tutor LMS and CMS (web and workers), `generation-sso`, and the `atheniq`/`zeus`/`innotel` landings. | `incus exec atheniq -- docker ps` |
| `192.168.1.90` | `atlas` | container on `i5` | `atlas-gitea` (with its db) and `atlas-convex` (with its dashboard). | `incus exec atlas -- docker ps` |
| `192.168.1.85` | `coolify` | container on `i5` | The deploy panel — `coolify`, its db, redis, proxy and sentinel, plus the apps it deploys (`f2b-portal`); `https://deploy.innotel.us`, `:8000`. Since 2026-12-12 it also publishes the Sage app on `:8791`, which `sage.innotel.tech` now dials over plain HTTP. | `incus exec coolify -- docker ps` |
| `192.168.1.56` | `monarch` | container on `i5` | The media estate, 35 containers: Jellyfin, the *arr stack and their 11 `*-sso` sidecars, clipbucket, homarr and requestrr. | `incus exec monarch -- docker ps` |
| `192.168.1.44` | `signara` | container on `i5` | `signara` api and frontend with postgres and redis, Alertmanager, the backup unit and its metrics, and a DNS probe. | `incus exec signara -- docker ps` |
| `192.168.1.96` | `telno-turn` | container on `i5` | The Telno TURN server. | `incus exec telno-turn -- docker ps` |

Every one of these addresses is reached as **root over SSH** with the estate
credential held in the operator store. The credential itself never belongs in this
repository, in a roadmap, or in a committed `.env`. The hosts do not all share one
password, so the checker accepts a per-address override.

## Authoritative DNS

The estate has **one** authoritative nameserver: Technitium, `cerulean-technitium`
inside the `proxy` container at `192.168.1.71`. `ns1.innotel.us` and
`ns2.innotel.us` are two names for that one server, not two machines — both answer
from the same process and the same zone files, and the zone they serve is the only
copy. There is no offsite secondary to keep in step.

`dns-secondary-sync.timer` was the assumption that there was one: every fifteen
minutes it exported the zone files, `scp`'d them off the estate and compared serials.
It had been failing on a refused key for days, and on 2026-11-29 the timer, the unit
and the script were removed rather than repaired — a push to a server that does not
exist cannot be proved, and the failed unit every fifteen minutes was the only thing
it produced. `check-npm-vhost-dns.py` remains the check that every published name
still resolves.

## Name resolution

Every command in these docs says `ssh i1`, not `ssh root@192.168.1.51`, so the five
names have to resolve on whichever host you are standing on. `hosts/estate-hosts` is
that block:

    # Estate hostnames — docs/host-map.md
    192.168.1.51 i1
    192.168.1.52 i2
    192.168.1.53 i3
    192.168.1.54 i4
    192.168.1.55 i5

Append it to `/etc/hosts` on a rebuilt host — it is not something the stack install
writes, and those five addresses are the whole of it. Every host is live now: there is
no parked host left to explain, and `i1`…`i5` are the names this page and the checks
use. A host missing the block fails every name-based `ssh` with
`Could not resolve hostname`, which reads like a network outage rather than a missing
line (`i4` was in exactly that state on 2026-11-17).

## Published names

The public name an app answers on is not always the container's name. Read the
edge before concluding a product is unreachable:

| App | Public name | Upstream | Notes |
|---|---|---|---|
| clipbucket | `tube.innotel.us` | `192.168.1.56:14011` | NPM proxy host 295, wildcard cert, not a `*.monarch` name |
| iptv | `tv.monarch.innotel.us` | `192.168.1.56:14012` | NPM proxy host 162 |
| genie wildcard | `*.genie.innotel.us` | `192.168.1.21:3400` | NPM proxy host **207**, `ssl_forced`, websockets. Pointed at `192.168.1.24:3400` (an empty `genie-preview`) until 2026-11-21, so every wildcard name answered **502** while `genie.innotel.us` itself was live; row and `207.conf` both moved, verified `200`. |
| radarr | `movies.innotel.us` | `192.168.1.56:14002` | 301 to the alias |
| lidarr | `mp3.innotel.us` | `192.168.1.56:14003` | 301 to the alias |
| whisparr | `xxx.innotel.us` | `192.168.1.56:14004` | 301 to the alias |
| learner portal | `lms.innotel.us` | *(retired)* | **Folded into `atheniq.courses` 2026-11-13.** The name had neither a record nor a loaded vhost; `227.conf` on the proxy host was an **orphan** (NPM's live data dir is `/usr/src/proxy/data`, so nothing ever loaded that file). Fixed: `A 73.68.203.71` added to Technitium (zone `innotel.us`, SOA 676 → 677, TTL 300) and redirection host `36` 301s to `https://atheniq.courses`. Verified: `301 → https://atheniq.courses/`, follow-through **200** at `/catalog/`, LE cert `CN=lms.innotel.us` valid to 2027-01-15, `:80` → 301 https. Legacy prefixes are mapped rather than left dead: `/learn`, `/home` → `/catalog/`; `/student`, `/my-learning` → `/dashboard/` (both verified 200 after follow-through), while `/courses`, `/catalog`, `/dashboard` keep the pass-through. |

`apps.lms.innotel.us` is this estate's superseded-name pattern: a **CNAME to the apex**
(`innotel.us` → `73.68.203.71`) plus a redirection host (`35`) that 301s to
`https://apps.atheniq.courses`. Verified 2026-11-12: the CNAME resolves and the name
answers `301`.

Two failure modes are worth knowing, because both look like "the edge is configured":

1. **A record missing while the vhost exists.** The name does not resolve at all.
2. **A vhost file that nothing loads.** `proxy_host/227.conf` sat on the proxy host for
   `lms.innotel.us` while NPM's live data dir is `/usr/src/proxy/data` — the file was
   outside it, so `nginx -T` never contained the name, and 443 fell through to the
   default server, which has `ssl_reject_handshake on`. The client symptom is
   `TLS alert, unrecognized name`, not a proxy error.

Check the *loaded* configuration, not the file on disk: `nginx -T | grep server_name <name>`
must match. `docker exec cerulean-npm nginx -T` is the only trustworthy answer.

All eleven sidecars authenticate against the single Authentik provider
**`Monarch-media` (PK 37, client `monarch-media`)**. Its redirect list is the
authority on which callback is legal: in this pass it held 19 URIs and was missing
`radarr`, `lidarr`, `whisparr`, `clipbucket` and `iptv`, so those five answered
`400 invalid, or mismatching redirection URI`. Those five names were added (24
total), so each sidecar's own hostname is legal, and every one now redirects into
the login flow. The two real public names, `tube.innotel.us` and
`tv.monarch.innotel.us`, were already registered: the aliases worked before this
pass, and it was the `*.monarch` names that did not.

## The gateway is behind two doors, and only one is Authentik

`192.168.1.71:20128` is `gateway-sso` (oauth2-proxy) in front of OmniRoute, which
itself is published on loopback only. The proxy already exempts the routes that
must answer without a session:

```
--skip-auth-route=^/v1/
--skip-auth-route=^/healthz$
--skip-auth-route=GET=^/api/system/version(\?.*)?$
--skip-auth-route=^/api/auth/login(\?.*)?$
--skip-auth-route=^/api/keys(\?.*)?$
```

So `/api/system/version` never touches Authentik — the `401 AUTH_001` it returns is
**OmniRoute's own** auth. `/api/health` and `/api/monitoring/health` answer JSON
without a session, but neither carries a version, so a version probe cannot avoid
the gateway login. Distro's probe authenticates with `GATEWAY_ADMIN_PASSWORD` and
now records `gateway version: 3.8.53 — pin none → unpinned`.

## Re-apply, not rebuild

Redeploying a project here means re-applying its own compose file from its own
working directory, with the env file that project needs:

```bash
# 192.168.1.56
cd /usr/src/projects/complete/3-media/monarch
docker compose -p monarch --env-file .env -f docker-compose.yml up -d --no-build
cd /usr/src/projects/complete/ips/extensions/monitoring
docker compose -p innotel-metrics --env-file .env.host -f docker-compose.host.yml up -d --no-build

# 192.168.1.61
cd /opt/distro
docker compose -p distro --env-file .env -f docker-compose.yml up -d --no-build

# 192.168.1.71 (the gateway needs its host secrets or both SSO containers crash-loop)
cd /usr/src/projects/complete/ips/extensions/llm
docker compose -p innotel-gateway --env-file .env.host -f docker-compose.host.yml up -d --no-build
```

`--env-file` is not optional where a stack keeps its real values there: omitting it
on `innotel-gateway` leaves `cookie-secret`, `client-id` and the Redis password
empty, and the containers restart with `missing setting: cookie-secret`. When
nothing in the config changed, `up -d` leaves the containers running — that is a
healthy re-apply, not a rebuild.

## Checking this page

`scripts/check-host-map.py` reads the table above and logs in to each address,
failing when the hostname that answers is not the one written down:

```bash
scripts/check-host-map.py                       # key-based SSH as root
scripts/check-host-map.py --ssh 'sshpass -p "$ESTATE_PASSWORD" ssh' \
  --ssh-for 192.168.1.51='sshpass -p "$I1_PASSWORD" ssh'
```

Credentials come from the environment or an agent, never from this repository. The
check verifies reachability, the hostname, and that dockerd answers; it does not
compare container counts, which move with normal operation. SSH to these hosts
sheds sessions under load, so a host is retried (`--retries`, default 3) before it
is reported as a mismatch — a reset is a network event, not a placement error.

## Placement corrections from this pass

- **There is no `192.168.1.30`.** It does not answer, and it is not a host in the
  estate. `docs/versions.md` previously recorded Zeus and Capstone as "server 2
  (192.168.1.30)"; that cell now reads "server 2 (address unverified)" until a login
  confirms the real address.
- **`192.168.1.74` answers now.** It is the `dns` container on `i4` (table above):
  Technitium with its SSO sidecar, DNS on `:53`.
- **`.56`, `.61` and `.71` are Incus containers with their own LAN address and their
  own dockerd**, not separate machines. `hostname` reports `monarch`, `distro` and
  `proxy` respectively.
- **`gateway.innotel.us` and `192.168.1.71:20128` are the SSO edge, not the gateway
  API.** The OmniRoute dashboard is published on loopback only
  (`127.0.0.1:20128`); `:20128` on the LAN is `gateway-sso`, which answers
  `/api/system/version` with `401 AUTH_001` and redirects `/api/health` to the
  Authentik flow. A control plane that probes the gateway must either log in and
  reuse the cookie, or talk to a route that answers JSON without the proxy.
