# Stage 3 — platform and apps

What the workload cluster runs, reconciled continuously by Flux from `main`
(PLAN.md §7). Stage 2 installs Flux and points it at `clusters/homelab`. A merge
to `main` is a deployment.

| | Internal Gateway | External Gateway |
|---|---|---|
| Names | `<app>.internal.nltimv.net` | `<app>.nltimv.com` |
| Reached from | LAN and WireGuard | the internet, through Cloudflare's proxy only |
| Address | `10.100.20.201` | `10.100.20.200`, port 443 forwarded by the router |
| Certificate | Let's Encrypt wildcard, DNS-01 at Cloudflare | Cloudflare Origin CA wildcard |
| DNS | external-dns writes to PowerDNS on `netcore` | external-dns writes to Cloudflare |

| StorageClass | On | For |
|---|---|---|
| `proxmox-ssd` (default) | `ssdpool` | databases, anything busy |
| `proxmox-hdd` | `hddpool` | bulk data |

## Layout

```
clusters/homelab/            what Flux reconciles, in which order (infrastructure, observability, databases, identity, apps)
  flux-system/               Flux itself, and the source and Kustomization for this repo
  homelab-secrets.yaml       the private repo as a second source
infrastructure/base/         namespaces
infrastructure/controllers/  Cilium, cert-manager, origin-ca-issuer, external-dns, Proxmox CSI
infrastructure/configs/      address pools, issuers, certificates, the two Gateways
observability/controllers/   VictoriaMetrics, Alertmanager, Grafana, Loki, Alloy, iDRAC exporter, metrics-server
observability/configs/       what is measured, alert rules, dashboards, Grafana's address
databases/controllers/       CloudNativePG and its backup plugin
databases/configs/           the PostgreSQL cluster, its backups, a file per app's database
identity/                    authentik, the single sign-on, and its address
identity/blueprints/         what is in authentik: the groups and the login page
apps/                        one directory per app; hello is the smallest example
tools/                       make_secrets.py, validate.py, verify.py, login_link.py, restore_drill.py
tests/                       everything applied to a throwaway API server; made-up measurements for the
                             alert rules; authentik with everything in identity/; a restore in a
                             throwaway cluster
```

## Before the first rollout

1. **Secrets.** `task stage3:secrets` writes them, encrypted, into the
   homelab-secrets checkout; commit and push that. The PowerDNS key and the
   Proxmox token come from stage 1's files. It asks for three Cloudflare API
   tokens:

   | Token | Permissions | Zone |
   |---|---|---|
   | cert-manager | Zone Read, DNS Edit | `nltimv.net` and `nltimv.com` |
   | origin-ca-issuer | SSL and Certificates Edit | `nltimv.com` |
   | external-dns | Zone Read, DNS Edit | `nltimv.com` |

   and for the password of an iDRAC user `exporter` with the role *Read Only*
   (iDRAC Settings > Users). Alerts are mailed with `vault_alert_email` and
   `vault_smtp_relay` from stage 1's vault, so those have to be filled in.

   The backups need a bucket at Backblaze B2, private, with:

   - *Object Lock* on, with a default retention of 30 days in *Compliance* mode.
     Nobody can then delete a backup younger than that, not even with the key
     the cluster holds, and not you either.
   - *Lifecycle Settings*: keep prior versions for 1 day. That is what really
     deletes what has expired and is no longer locked.
   - an application key for this bucket only, *Read and Write*, with *Allow List
     All Bucket Names* ticked.

   `task stage3:secrets` asks for the bucket's name and endpoint, and the key.
   It also asks who can log in: a user name, a name and an email address each.

2. **The NAS.** `task stage1:nas` makes the directory Nextcloud keeps its files
   in.
3. **Node labels.** The `stage2-cluster` job labels the nodes with the Proxmox
   host they are on. Without them no volume can be made.
4. **Internal names.** Unbound on the router needs `internal.nltimv.net` under
   *Private Domains*, see the stage 1 README.
5. **Public names.** In Cloudflare, `nltimv.com` > SSL/TLS > *Full (strict)*.
   Then `task stage0:apply:router` opens port 443, to Cloudflare's addresses
   only, and makes `auth.nltimv.com` resolve to the internal Gateway at home.
   Without this step nothing is public, and single sign-on is not reachable.

