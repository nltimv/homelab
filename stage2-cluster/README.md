# Stage 2 — cluster lifecycle

Builds, upgrades and repairs the workload Kubernetes cluster (PLAN.md §6):
three control-plane and three worker nodes running Talos Linux, as VMs on the
Proxmox host, in VLAN 20.

| Node | Address | VM | Size |
|---|---|---|---|
| Talos VIP (Kubernetes API) | `10.100.20.10:6443` | | |
| `talos-cp1` – `talos-cp3` | `10.100.20.11` – `.13` | 2011 – 2013 | 4 cores, 8 GB, 20 GB disk |
| `talos-w1` – `talos-w3` | `10.100.20.21` – `.23` | 2021 – 2023 | 12 cores, 64 GB, 60 GB disk |

Everything is described here and applied by jobs in Semaphore
(`https://semaphore.nltimv.net`, project `homelab`), which run on the `runner`
container from `main`. Nothing reconciles by itself.

## Layout

```
talconfig.yaml      every node: the only place Talos node configuration is written
talenv.yaml         the Talos and Kubernetes versions
tofu/               the VMs, from talconfig.yaml's node list (bpg/proxmox)
cilium/             cilium.yaml for the machine config, rendered from stage 3's HelmRelease
playbooks/          one playbook per job; tasks/ holds the shared steps
jobs.yml            the Semaphore templates, created by stage 1's runner.yml
tools/              validate.py, render_cilium.py, install_toolchain.py
tests/              node configs rendered and validated; the jobs run against a pretend estate
```

The Talos secrets bundle is `stage2-cluster/talsecret.sops.yaml` in
homelab-secrets. The runner decrypts it with the age key.

## Jobs

| Job | What it does |
|---|---|
| `stage2-plan` | Shows what `stage2-cluster` would do. Changes nothing |
| `stage2-cluster` | VMs → machine configs → etcd → Cilium and a healthy cluster → node labels → Flux. Does only what is missing, so it both builds the cluster and brings it in line with Git |
| `stage2-verify` | The exit criteria: nodes, versions, Cilium, etcd, certificates valid for 30 days, Flux, a recent snapshot |
| `stage2-upgrade` | Talos and Kubernetes to the versions in `talenv.yaml`, one node at a time |
| `stage2-replace` | Destroys one node and builds it again |
| `stage2-etcd-snapshot` | Encrypted etcd snapshot and OpenTofu state, off-box when a bucket is configured |
| `stage2-destroy` | Destroys the cluster after a last snapshot. Asks for its name |

`stage2-verify` (weekly) and `stage2-etcd-snapshot` (daily) have schedules that
are created switched off. Turn them on under *Schedule* once there is a cluster.

Run one job at a time: Semaphore does not stop two different ones from overlapping.

## First build

1. **Stage 1, for the new pieces**: disk images allowed on the `local`
   storage, `curl` on the runner, and the jobs in Semaphore.

   ```sh
   task stage1:host TAGS=storage
   task stage1:runner
   ```

2. **The Talos secrets bundle**, once per cluster, ever. It is generated on the
   runner and encrypted into the homelab-secrets checkout; commit and push it there.

   ```sh
   task stage2:secrets
   ```

3. In Semaphore, run **`stage2-plan`**, read it, then **`stage2-cluster`**, then
   **`stage2-etcd-snapshot`** and **`stage2-verify`**.

4. For `kubectl` and `talosctl` on the workstation (`task stage2:tools`
   installs the pinned versions):

   ```sh
   task stage2:access
   export KUBECONFIG=$PWD/stage2-cluster/clusterconfig/kubeconfig
   export TALOSCONFIG=$PWD/stage2-cluster/clusterconfig/talosconfig
   ```

## Changing things

| Change | Edit | Then |
|---|---|---|
| Talos or Kubernetes version | `talenv.yaml`; keep `talosctl` and `kubectl` in stage 1's toolchain on the same minor version (`task stage1:runner`) | `stage2-upgrade` |
| Machine configuration | `talconfig.yaml` | `stage2-cluster` |
| Add a node | `allocations` in `network.yml`, a node in `talconfig.yaml` | `stage2-cluster` |
| Remove a node | drain it and `kubectl delete node`, then the same two files | `stage2-cluster` with confirm `delete-vm` |
| VM size | `sizes` in `tofu/variables.tf` | `stage2-replace`, node by node |
| Cilium | `stage3-platform/infrastructure/controllers/cilium.yaml`, then `task stage2:render` | Merge: Flux upgrades it. `stage2-cluster` brings the copy on the nodes in line; see the note below |

