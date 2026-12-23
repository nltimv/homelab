# Stage 1 — bootstrap

Ansible for the Proxmox host and the three containers that must keep working
when the Kubernetes estate is down (PLAN.md §5):

| Machine | Address | Job |
|---|---|---|
| Proxmox host `pve` | `10.100.10.41` | repos, single-node cluster, ZFS tiers, VLAN-aware `vmbr0`, host firewall, API tokens, PVE exporter, alert mail; serves `pve-vms1.nltimv.net:8006` |
| LXC `netcore` (110) | `10.100.10.10` | PowerDNS, authoritative for `internal.nltimv.net` only |
| LXC `runner` (111) | `10.100.10.11` | Semaphore UI (`https://semaphore.nltimv.net`), the pinned stage 2 toolchain, the age key, both repos, the iDRAC certificate drop |
| LXC `nas` (130) | `10.100.20.30` | SMB + NFS on `hddpool/nas`, as `nas.nltimv.net` |

Run it from the workstation. It is idempotent: a second run changes nothing.

## Layout

```
group_vars/all/network.yml   symlink to stage 0's: addresses and VLANs are written once
group_vars/all/connection.yml  how Ansible logs in (vault key, pinned host keys)
group_vars/all/lxcs.yml        the three containers: vmid, size, privileges, mounts
group_vars/all/storage.yml     pool and Proxmox storage names
inventory.yml                  pve + the containers, addressed from network.yml
roles/pve_host/                repos, upgrades, /etc/hosts, chrony, mail, SMART/ZED, pvecm, ACME handover
roles/pve_storage/             hddpool, datasets, volblocksize, ARC cap
roles/pve_network/             /etc/network/interfaces + host firewall, under a rollback
roles/pve_api/                 least-privilege users/roles/tokens, PVE exporter
roles/pve_lxc/                 creates the containers with `pct`
roles/lxc_base/                every container: updates, key-only SSH
roles/powerdns/  roles/semaphore/  roles/toolchain/  roles/secrets_root/  roles/nas/
roles/certdrop/                runner: the SFTP-only account OPNsense uploads the iDRAC certificate to
playbooks/bootstrap.yml        once per install: the key-only service account
playbooks/site.yml             everything, in order (host, lxcs, netcore, nas, runner)
playbooks/verify.yml           the stage 1 exit criteria, against the real thing
playbooks/validate.yml         the model, offline (CI runs it)
playbooks/smoke.yml            the job Semaphore's seeded template runs
playbooks/idrac_cert.yml       installs the dropped iDRAC certificate (Semaphore, daily)
playbooks/stage2_secrets.yml   once: the Talos secrets bundle, encrypted into homelab-secrets
playbooks/stage2_access.yml    copies the cluster's kubeconfig and talosconfig to the workstation
tests/render.yml               every template rendered from network.yml and checked (CI)
```

## How it logs in

The same rules as stage 0: secrets only in the SOPS vault, a key-only service
account, pinned host keys, nothing from `~/.ssh`.

- **The key** is `vault_stage1_ssh_private_key`. Ansible (2.19+, `ssh_agent =
  auto`) starts an ssh-agent for the run, loads the key into it and offers only
  that key. The agent dies with the run.
- **The Proxmox host** is reached as `npa_homelab`, a key-only account with
  passwordless sudo, created once by `bootstrap.yml`. Its host key is pinned
  as `pve_ssh_host_key` in `inventory.yml`.
- **The containers** are reached as root with the same key, which `pct create`
  injects. Their host keys are never learned over the network: every run reads
  them with `pct exec` through the pinned host connection
  (`playbooks/_known_hosts.yml`) and writes them to `.run/known_hosts`, the
  only file ssh reads (`-F none`, no global or user known_hosts).

## Prerequisites

1. **Stage 0 is up**, including VLAN 20's DHCP relay. The host already sits at
   `10.100.10.41` on the trunk's untagged VLAN 10.
2. **Proxmox VE 9** is installed on the boot NVMe. `ssdpool` exists (check
   its storage ID under *Datacenter → Storage* against
   `group_vars/all/storage.yml`).
