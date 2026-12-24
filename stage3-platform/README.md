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
clusters/homelab/            what Flux reconciles, in which order (infrastructure, observability, apps)
  flux-system/               Flux itself, and the source and Kustomization for this repo
  homelab-secrets.yaml       the private repo as a second source
infrastructure/base/         namespaces
infrastructure/controllers/  Cilium, cert-manager, origin-ca-issuer, external-dns, Proxmox CSI
infrastructure/configs/      address pools, issuers, certificates, the two Gateways
observability/controllers/   VictoriaMetrics, Alertmanager, Grafana, Loki, Alloy, iDRAC exporter
observability/configs/       what is measured, alert rules, dashboards, Grafana's address
apps/                        one directory per app; hello is the smallest example
tools/                       make_secrets.py, validate.py, verify.py
tests/                       everything applied to a throwaway API server; made-up measurements for the alert rules
```

## Before the first rollout

1. **Secrets.** `task stage3:secrets` writes them, encrypted, into the
   homelab-secrets checkout; commit and push that. The PowerDNS key and the
   Proxmox token come from stage 1's files. It asks for three Cloudflare API
   tokens:

   | Token | Permissions | Zone |
   |---|---|---|
   | cert-manager | Zone Read, DNS Edit | `nltimv.net` |
   | origin-ca-issuer | SSL and Certificates Edit | `nltimv.com` |
   | external-dns | Zone Read, DNS Edit | `nltimv.com` |

   and for the password of an iDRAC user `exporter` with the role *Read Only*
   (iDRAC Settings > Users). Alerts are mailed with `vault_alert_email` and
   `vault_smtp_relay` from stage 1's vault, so those have to be filled in.

2. **Node labels.** The `stage2-cluster` job labels the nodes with the Proxmox
   host they are on. Without them no volume can be made.
3. **Internal names.** Unbound on the router needs `internal.nltimv.net` under
   *Private Domains*, see the stage 1 README.
4. **Public names.** In Cloudflare, `nltimv.com` > SSL/TLS > *Full (strict)*.
   Then `task stage0:apply:router` opens port 443, to Cloudflare's addresses
   only. Without this step everything internal works and nothing is public.

`task stage3:verify` checks the result: Flux, certificates, Gateways, the hello
page, monitoring, and a pod writing to each kind of storage. `-- --public` adds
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
| CertificateNotReady, CertificateExpiresSoon | a certificate is not issued, or was not renewed two weeks before its end |

These are in `observability/configs/rules.yaml`. The chart adds the usual ones
for nodes, pods, volumes and the monitoring itself. All of it runs on the one
server, so nothing is mailed when the whole server is down.

Grafana has no storage: dashboards made in it are gone when it restarts. To keep
one, export its JSON to `observability/configs/dashboards/` and list it in the
`kustomization.yaml` there.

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
referred to by name. That directory needs a Flux Kustomization of its own next
to `infrastructure-secrets`, which `apps` then depends on.

## Changing things

| Change | Edit |
|---|---|
| A chart's version or values | its file in `infrastructure/controllers/` or `observability/controllers/` |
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
- **A volume stays on the Proxmox host**, not on a node: it moves to whichever
  VM runs the pod. Deleting a claim deletes the disk.

## Tests

`task stage3:test`, which CI also runs. `tools/validate.py` compares what is
repeated here with `network.yml` and `storage.yml`. `tests/rules.py` feeds the
alert rules made-up measurements and checks what fires. `tests/apply.py` starts a
real Kubernetes API server, goes through `clusters/homelab` in Flux's order,
renders every chart, and applies the result with strict validation and Talos's
Pod Security level. No controller runs there, so whether things work is for
`task stage3:verify`.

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
