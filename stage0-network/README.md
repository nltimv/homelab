# Stage 0 — network foundation

Ansible for the two devices every other stage depends on: the **HPE 5130** core
switch and the **OPNsense** router.

Two rules, both load-bearing:

1. **Stage 0 is never GitOps.** A reconciler that manages the network it depends
   on cannot roll back its own mistakes: push a bad ACL, lose contact with the
   switch, and the controller that would fix it can no longer reach it. Every
   change here is triggered by hand.
2. **Run it from the workstation, never from the `runner` LXC.** The runner sits
   behind the switch it would be reconfiguring, on a host whose management VLAN
   it might be changing.

## Layout

```
group_vars/all/network.yml     the ONLY place VLANs, subnets and policy are written
inventory.yml                  two devices, both addressed from network.yml
roles/comware/                 renders the full switch config, scp + configuration replace
roles/opnsense/                REST API: route, NAT and port forwards, filter rules, Unbound, Kea, WireGuard,
                               ACME certificates and HAProxy for internal HTTPS
playbooks/validate.yml         model self-consistency, no device contact
playbooks/render.yml           render the switch config into build/, no device contact
playbooks/verify.yml           read-only drift check on both devices, and every HTTPS name
playbooks/apply.yml            converge both devices (explicit confirmation required)
tools/                         the same rendering, validation and drift check without Ansible;
                               tls_check.py checks one name's certificate
tests/                         hardware-free tests of all of the above
```

Everything renders from `network.yml`. Without it the VLAN model would be
hand-maintained in at least five places — 5130 SVIs and ACLs, OPNsense
route/NAT/rules, Kea subnets, Proxmox `bridge-vids` and VM tags, and Cilium's
LB-IPAM pool — and they would drift. Later stages read the same file: stage 1
for `bridge-vids`, stage 2 for node addresses that must sit outside the DHCP and
LB pools, stage 3 for the `CiliumLoadBalancerIPPool`.

`.github/workflows/stage0.yml` runs `tools/` and `tests/` on every change.

## Prerequisites

Stage 0-as-code assumes phase 0a is done and stable — the network is up, and
you have a known-good config to render *toward*.

**On the switch** (once, from the serial console):

```
 ssh server enable
 scp server enable
 local-user <user> class manage
  service-type ssh terminal
  authorization-attribute user-role network-admin
```

**On the router** (once, in the UI): interface assignment, the transit `/30`,
the gateway object pointing at `10.100.99.2`, and an API key under
*System → Access → Users*. Automating this part is where a weekend disappears
and it is exactly the part you need working before Ansible can talk to the box.
While you are there, turn on *System → Configuration → Backups → Git*: it
commits `config.xml` on every change and is how you notice the change made in
the UI at 1am that these playbooks do not know about.

**On the workstation:**

```sh
ansible-galaxy collection install -r requirements.yml --force
# oxlorg.opnsense talks HTTP/2 through httpx, in the Python Ansible runs
# modules with (on Fedora, the system python3):
sudo dnf install python3-httpx python3-h2   # or: pip install 'httpx[http2]'
ln -s ~/code/homelab-secrets/stage0-network/vault.sops.yml group_vars/all/vault.sops.yml
```

The vault supplies `vault_comware_ssh_user`, `vault_comware_ssh_private_key`,
`vault_opnsense_api_key` and `vault_opnsense_api_secret`, and for WireGuard
`vault_opnsense_wireguard_private_key`, `vault_opnsense_wireguard_public_key`
and `vault_opnsense_wireguard_peers`, for dynamic DNS
`vault_opnsense_cloudflare_ddns_token`, and for internal HTTPS
`vault_opnsense_cloudflare_acme_token` and `vault_opnsense_acme_email`.

Dynamic DNS is managed once that token is in the vault: the `os-ddclient`
plugin keeps `ddns.nltimv.com` (zone `nltimv.com`) on the WAN address through
Cloudflare's API. The token needs only *Zone > DNS > Edit* on that zone, and
the A record must already exist there, DNS only (not proxied): ddclient
updates records but never creates them.

WireGuard is managed once the router's private key is in the vault: the
`wg0` instance on the first address of `vpn.subnet`, the service, the peers,
UDP `vpn.listen_port` on the WAN and a pass rule for the tunnel. Each peer is
`{ name, public_key, address }`, with its own address inside `vpn.subnet`;
the device makes its own key pair and only the public half goes in the vault.
Its client config: `Address = <address>/32`, the router's public key,
`Endpoint = ddns.nltimv.com:51820`, and `AllowedIPs = 10.100.0.0/16` for
split tunnel. A peer dropped from the list is not deleted; remove it in the
UI.

Public apps are managed through `public_ingress` in `network.yml`: the router
forwards those ports on the WAN address to a Gateway of the cluster, and only
from the addresses Cloudflare publishes as its own. A port dropped from the list
is not closed; delete its forward in the UI, under *Firewall > NAT*.