3. **The PERC presents the four SAS drives as raw disks** (PLAN.md §12 #5).
4. **On the workstation:**

```sh
pip install 'ansible-core>=2.19'   # or your distro's, if it is 2.19+
ansible-galaxy collection install -r requirements.yml
sudo dnf install sshpass           # bootstrap.yml only
ln -s ~/code/homelab-secrets/stage1-bootstrap/vault.sops.yml group_vars/all/vault.sops.yml
```

The vault's keys are listed in
`homelab-secrets/stage1-bootstrap/vault.example.yml`.

5. **The service account's key pair**, made once:

```sh
ssh-keygen -t ed25519 -N '' -C npa_homelab@stage1 -f /tmp/npa_homelab_stage1
```

The private half goes into the vault as `vault_stage1_ssh_private_key`, the
public half into `stage1_ssh_public_key` in `group_vars/all/connection.yml`.
Then `shred -u /tmp/npa_homelab_stage1`.

6. **Pin the host key.** At the Proxmox console,
   `cat /etc/ssh/ssh_host_ed25519_key.pub`, and put the first two fields in
   `pve_ssh_host_key` in `inventory.yml`.

7. **Name the bridge port** and the HDD pool's disks in `host_vars/pve.yml`:

```yaml
pve_bridge_port: enp1s0f0          # `ip -br link`: the 10G port facing the switch
pve_hddpool_disks:                 # `ls -l /dev/disk/by-id/`, the four SAS drives
  - /dev/disk/by-id/scsi-...
```

## Running it

```sh
ansible-playbook playbooks/validate.yml               # offline
ansible-playbook playbooks/bootstrap.yml --ask-pass   # once: root's installer password
ansible-playbook playbooks/site.yml -e confirm=create-hddpool,network
ansible-playbook playbooks/verify.yml
```

Each piece can be run on its own: `host.yml`, `lxcs.yml`, `netcore.yml`,
`nas.yml`, `runner.yml`. `host.yml` takes `--tags host,storage,network,api`.

`confirm` takes a comma-separated list; each risky step looks for its own word.

### The two confirmations

- **`confirm=create-hddpool`** — creating `hddpool` destroys what is on the
  disks. The role also refuses any disk that `wipefs` finds a signature on.
- **`confirm=network`** — `/etc/network/interfaces` and the host firewall can
  cut the connection Ansible runs over. Without the confirmation the run
  prints the diff and stops. With it, `roles/pve_network/tasks/guarded.yml`:
  1. snapshots both files and **arms** a transient systemd timer that restores
     them and reloads after 5 minutes,
  2. installs the new files, `ifreload -a`, recompiles the firewall,
  3. **proves** it by dropping the SSH connection and logging in from scratch,
  4. **disarms** the timer only if that worked.

  If the new config locks Ansible out, the host goes back by itself. Keep the
  iDRAC console open for the first run anyway.

### What you do by hand after the first run

- **Commit the API tokens.** `pve_api` writes the OpenTofu and CSI tokens
  straight into `stage1-bootstrap/pve-api-tokens/*.sops.yml` of the
  homelab-secrets checkout the vault symlink points into, encrypted (only the
  age public key is needed). Commit them there.
- **Add the runner's deploy key.** `runner.yml` prints a public key; add it to
  homelab-secrets as a read-only deploy key and run `runner.yml` again so the
  runner checks out the private repo.
- **Back up the age key off-box** (password manager and an offline copy). It is
  the last exit criterion, and the one nothing here can check.
- **Commit the certificate token** (`pve-api-tokens/certs.sops.yml`), the same
  way. Stage 0 reads it from the checkout to upload this host's certificate.
- **Let OPNsense log in to the drop.** Paste the ACME client's SFTP identity
  into `certdrop_authorized_key` (`roles/certdrop/defaults/main.yml` says
  where to find it) and run `runner.yml` again.
- **OPNsense, for the internal zone.** Stage 0 forwards `internal.nltimv.net`
  to netcore. Unbound also needs the zone in *Private Domains* (rebind
  protection otherwise strips its 10.100.x answers) and, if `nltimv.net` is
  DNSSEC-signed, in *Insecure Domains*.

## Design notes

- **The containers resolve through OPNsense** and use the switch SVI of their
  VLAN as gateway, exactly like any other host. netcore is not a resolver.
- **`nas` is privileged.** The kernel NFS server cannot run in an unprivileged
  container. Its `mount=nfsd;rpc_pipefs` feature adds only those two mounts to
  the AppArmor profile Proxmox generates for it. Its UIDs are the
  host's, so household accounts get fixed UIDs (from the vault) and files on
  `hddpool/nas` carry the same owner on the host.
- **The host firewall mirrors the switch.** `cluster.fw` lets the trusted tiers
  (mgmt, clients, VPN) reach SSH and the UI, and opens to VLAN 20 exactly the
  `servers → mgmt` exceptions in `network.yml` that land on the host (8006,
  9221). OPNsense's own address may reach 8006, for the certificate upload.
  Guests are not filtered; that stays the switch's job.
- **Tokens are least privilege and split.** `tofu@pve` can manage VMs but not
  users or ACLs; `kubernetes-csi@pve` can only attach and allocate disks;
  `pve-exporter@pve` is read-only; `cert-deploy@pve` holds `Sys.Modify` on
  this node only, which is what uploading a certificate takes. All are
  privilege-separated.
- **Pinned toolchain** (`roles/toolchain/defaults/main.yml`): exact versions
  with SHA-256. talosctl stays on the Talos line talhelper supports (1.13), and
  verify.yml renders a real config with that Talos and kubectl's Kubernetes.
- **Semaphore** runs on SQLite and binds the runner's VLAN 10 address on plain
  HTTP; people reach it as `https://semaphore.nltimv.net` through HAProxy on
  OPNsense (stage 0). `semaphore_proxy_only: true` then drops :3000 from
  anywhere but OPNsense and the runner itself, with an SSH tunnel as the way
  in when the proxy is down. It comes with a `homelab` project whose `smoke`
  template runs `playbooks/smoke.yml`, and an `idrac-cert` template on a daily
  schedule, and stage 2's jobs (`stage2-cluster/jobs.yml`). Its repo branch is `semaphore_seed_repo_branch` (`main`).
- **Certificates come from OPNsense** (stage 0 README, *Internal HTTPS*). The
  host's is uploaded through the API after every renewal; once it covers
  `pve-vms1.nltimv.net`, `pve_host` removes Proxmox's own ACME domains so the
  two never overwrite each other. Its ACME account and Cloudflare plugin under
  *Datacenter → ACME* are left for you to delete. The iDRAC's lands in
  `/srv/certdrop/idrac` on the runner, and `idrac_cert.yml` imports it over
  Redfish when the iDRAC serves a different one (restarting the iDRAC, not the
  server, on firmware older than 6.00).

## Not here yet

- **Proxmox Backup Server** (phase 2b, §7.7): `hddpool/pbs` is created and
  waiting; the datastore, the B2 S3 datastore and the sync job come next.
- **iDRAC Redfish exporter** (§5.1).
- **restic from the nas to B2** (§7.7).
- **NUMA** is a per-VM setting and belongs to stage 2's VM definitions.

## Confirm against the real thing

| # | Assumption | Where it bites |
|---|---|---|
| 1 | The PERC shows the SAS drives raw (§12 #5) | `hddpool` creation |
| 2 | The existing `ssdpool` storage's volblocksize (§12 #6) | `verify.yml` lists volumes under 16K; they keep it until moved |
| 3 | A privileged container with `mount=nfsd;rpc_pipefs` runs `nfs-server` on this kernel | `nas.yml` |
| 4 | `pveum` privilege names match PVE 9 (`VM.GuestAgent.Audit`, `Mapping.*`) | `pve_api` role creation fails loudly if not |
| 5 | Debian 13's `pdns-server` reads `/etc/powerdns/pdns.d/` | `netcore.yml` |
| 6 | The iDRAC accepts a 3DES/SHA-1 PKCS#12 through `DelliDRACCardService.ImportSSLCertificate` | `idrac_cert.yml` |
| 7 | nftables works inside the unprivileged runner container | `semaphore_proxy_only` |
| 8 | Semaphore's `/schedules` API takes `cron_format` and `template_id` | The seeded daily `idrac-cert` schedule |
