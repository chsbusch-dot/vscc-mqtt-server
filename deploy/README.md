# vscc on the .212 app host

Production home of the VSCC patient-monitor charting stack since the 2026-09-30
migration off the parked VM 242 (`.188`). Classified in homelab-infra ADR-0002 as
bucket A: containerized, GHCR images, LAN only, patient data stays local.

| | |
|---|---|
| URL | `https://vscc.lan.synviron.com`, via caddy-lan and **Authelia**: no login from the LAN since WOR-898, `one_factor` from every other source (see Access below). The app has no login of its own |
| Host | `prd-ubu-apphost` `192.168.1.212`, compose project `vscc` |
| Stack dir on the box | `/opt/apphost/vscc`, a git checkout of this repo, detached at the deployed commit (WOR-1034). It fetches over anonymous HTTPS, so the box holds no credential. That works only while this repo is public: if it ever goes private, the box needs a read-only deploy key before the next deploy, or the fetch fails and `vscc-deploy.sh` exits 3 before compose runs |
| Compose | `docker-compose.yml` (base, the public install) + `compose.production.yml` (overlay) |
| Host ports | **none**. Only `vscc-dashboard` joins the external `edge` network |
| Database | TimescaleDB 2.19.3-pg14, data dir bind-mounted from `/srv/vscc-data/timescaledb` (its own thin VMDK, homelab-owned, fstab by UUID, `nofail`) |
| Session exports | `/srv/vscc-data/sessions` (same disk) |
| On the root disk | the capture export files (`vscc-data` volume, trimmed hourly by the capture container) and EMQX state (`vscc-emqx-data`) |
| Monitor | Philips MP50 at `192.168.1.215`, captured by `vscc-capture` (VSCaptureCLI, LAN mode) |
| Secret | BWS `VSCC_POSTGRES_PASSWORD`, piped at deploy, never on disk |

## How a request flows

```
browser --https--> caddy-lan --forward_auth--> Authelia
                      |
                      +--edge--> vscc-dashboard (nginx, deploy/dashboard-nginx.conf)
                                   /             static app
                                   /api/*        -> vscc-worker:8000   (REST: sessions, settings, exports)
                                   /mqtt         -> vscc-emqx:8083     (MQTT over WebSocket, live data)
                                   /DataExportVSC.json, /ws/stream -> vscc-streamer:8000

MP50 --UDP--> vscc-capture --export files (vscc-data)--> vscc-worker --> EMQX + TimescaleDB
```

The dashboard builds same-origin URLs whenever it is served over https
(vscc-dashboard-client `src/utils/backendUrls.ts`). That keeps every request
behind the one caddy-lan gate and avoids mixed content.

**Access since WOR-898.** Authelia's default policy is `deny`. A bypass rule
lets `lan_clients` in with no login: VLAN1 `192.168.1.0/24` except `.212`
itself, plus the roam-in VPN `192.168.3.0/24`. Every other source (the other
VLANs, `.212` itself) still meets the vscc `one_factor` rule and gets a 302 to
`auth.lan.synviron.com`. The trust is by source address, and VLAN1 also carries
IoT devices. Ahead of forward_auth, caddy-lan answers 403 to any write (POST,
PUT, PATCH, DELETE) whose `Sec-Fetch-Site` is `cross-site` or `same-site`, so
a page on another origin cannot drive the API through a LAN browser.
Same-origin writes and clients that send no `Sec-Fetch-Site` (curl, scripts)
pass. Measured 2026-10-24: from the LAN, `GET /` is 200, and a cross-site
`POST /api/sessions/999999/stop` is 403 while the same request sent
same-origin reaches the worker. From `.212`, `GET /` and `GET /api/sessions`
are 302.

**Capture networking.** Bridge networking is enough. VSCapture's LAN mode is
client-initiated UDP: the association goes to the monitor's port 24105 and the
data comes back on the same flow, so Docker's NAT/conntrack carries the replies.
The monitor is on-link from `.212` (same `/24` on `ens160`, no router hop, so no
inter-VLAN firewall in the path). Host networking is not needed.

**MQTT 1883 is not published.** The worker reaches EMQX on the stack network and
the dashboard uses the WebSocket through the gate. Nothing on the LAN needs raw
MQTT, and the broker is anonymous, so publishing `1883` would expose live vital
signs to every host that can reach `.212`, with no Authelia policy in front and
past ufw (Docker-published ports bypass it). If a LAN consumer ever needs it, publish it deliberately with
authentication and register it in homelab-infra `network/ports.md`.

**Only the worker may publish (WOR-1092).** `deploy/emqx-acl.conf`, mounted over
EMQX's `acl.conf`, keys on the listener, since a username proves nothing on an
anonymous broker. The stack-internal `tcp:default` listener (1883) may publish
and subscribe. Every other listener, including the websocket behind `/mqtt`,
may only subscribe, and the last rule denies the rest. A browser that publishes
is ignored (MQTT 5 QoS 1 gets PUBACK `0x87` Not authorized). Publishing `1883`
on the host would hand that right to the LAN, which is one more reason not to.

## Deploy / update (from the Mac)

```bash
~/VSCode/vscc-mqtt-server/deploy/vscc-deploy.sh            # origin/main
~/VSCode/vscc-mqtt-server/deploy/vscc-deploy.sh <sha>      # any pushed commit
```