`vault_comware_ssh_user` is the switch account the playbooks log in as
(`npa_homelab`, a key-only service account in `comware_users`), and
`vault_comware_ssh_private_key` is the private half of that account's
`public_key` (ECDSA nistp256, unencrypted, as a multi-line YAML `|` string);
the run stops if the two do not match. The switch
playbooks load it into an `ssh-agent` that exists only for the run and stops
when the play ends; ssh runs with `-F none` and only that agent's key, so
nothing in `~/.ssh` (keys, `config`, the desktop agent) is used to log in.
The switch's host key is pinned the same way: `comware_ssh_host_key` in
`inventory.yml` is the only key ssh accepts for it, and `~/.ssh/known_hosts`
is not read. After regenerating the switch's host key, update it from
`ssh-keyscan -t ecdsa 10.100.10.2` (minus the leading address), checked
against `display public-key local ecdsa public` at the console.

Switch passwords are not in the vault: with
`password-control` on, the switch keeps them out of its configuration, so they
are set at the console and this repo never sees them. It is decrypted in
place by the `community.sops` vars plugin, so no plaintext copy is ever written
to disk, and `.gitignore` keeps the symlink itself out of this repo.

## Running it

```sh
ansible-playbook playbooks/validate.yml            # the model, offline
ansible-playbook playbooks/render.yml              # the switch config, offline
ansible-playbook playbooks/verify.yml              # drift, read-only
ansible-playbook playbooks/apply.yml -e confirm=apply
ansible-playbook playbooks/apply.yml -e confirm=apply --limit switches
```

Without Ansible — at a serial console, or in CI:

```sh
tools/validate.py                 # network.yml against its own invariants
tools/render.py -o /tmp/5130.cfg  # the same file Ansible would render
tools/drift.py running.cfg        # diff a captured running config against it
tests/test_stage0.py              # all of the above, plus the drift check itself
```

## Internal HTTPS

Every web UI has a name under `nltimv.net` with a Let's Encrypt certificate
that renews and redeploys itself. The names resolve only inside the network
(Unbound host overrides) and are listed once, in `network.yml` under `https`:

| Name | Served by | Certificate | After each renewal |
|---|---|---|---|
| `router.nltimv.net` | the OPNsense GUI | wildcard `*.nltimv.net` | GUI restarts |
| `semaphore.nltimv.net` | HAProxy on OPNsense, `10.100.97.1` | wildcard | HAProxy restarts |
| `pve-vms1.nltimv.net:8006` | Proxmox itself | its own | uploaded through the Proxmox API |
| `idrac-vms1.nltimv.net` | the iDRAC itself | its own (RSA) | uploaded to the runner over SFTP; a daily Semaphore job installs it |
| `nas.nltimv.net` | the nas LXC (SMB, NFS) | none: a name only | |

OPNsense's ACME client is the one issuer outside the cluster: one account, one
DNS-01 validation with a Cloudflare token scoped to the `nltimv.net` zone
(*Zone > Zone > Read* and *Zone > DNS > Edit*; apply checks both against
Cloudflare before it touches the router), and the plugin's own cron renews 60 days after issue. The wildcard's key never
leaves the router. Proxmox and the iDRAC are break-glass interfaces, so they
serve TLS themselves, each with a certificate for its own name only, and do not
depend on the proxy. The stage 3 cluster keeps cert-manager for its Gateways.

**Publishing a web UI** is one entry under `https.services` with
`proxy: { host, port }`, then `apply.yml`: the name, the HAProxy backend and
the route to it follow, and the wildcard already covers it.

**One public name is answered inside as well**: `auth.nltimv.com`, single sign-on.
`split_dns` in `network.yml` points it at the cluster's internal Gateway, which
has the certificate for it. Everything else in `nltimv.com` resolves as it does
on the internet.

HAProxy listens on its own address, a `/32` on the router's loopback, so the
GUI keeps ports 80 and 443. The switch reaches it through its default route,
like the VPN subnet. Untrusted VLANs never reach it: `router_access` limits
VLAN 20 to DNS, DHCP, NTP and ping on every address the router owns, ahead of
its `destination any` egress rule.

**Once, by hand**, after the first apply that issues the wildcard:

- *System → Settings → Administration*: **SSL certificate** = the
  `*.nltimv.net` certificate, and **Listen interfaces** = the transit (LAN)
  interface only, so the GUI does not also claim ports 80 and 443 on HAProxy's
  address. Renewals then replace the certificate in place.
- Delete the hand-made ACME certificates, account and validation once the
  managed ones work. To adopt the account and validation instead, set
  `opnsense_acme_account_name` and `opnsense_acme_validation_name` to their
  names before the first apply.

**Order on a fresh setup:** stage 1's `host.yml` first, which issues the
Proxmox token this role reads from the homelab-secrets checkout, and
`runner.yml`, which creates the SFTP drop. Then `apply.yml` here. Paste the
ACME client's SFTP identity (*Services → ACME Client → Automations →
homelab_deploy_idrac_vms1 → Show identity*) into stage 1's
`certdrop_authorized_key`, run `runner.yml` again, and the next renewal (or
*Issue/Renew* on the certificate) delivers it.

**Secrets fields** the API never returns (the Cloudflare token, the Proxmox
token) are written when their object is created. After changing one, run
`apply.yml` once with `-e opnsense_acme_rotate_token=true` or
`-e opnsense_acme_rotate_actions=true`.