`task stage3:verify` checks the result: Flux, certificates, Gateways, the hello
page, monitoring, PostgreSQL and its backups, Nextcloud, single sign-on, and a pod writing to each kind of storage. `-- --public` adds
the way in through Cloudflare, `-- --test-alert` sends an alert to your mailbox.

## Monitoring

<https://grafana.internal.nltimv.net>, user `admin`. The password:

```sh
kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d
```

| | Comes from | Kept |
|---|---|---|
| Metrics | the nodes, Kubernetes, Flux, cert-manager, the Proxmox host and its guests, the server's hardware through the iDRAC | 90 days, 50 GiB on `proxmox-ssd` |
| Logs | every pod, through Alloy into Loki | 30 days, 100 GiB on `proxmox-hdd` |

The *Homelab* dashboard has the things that matter first: pool usage, what is
firing, Flux, guests, temperatures, power and errors in the logs.

metrics-server keeps no history. It answers what a node or pod uses at this
moment, for `kubectl top` and the CPU and memory columns in k9s.

Alerts of severity `warning` and `critical` are mailed, once and then daily
until they are resolved. Silence one in Grafana under Alerting > Silences, with
the *Alertmanager* data source selected.

| Alert | When |
|---|---|
| ZFSPoolFillingUp | `ssdpool` or `hddpool` above 75% (warning), 85% (critical) |
| ProxmoxGuestDown | a VM or container that starts with the host is not running |
| ServerHardwareUnhealthy, DriveWearingOut | the iDRAC reports a part as not healthy, or an SSD with under 10% life left |
| ProxmoxNotReporting, HardwareNotReporting | one of those two sources is silent |
| FluxNotReady | something in Git does not reach the cluster |
| AuthentikDown, AuthentikWorkerDown | nobody can log in with single sign-on, or changes to it are not applied |
| PostgresDown, PostgresCopyMissing | there is no PostgreSQL, or one of its three instances is missing |
| PostgresChangesNotBackedUp, PostgresBackupTooOld | changes do not reach the bucket, or there was no full backup for 36 hours |
| CertificateNotReady, CertificateExpiresSoon | a certificate is not issued, or was not renewed two weeks before its end |

These are in `observability/configs/rules.yaml`. The chart adds the usual ones
for nodes, pods, volumes and the monitoring itself. All of it runs on the one
server, so nothing is mailed when the whole server is down.

Grafana has no storage: dashboards made in it are gone when it restarts. To keep
one, export its JSON to `observability/configs/dashboards/` and list it in the
`kustomization.yaml` there.

## PostgreSQL

One cluster, `postgres` in the namespace `databases`, with a database per app:
a primary and two copies, each on its own node. Apps connect to
`postgres-rw.databases.svc`. A commit waits for one of the copies, so a node can
fail without losing any.

Every change goes to Backblaze within five minutes, and a full backup each
night. Together they can put the database back as it was at any moment of the
last 30 days.

```sh
kubectl -n databases get cluster,backups
task stage3:restore-drill       # do this every quarter
```

The drill builds a second cluster from the bucket, as of a moment it chose,
checks that what was written before is there and what was written after is not,
and removes it again. The apps keep running.

### Putting the database back

After a mistake in the data, or when the cluster is gone altogether:

1. `task stage3:restore-drill`, if there still is a cluster. The next step
   deletes it, and the bucket is then all there is.
2. `flux suspend kustomization databases-configs`, then
   `kubectl -n databases delete cluster postgres` and
   `kubectl -n databases delete backups --all`. That last one deletes the list,
   not what is in the bucket.
3. In `databases/configs/postgres.yaml`, give `serverName` a value that was not
   used before, such as `postgres-2`, and add under `spec`, with the previous
   value as the last line:

   ```yaml
   bootstrap:
     recovery:
       source: bucket
       recoveryTarget:                     # leave out for the latest state
         targetTime: "2026-12-24 09:30:00+01"
   externalClusters:
     - name: bucket
       plugin:
         name: barman-cloud.cloudnative-pg.io
         parameters:
           barmanObjectName: b2
           serverName: postgres
   ```

4. Commit and push, then `flux resume kustomization databases-configs`.
5. `task stage3:restore-drill` once it is ready. That also makes the first full
   backup under the new name.

These lines can stay: they are only read when the cluster is made.

## Single sign-on

authentik, on <https://auth.nltimv.com>, both at home and from the internet. A
login is a passkey, or a password and a code from an authenticator app.

