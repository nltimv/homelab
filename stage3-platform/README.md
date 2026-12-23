# Stage 3 — platform and apps

What the workload cluster runs, reconciled continuously by Flux from `main`
(PLAN.md §7). Stage 2 installs Flux and points it at `clusters/homelab`.

```
clusters/homelab/flux-system/          Flux itself, and the source and Kustomization that reconcile this repo
clusters/homelab/homelab-secrets.yaml  the private repo as a second source
```

`gotk-components.yaml` is `flux install --export` with the flux version pinned in
`stage1-bootstrap/roles/toolchain`. To upgrade Flux, bump that pin, run
`task stage2:render` and merge: Flux applies its own new manifests.