`verify.yml` connects to every name the way a browser does and fails on a
certificate that does not verify or has under 21 days left, which is what a
renewal that never reached its device looks like.

## What `apply.yml` does to the switch, and why in that order

`configuration replace` converges the device *exactly*: anything not in the
rendered file is removed from it. That is the point — it is what makes drift
meaningful — and it is also how you lock yourself out. So:

1. **`save`** — the safety net reboots to the *saved* config, so the saved
   config must be the known-good one currently running.
2. **arm** — the SAFETY-NET reboot job is configured in a session of its own
   and confirmed with `display scheduler schedule` before anything risky is
   sent. It is not in the saved config, so the reboot removes it.
3. **apply** — `scp` to `flash:` then `configuration replace`.
4. **prove** — reachability, then a full drift check.
5. **disarm and save** — only once step 4 passed. If contact was lost instead,
   nobody disarms anything and the switch reboots itself back within ten
   minutes.

`comware_apply_method` defaults to `merge`, which feeds the same file through
the CLI. It only adds and updates, never removes. Set it to `replace` once
`tools/drift.py --strict` is quiet against the device and `configuration
replace file` has been seen to work on this firmware.

Before step 1, `apply.yml` prints the drift it is about to fix and waits for
Enter; Ctrl-C there changes nothing.

## Adopting a switch that was configured by hand

The rendered file is the *whole* configuration, so before the first
`replace`-mode apply, find everything on the device that this repo does not
model:

```sh
ssh admin@10.100.10.2 'display current-configuration' > running.cfg
tools/drift.py running.cfg --strict
```

Lines under `only on device` and `unmanaged on device` are what `replace` would
delete. Lines the device prints on its own inside a managed block, such as
`port link-mode bridge`, are listed in `comware_drift_ignore` and are not
drift. Each one is a decision: fold it into `network.yml` if it is part of the
model, into `comware_extra_lines` (or `comware_global_lines`) if it is
device-specific — SSH host keys, STP tuning, SNMP, logging hosts — or let it go
if it was never wanted. Iterate until `--strict` is quiet, and only then apply.

## Break-glass

- **Keep a USB-serial adapter within reach of the switch.** VLAN 10 carries
  iDRAC *and* the Proxmox host *and* the switch's own management address, so a
  bad VLAN 10 change removes every remote path simultaneously. Serial to the
  5130 and physical console on OPNsense are the only true fallbacks.
- The SAFETY-NET job reboots the switch ten minutes after an apply unless
  `apply.yml` disarms it. Adjust with `comware_safety_net_delay`.
- Prove it works before you need it: apply a config with a deliberately broken
  VLAN 10 ACL and let the reboot recover it. That is a stage 0 exit criterion.
- OPNsense has no equivalent. Its config history (*System → Configuration →
  History*) and the Git backup are the rollback path, both reached from the
  console if the LAN side is broken.

## What this does not manage

- **The OPNsense bootstrap** — interface assignment, the LAN/transit address,
  the gateway object, enabling the API. One-time, by hand, on purpose.
- **DHCP reservations and household specifics in Kea.** The relayed subnets are
  created if missing; an existing subnet is reported, never rewritten, because
  Kea also holds things this repo does not model.
- **Routing for VLAN 50 (IoT) and VLAN 60 (guest).** Both exist at layer 2
  in `reserved_vlans`, with ports 25-32 and 33-40 labelled for them, but have
  no subnet, SVI, DHCP or policy yet. VLAN 50 is already permitted on the
  Proxmox trunk.
- **Suricata, aliases and any north-south policy beyond per-VLAN egress.**

## Confirm against your own firmware

These are the assumptions this code makes about hardware it cannot ask:

| # | Assumption | Where it bites |
|---|---|---|
| 1 | The 5130 is the **EI** feature set — SVI addressing, `packet-filter`, `dhcp select relay` | Everything |
| 2 | `configuration replace file` exists | `comware_apply_method: replace` — fall back to `merge` |
| 3 | The `scheduler job` / `scheduler schedule` syntax matches | The safety net, which you will not notice is wrong until you need it |
| 4 | `oxlorg.opnsense` module arguments match what the router role passes, and the Kea API paths are current | `roles/opnsense` |
| 5 | Comware echoes well-known ports by name (`dns`, `domain`, `bootps`) | Harmless but noisy: every verify would report drift. Fix the maps in `roles/comware/defaults/main.yml` |
| 6 | `scp -O` (legacy protocol) works against the switch | Copying the config to `flash:` |
| 7 | Filter rules accept `(self)` as a destination, and Virtual IPs accept `lo0` | `router_access`, HAProxy's address (`opnsense_self_network`, `opnsense_proxy_vip_interface`) |
| 8 | The ACME API paths `settings/get` and `certificates/sign/<uuid>` are current | First issuance in `tasks/acme_objects.yml` |
| 9 | `oxlorg.opnsense.nat_destination` makes a port forward with its own pass rule, and a URL table alias loads `cloudflare.com/ips-v4` | `public_ingress`: public apps |