The box updates its own checkout: `vscc-deploy.sh` resolves the ref on the Mac,
then over ssh has `/opt/apphost/vscc` run `git fetch origin` and
`git checkout --detach <sha>`. It refuses (exit 5) when a tracked file on the box
is modified, and it stops (exit 3, 5 or 6) unless box HEAD equals the requested
commit afterwards. Nothing restarts on a non-zero exit. The ref must be pushed,
since the box fetches from GitHub and never from the Mac. The commit is also
written to `.deployed-commit` (gitignored), so `git status` on the box stays clean.

Then `deploy/vscc-up.sh` runs on the box. The pre-flight refuses (exit 3) when
`/srv/vscc-data` is not mounted, a data dir is missing, or no database exists yet.
Then it runs `pull` and `up -d`, restarts the dashboard (so it re-reads the
bind-mounted `dashboard-nginx.conf`), and waits until TimescaleDB and the worker
report healthy (exit 4 otherwise). EMQX never restarts alone, because the worker
does not reconnect to a restarted broker (WOR-840): when the running ACL differs
from `deploy/emqx-acl.conf` the script restarts EMQX and the worker together, and
when `up` recreated EMQX it restarts the worker. It exits 4 unless the worker
then holds an EMQX connection.

Check what the box runs:

```bash
ssh chris@192.168.1.212 'git -C /opt/apphost/vscc rev-parse HEAD; git -C /opt/apphost/vscc status --porcelain'
```

**Images** are pinned by digest in `compose.production.yml`. To roll one
forward, replace the digest (the CI `Publish images` workflow pushes `latest`;
read the new digest from GHCR), open a PR, merge, redeploy.

**Rollback:** deploy the previous commit. Each run prints it as `box before:`
and as a ready `rollback:` line:
`~/VSCode/vscc-mqtt-server/deploy/vscc-deploy.sh <previous-sha>`.

**A new box** needs the clone once, before the first deploy:
`git clone https://github.com/chsbusch-dot/vscc-mqtt-server.git /opt/apphost/vscc`
(as `chris`). Until 2026-11-01 the box held a `git archive` copy instead. The
last archive tree is kept as `/opt/apphost/vscc.archive-2026-11-01` and is not
used. The copy before it, `/opt/apphost/vscc.prev` (84dfcfa), was deleted on
2026-11-01 on Chris's word.

## Retention and disk

The worker installs keep-aware retention on every start and whenever
`vscc_settings.retention_hours` changes (the dashboard's Settings panel). It is one
daily TimescaleDB job, `vscc_retention_job`, in place of the stock retention
policies: it drops whole chunks that ended more than `retention_hours` ago, except
a chunk that overlaps a session with `keep = true` (`PATCH /api/sessions/{id}`).
Chunks are 1 day, so a kept session pins about a day of chunk. Dry run, read only:

```sql
SELECT * FROM vscc_retention_plan('72 hours');                       -- as of now
SELECT * FROM vscc_retention_plan('72 hours', now() + interval '1 day'); -- tomorrow's run
```

The same job then trims the 1-minute aggregate `patient_waveforms_1min`
(WOR-1021), per 1-minute bucket because its chunks span weeks: a bucket that ended
more than `retention_hours` ago is deleted unless a kept session overlaps it or a
raw `patient_waveforms` chunk still holds its source rows. Aggregate chunks left
empty past the window are dropped. Dry run, read only:

```sql
SELECT action, reason, count(*) AS buckets, sum(rows) AS rows
FROM vscc_cagg_retention_plan('72 hours') GROUP BY 1, 2;
```

### Never refresh the aggregate by hand over old ranges

`CALL refresh_continuous_aggregate('patient_waveforms_1min', ...)` recomputes the
window from raw data. Where retention already dropped the raw chunks it finds
nothing and **deletes the aggregate rows** there, kept sessions included (tested:
205 rows became 104). The scheduled refresh policy is safe (it only touches
now-1h..now-1min). For a manual refresh use the guard, outside a transaction:

```sql
CALL vscc_refresh_cagg('2026-11-01 00:00+00', '2026-11-02 00:00+00');
```

It refuses with `vscc_refresh_cagg: refused` when any aggregate row in the window
has no raw chunk under it, and otherwise runs the refresh.

Lowering `retention_hours` never drops a kept chunk. Kept chunks grow the disk
until the session is un-kept. The data disk was sized
at about 2x the restored history, so watch it:
`ssh chris@192.168.1.212 df -h /srv/vscc-data`. If it fills, only vscc stops.

## Backups

homelab's restic job on `.212` takes a `pg_dump` of the running database
(consistent) instead of copying the live data directory; see homelab-infra
`backups/apphost-212.md`.

## Checks

```bash
ssh chris@192.168.1.212 'docker compose -p vscc ps; df -h /srv/vscc-data; docker inspect vscc-timescaledb --format "{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}"'
curl -sI https://vscc.lan.synviron.com/ | head -1      # 200 from the LAN, no login (WOR-898 bypass)
ssh chris@192.168.1.212 'curl -sI https://vscc.lan.synviron.com/ | head -1'   # 302 to auth.lan.synviron.com: the gated view outside lan_clients
```