| | Where |
|---|---|
| Groups, the login page | `identity/blueprints/` |
| Who there is, and in which group | the Secret `authentik-people`, in homelab-secrets because this repo is public |
| Passwords, passkeys, sessions, the log of who did what | PostgreSQL, so in its backups |

| Group | For |
|---|---|
| `infra-admins` | the machinery: Grafana, Proxmox, the cluster |
| `household` | the apps everyone at home uses |

authentik applies what changes in Git by itself, within the hour. Something
changed in its web interface is put back only when its blueprint changes, so
change it in Git.

**It is never the only way in.** Everything keeps a login of its own that works
without authentik, and without the cluster.

### People

```sh
sops stage3-platform/identity/authentik-people.yaml     # in homelab-secrets
```

Copy an entry to add someone. Then commit and push, and once authentik has it:

```sh
task stage3:login-link -- <user name>
```

That prints a link that logs in as that person, once, within the hour. There they
choose a password and add a passkey, under *Settings*. The same goes for someone
who lost both. Chat apps that preview a link use it up; send it by mail, or open
it together.

To remove someone, put `state: absent` in their entry, next to `model`. Only
taking the entry out leaves the account as it is.

### The administrator

`akadmin` is the one account that manages authentik itself, for looking at the log
and for repairs. The password:

```sh
kubectl -n authentik get secret authentik-keys -o jsonpath='{.data.bootstrap-password}' | base64 -d
```

It asks for a second factor at the first login. Log in once right after the
installation, and set it up. If that is lost, `task stage3:login-link -- akadmin`.

## Nextcloud

<https://nextcloud.internal.nltimv.net>, at home and over WireGuard. The first
login is `admin`, with:

```sh
kubectl -n nextcloud get secret nextcloud-admin -o jsonpath='{.data.password}' | base64 -d
```

Make an account for each person under *Accounts*. That Secret is only used for
the installation, so changing it later changes nothing.

| | Where | Backed up |
|---|---|---|
| People's own files | `nextcloud` on the NAS, not shared over SMB | ZFS keeps them safe from a failed disk only |
| The folder *Shared* | `shared` on the NAS, the same files as over SMB | the same |
| Accounts, calendars, contacts, shares | PostgreSQL | Backblaze |
| Its code, apps and settings | a volume on `proxmox-ssd` | no; a new installation makes them again |

Nextcloud updates itself when its image tag in `apps/nextcloud/nextcloud.yaml`
changes. It refuses to skip a major version. `occ`, its command line:

```sh
kubectl -n nextcloud exec deploy/nextcloud -c nextcloud -- php occ status
```

## Adding an app

Copy `apps/hello`, and list the new directory in `apps/kustomization.yaml`. The
hostname in an HTTPRoute is all that DNS and certificates need: one label under
the zone of the Gateway in `parentRefs`. Leave out the external route to keep an
app off the internet.

Talos refuses pods that do not meet the `baseline` Pod Security level.
`apps/hello/namespace.yaml` asks for the stricter `restricted`.

### Files shared between pods, or with the NAS

The StorageClasses give a volume to one node at a time. For anything shared,
mount a directory of the NAS. Its files belong to group 2000, and root in a pod
is nobody there:

```yaml
spec:
  securityContext:
    runAsUser: 1000
    fsGroup: 2000
  volumes:
    - name: files
      nfs: { server: 10.100.20.30, path: /srv/nas/shared }
```

A chart that accepts only a claim needs a PersistentVolume with the same `nfs`
block and a PersistentVolumeClaim that names it, both with
`storageClassName: ""` and `ReadWriteMany`.

### Secrets

An app's Secrets go in homelab-secrets, `stage3-platform/apps/`, and are
referred to by name. They arrive before the app does, so its namespace goes in
`infrastructure/base/namespaces.yaml`. Ones that can be made up or asked for
belong in `tools/make_secrets.py`.

### A database

Copy `databases/configs/nextcloud.yaml`, list it in the `kustomization.yaml`
there, and copy the entry `nextcloud-db` in `tools/make_secrets.py`.

## Changing things

