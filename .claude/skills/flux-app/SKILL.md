---
name: flux-app
description: Add, change, expose or remove an app or platform component that Flux runs on the homelab cluster (stage3-platform). Use for a new app or Helm chart, changed chart values, a hostname, a volume, an app's database, NAS files, or taking an app away.
---

# Flux apps

Flux applies `main`, so **a merge is a deployment**. Work on a branch and let CI
check it. Never `kubectl apply` or `helm upgrade` by hand: Flux puts back what
Git says.

Read `stage3-platform/README.md` first, *Adding an app* and *Changing things*.
It has the facts this skill leaves out: the names, the StorageClasses, the NAS.

## Where it goes

| What | Directory | Example to copy |
|---|---|---|
| An app from plain manifests | `apps/<app>/` | `apps/hello` |
| An app from a Helm chart | `apps/<app>/` | `apps/nextcloud`; `infrastructure/controllers/origin-ca-issuer.yaml` for a chart in an OCI registry |
| Something the cluster or other apps rely on | `infrastructure/controllers/`, and what it acts on in `infrastructure/configs/` | `cert-manager.yaml` |
| Metrics, logs, dashboards, alerts | `observability/` | `idrac-exporter.yaml` |

Every new file or directory has to be in the `resources` of the
`kustomization.yaml` beside it, or Flux never sees it.

## Adding an app

Settle these first. Ask only what the request leaves open:

- **Who reaches it?** Internal only, unless the person asked for the internet.
  Before publishing an app, check that it has a login of its own.
- **What does it keep, and where?** A database, a volume, or files on the NAS.
  Volumes and the NAS have no off-site backup; PostgreSQL has. Say so when the
  app keeps something that matters.
- **Which version?** Look up the current one, and pin the exact chart version and
  image tag. Never `latest`, never a range.

Then:

1. **Namespace.** In `apps/<app>/namespace.yaml`, or, if the app has Secrets, in
   `infrastructure/base/namespaces.yaml` (they arrive before the app). Label it
   `pod-security.kubernetes.io/enforce: restricted`, and drop to `baseline` only
   when the app cannot run without root. Say why in a comment.
2. **Workload.** Requests for CPU and memory, a memory limit, a readiness probe,
   and the security context from `hello`.
3. **Helm.** Put the `HelmRepository` in the same file as the `HelmRelease`, with
   `spec.chart.spec`; `tests/apply.py` does not know `OCIRepository` or
   `chartRef`. Copy the `RetryOnFailure` strategies. Read the chart's own
   `values.yaml` at that version instead of guessing keys.
4. **Route.** An `HTTPRoute` on the Gateway `internal`, `external`, or one route
   for each. There is no Ingress controller: turn the chart's ingress off and
   write the route beside the `HelmRelease`, to the Service the chart makes. DNS
   and certificates follow from the hostname, which is one label under
   `internal.nltimv.net` or `nltimv.com`.
5. **Unique names.** Name every object after the app. `tools/validate.py` keeps
   one object per kind and name, so a second `data` claim hides the first.
6. **Secrets, a database, the NAS**: see below.
7. **Tell `tools/verify.py`.** Add a `page(...)` line for the app's address, with
   text that only a working app answers.
8. **Document** what someone running the app has to know in the stage 3 README:
   its address, the first login, what is kept where. Leave it out if there is
   nothing to know.

### Secrets

Use the `manage-secrets` skill. The app refers to a Secret by name; the value
never enters this repo.

### A database

The apps share one PostgreSQL cluster.

1. Copy `databases/configs/nextcloud.yaml` to `<app>.yaml` and list it in the
   `kustomization.yaml` there.
2. Copy the entry `nextcloud-db` in `tools/make_secrets.py`, with `copy=("apps", "<app>")`.
3. Connect to `postgres-rw.databases.svc`, and turn off the database that the
   chart brings along.

`max_connections` in `postgres.yaml` is for all apps together.

### Files on the NAS

- For files people also reach over SMB, mount an existing share.
- For a directory of its own, add it to `nas_app_directories` in
  `stage1-bootstrap/roles/nas/defaults/main.yml`, with the uid the app runs as.
  `task stage1:nas` makes it, and has to run **before** the merge.
- When a chart takes only a claim, copy `apps/nextcloud/storage.yaml`.

### Reaching something outside the cluster

Pods reach the internet, but not the mgmt or clients VLAN, apart from the
exceptions in `network.yml`. A new one is a change for the `network-change`
skill, applied before the merge.

## Changing an app

- **Values, image, chart version**: edit the file in place. For a new version use
  the `update-versions` skill.
- **Storage** is not free to change. A claim cannot shrink or move to another
  StorageClass, and a StatefulSet refuses a new `volumeClaimTemplate`. That is a
  migration of the data; plan it with the person first.
- **Renaming** an object, namespace or release deletes the old one and makes a
  new, empty one.
- **Cilium** also needs `task stage2:render`, in the same commit.

## Removing an app

This deletes data, so find out what the app keeps and tell the person before
opening the PR. Taking it out of `apps/kustomization.yaml` and deleting its
directory has this effect:

| | What happens |
|---|---|
| Workload, route, DNS record | gone within minutes of the merge |
| A volume on `proxmox-ssd` or `proxmox-hdd` | **deleted with its claim, for good**, unless the chart keeps the claim |
| Files on the NAS | stay |
| Database and role | stay, also after their file is gone from Git |
| A namespace in `infrastructure/base` | stays, also after it is gone from Git |

Also remove its file in `databases/configs`, its entries in `make_secrets.py`,
`verify.py`, `namespaces.yaml`, `nas_app_directories` and the README. After the
merge the person deletes the app's files from homelab-secrets, with their lines
in the `kustomization.yaml` there.

List what stays behind, with the command that removes each, and leave running
those to the person.

## Check

```sh
task stage3:validate                           # offline, always
kubectl kustomize stage3-platform/apps         # it builds, and holds what you expect
task stage3:test                               # needs helm, kubectl and the chart repositories
```

Without `task`, run the scripts named in `stage3-platform/Taskfile.yml`. Where
the chart repositories cannot be reached, leave `tests/apply.py` to CI, and say
that you did.

## Hand over

In the PR, list what the person does and in which order. Leave out what does not
apply:

1. Before the merge: `task stage1:nas`; `task stage0:apply:switch`.
2. Before the merge, on the PR's branch: `task stage3:secrets`, then commit and
   push homelab-secrets.
3. Merge.
4. `task stage3:verify`, about fifteen minutes later.

If it does not come up, use the `flux-troubleshoot` skill.