`stage2-cluster` refuses to change the Kubernetes version of a running cluster
and refuses a plan that deletes a VM, unless told to.

## Repair

| Situation | Do |
|---|---|
| A broken node, worker or control plane | `stage2-replace`. For a control-plane node the other two must be healthy |
| etcd quorum lost, or the whole cluster | `stage2-destroy` (with `skip_snapshot` = `true` if it cannot answer), then `stage2-cluster` with *Restore etcd from* = `latest` or a file name |
| `stage2-cluster` stopped halfway | Fix the cause and run it again |
| The runner is gone | Stage 1 builds it again. Put the newest `tofu-*.tfstate.age`, decrypted, back at `/var/lib/homelab/tofu-state/stage2.tfstate`, and the etcd snapshots in `/var/lib/homelab/etcd-snapshots` |

By hand, on the runner: the credentials are in
`/var/lib/homelab/stage2/clusterconfig/`, rewritten by every job.

## Snapshots

Kept in `/var/lib/homelab/etcd-snapshots` on the runner, the newest 14, encrypted
with the homelab age key (an etcd snapshot holds every Kubernetes Secret).
With `stage2-cluster/backup.sops.yml` in homelab-secrets, each is also uploaded
to a Backblaze B2 bucket; expiry there is the bucket's own lifecycle rule.
Without it the job works, and warns that no copy leaves the machine.

An etcd snapshot is the cluster's objects, not the contents of its volumes.

## Design notes

- **Nodes boot straight at their own address.** VMs start from the Image
  Factory's `nocloud` disk image, and Proxmox's cloud-init drive gives the
  unconfigured node its static address. The job sends the machine config there.
- **OpenTofu ignores a node's disks once it exists.** Talos upgrades itself in
  place, and Proxmox CSI attaches volumes to the VMs that OpenTofu would
  otherwise detach.
- **etcd is bootstrapped once.** The job looks for data on every control-plane
  node first and stops if one does not answer, so a replaced node joins the
  existing cluster rather than starting a second one.
- **Pods get `10.244.0.0/16` and services `10.245.0.0/16`**, both outside the
  network's `10.100.0.0/16`. Talos leaves addresses in these ranges out when it
  picks a node's own, so an overlap keeps etcd and the kubelet from starting.
  Changing them afterwards means building the cluster again.
- **Cilium is in the machine config**, with KubePrism as its API endpoint, so
  nodes become Ready on their own. Stage 3's `HelmRelease` takes it over and is
  the only place its version and values are written. `talosctl upgrade-k8s`
  applies the copy here again, so CI fails when the two differ.
- **Every node is labelled with its Proxmox host** (`topology.kubernetes.io/zone`),
  which is how Proxmox CSI knows where a node's volumes can be.
- **Flux is installed from committed manifests** instead of `flux bootstrap`,
  so nothing on the runner can write to GitHub. The job adds the two Secrets
  that cannot come from Git: the age key, and the runner's read-only deploy key
  for homelab-secrets.
- **The rendered configs stay on the runner**, readable by Semaphore's user
  only, which holds the age key they come from anyway.

## Tests

`task stage2:test`, which CI also runs. The jobs run for real against stand-ins
for `tofu`, `talosctl` and `kubectl` that keep a model of the estate and check
the order of what is done to it. CI also checks that the Image Factory serves
the image and installer that `talconfig.yaml` leads to.

## Confirm against the real thing

| # | Assumption | Where it bites |
|---|---|---|
| 1 | The `tofu` token may download to `local` and import a disk from it | `stage2-cluster`, creating the VMs |
| 2 | Proxmox serves a valid certificate for `pve-vms1.nltimv.net` | Every OpenTofu call |
| 3 | A node in maintenance mode answers at the address from the cloud-init drive (PLAN.md §12 #9) | `stage2-cluster` waits ten minutes, then names the node |
| 4 | Proxmox shows the node's address, through the guest agent (PLAN.md §12 #8) | The VM's *Summary* page |
| 5 | The runner's 10 GB disk holds the provider, the snapshots and Semaphore's clones | Any job |