| Change | Edit |
|---|---|
| A chart's version or values | its file in the `controllers/` of its layer |
| What is alerted on | `observability/configs/rules.yaml`, with a case in `tests/rules.yaml` |
| Cilium | `infrastructure/controllers/cilium.yaml`, then `task stage2:render`, and commit both. Stage 2's machine config carries a copy |
| Gateway API CRDs | the tag in `clusters/homelab/infrastructure.yaml` and the annotation in `cilium.yaml`; follow the version Cilium is built against |
| Flux | its pin in `stage1-bootstrap/roles/toolchain`, then `task stage2:render`. Flux applies its own new manifests |
| The certificates the iDRAC is checked with | `letsencrypt-intermediates` in `observability/controllers/idrac-exporter.yaml`, then `kubectl -n monitoring rollout restart deployment idrac-exporter`. The log says `unknown authority` when Let's Encrypt has started using a new one |
| Addresses, zones | `network.yml` first; `task stage3:validate` names what has to follow |
| A token or password, the mail settings | `task stage3:secrets -- --rotate <name>` (`--list` shows the names) |

## Design notes

- **Flux adopts the Cilium that stage 2 installed**, as an upgrade of the same
  Helm release. It is never pruned and never uninstalled after a failed
  upgrade, because it is the pod network.
- **cert-manager asks public resolvers only.** Inside the network
  `internal.nltimv.net` is a zone of its own; at Cloudflare it is part of
  `nltimv.net`, and that is where the proof goes.
- **Public records are CNAMEs to `ddns.nltimv.com`**, proxied. They hide the
  home address and follow it when it changes.
- **Proxmox CSI snapshots are off.** They are experimental, need `root@pam`
  rather than an API token, and are full copies.
- **`auth.nltimv.com` is on both Gateways.** At home the router's DNS gives the
  internal one (`split_dns` in `network.yml`), so logging in to Proxmox does not
  need Cloudflare or the internet. The name has to be the same everywhere, because
  apps send browsers to it and a passkey belongs to one name.
- **Nothing waits for `identity`.** Apps start, and keep working for who is logged
  in, while authentik is down.
- **A volume stays on the Proxmox host**, not on a node: it moves to whichever
  VM runs the pod. Deleting a claim deletes the disk.

- **Nextcloud runs as www-data (uid 33) throughout**, not as root, because the
  NAS turns root into nobody. Its Valkey cache is in the same pod and listens
  there only.
- **`databases` is never pruned.** Taking a file out of Git leaves the database
  running; delete it by hand if that is what you want.

## Tests

`task stage3:test`, which CI also runs. `tools/validate.py` compares what is
repeated here with `network.yml` and `storage.yml`. `tests/rules.py` feeds the
alert rules made-up measurements and checks what fires. `tests/apply.py` starts a
real Kubernetes API server, goes through `clusters/homelab` in Flux's order,
renders every chart, and applies the result with strict validation and Talos's
Pod Security level. No controller runs there, so whether things work is for
`task stage3:verify`.

`tests/identity.py`, a CI job of its own, starts authentik with everything in
`identity/`, checks that it applies all of it, and tries to log in.

`tests/restore.py`, a CI job of its own, runs `databases/` for real in a kind
cluster with an S3 server that has Object Lock, and does the restore drill.

## Confirm against the real thing

| # | Assumption | Where it bites |
|---|---|---|
| 1 | Cilium's adoption restarts agents without dropping traffic for more than a moment | First rollout. `flux get helmrelease -n kube-system cilium` |
| 2 | L2 announcements reach clients through the switch: it learns a Gateway's address by ARP on VLAN 20 | Both Gateways |
| 3 | Proxmox's certificate for `pve-vms1.nltimv.net` is trusted from a pod | Proxmox CSI |
| 4 | The Proxmox token from stage 1 has every privilege CSI asks for | The first volume |
| 5 | PowerDNS accepts external-dns's API calls from the servers VLAN | Internal names |
| 6 | The iDRAC answers Redfish requests from the servers VLAN, and its health values are the ones the exporter knows | Hardware alerts |
| 7 | The mail relay accepts port 587 connections from the cluster, and `vault_alert_email` (or `from`) as sender | Alerts by mail |
| 8 | B2 accepts uploads without a checksum header into a bucket with a default retention, and answers `HeadBucket` for a key limited to one bucket | The first backup. `kubectl -n databases logs postgres-1 -c plugin-barman-cloud` |
| 9 | The kubelet can mount `nextcloud/data`, which root on a node may enter but not read | Nextcloud's first start |
| 10 | Cilium serves a ListenerSet's name and certificate on the internal Gateway next to its wildcard | `auth.nltimv.com` at home. `kubectl -n authentik describe listenerset auth` |
