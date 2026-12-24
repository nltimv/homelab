---
name: update-versions
description: Update pinned versions in the homelab repo - Helm charts, container images, PostgreSQL, Nextcloud, Cilium, Gateway API, Flux, Talos, Kubernetes, the runner's toolchain, Semaphore. Use to check what is outdated, or to upgrade one or all of them.
---

# Updating versions

Every version is pinned, and most are written in one place. Some move together,
and CI fails when they do not.

## Procedure

1. **Find the pins.**

   ```sh
   grep -rnE '^\s+(version|tag|image|imageName):' stage3-platform --include='*.yaml' | grep -v gotk-components
   cat stage2-cluster/talenv.yaml
   grep -nE 'name:|version:' stage1-bootstrap/roles/toolchain/defaults/main.yml
   grep -rnE '_version:' stage1-bootstrap/roles/*/defaults/main.yml
   ```

2. **Look up the newest stable release** of each at its source: the chart's
   repository, or the project's GitHub releases. Do not go by memory. A chart's
   version and its app's version are two numbers.
3. **Read the release notes** of everything between the two versions. Look for
   removed values, changed defaults, CRDs that need a step of their own, data
   migrations, and versions that cannot be skipped.
4. **Compare the chart's values** with the ones set here. Helm ignores a key that
   no longer exists, so a renamed value is a setting that silently stops working:
   `helm show values <chart> --version <old|new>`, and diff.
5. **Edit**, following *What moves together*.
6. **Check** with `task stage3:test`, and `task stage2:test` for anything in the
   table below. Leave to CI what cannot run where you are, and say so.
7. **Open the PR** with a table of old and new versions, what the notes say that
   matters here, and what the person has to run.

Small updates of stage 3 charts can share a PR. Give these one of their own, so
that each can be reverted alone: Cilium, Talos or Kubernetes, Flux, CloudNativePG
and PostgreSQL, Nextcloud, cert-manager, Proxmox CSI, and any major version.

## What moves together

| Update | Also change | After the merge |
|---|---|---|
| Cilium, `infrastructure/controllers/cilium.yaml` | The Gateway API tag, to the version in Cilium's `go.mod`. Then `task stage2:render`, in the same commit | Flux upgrades it, with a short interruption of the network. `stage2-cluster` in Semaphore updates the copy on the nodes |
| Gateway API, the tag in `clusters/homelab/infrastructure.yaml` | The annotation `homelab/gateway-api` in `cilium.yaml`. Never ahead of what Cilium is built against | |
| origin-ca-issuer's chart | The `origin-ca-issuer` tag in `clusters/homelab/infrastructure.yaml` is the chart's `appVersion` | |
| external-dns | Both HelmReleases in its file | |
| Talos, `talenv.yaml` | `talosctl` in the toolchain, same minor version. Its line has to be one that the pinned talhelper supports | `task stage1:runner`, then `stage2-upgrade` in Semaphore |
| Kubernetes, `talenv.yaml` | `kubectl` in the toolchain, same minor version, and one that the Talos version supports. `ENVTEST` and its checksum in `stage3-platform/tests/apply.py`. Then `task stage2:render` | `task stage1:runner`, then `stage2-upgrade` in Semaphore |
| Flux, in the toolchain | `task stage2:tools` to get that version yourself, then `task stage2:render` | Flux updates itself. `task stage1:runner` |
| Another tool in the toolchain | Its `sha256`, from the release's own checksum file | `task stage1:runner` |
| Semaphore, `roles/semaphore/defaults` | Its checksum | `task stage1:runner` |
| Proxmox exporter, `roles/pve_api/defaults` | | `task stage1:host TAGS=api` |

`task stage2:render` uses the `flux` and `helm` on the PATH: Flux at its pinned
version, and Helm 4.

## Take care with

- **Nextcloud**: one major version at a time. The chart's version and the image
  tag are separate, and the tag decides.
- **Talos and Kubernetes**: one minor version at a time, and never back.
  `stage2-upgrade` takes an etcd snapshot first and does one node at a time.
- **CloudNativePG**: a new operator restarts the PostgreSQL instances one by one.
  Ask the person to run `task stage3:restore-drill` before and after. The CI job
  `restore` has to pass.
- **PostgreSQL**: a new minor version is a normal update. A new major version is a
  migration: read CloudNativePG's page on major upgrades, including what it says
  about backups, and make a plan with the person first.
- **Going back**: reverting the commit is enough for most charts, but not for
  anything that migrated its data. Nextcloud, Grafana Loki's schema, Talos and
  PostgreSQL do not go back this way. Say so in the PR.
