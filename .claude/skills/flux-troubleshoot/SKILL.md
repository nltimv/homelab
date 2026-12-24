---
name: flux-troubleshoot
description: Find out why something merged to main does not run on the homelab cluster. Use when a Flux Kustomization or HelmRelease hangs or fails, a pod crashes, a hostname does not resolve or answer, a certificate is not issued, or task stage3:verify reports FAIL.
---

# When a rollout is stuck

Find the first thing that is broken, and fix it in Git. Most of what reports a
failure is only waiting for something else.

**No cluster from here?** `task stage2:access` fetches a kubeconfig on a machine in
the LAN or VPN. In a cloud session, ask the person to run commands and paste the
output: few at a time, exact, and none that prints a Secret.

Look, do not touch. Everything under *Look* only reads. Ask before anything that
restarts, deletes or suspends, and never fix something with `kubectl edit`: Flux
puts it back.

## Look

```sh
export KUBECONFIG=$PWD/stage2-cluster/clusterconfig/kubeconfig
task stage3:verify -- --no-storage          # everything, in one go
flux get kustomizations                     # which layer, and is it on the commit you expect
flux get helmreleases -A --status-selector ready=false
flux events --for Kustomization/<name>
```

The layers wait for each other, and each is ready only when every object in it is:

| Layer | Waits for |
|---|---|
| `<layer>-secrets` | `infrastructure-base` |
| `infrastructure-controllers` | the CRDs, `infrastructure-secrets` |
| `infrastructure-configs` | `infrastructure-controllers` |
| `observability-controllers`, `databases-controllers` | `infrastructure-controllers`; for the first also its secrets |
| `observability-configs`, `databases-configs` | their controllers, `infrastructure-configs`; for the second also its secrets |
| `apps` | `infrastructure-configs`, `apps-secrets` |

`clusters/homelab/` has the exact list, under `dependsOn`. Start at the first one
that is not ready. `dependency ... is not ready` is never the cause.

| It says | Look at |
|---|---|
| `Reconciliation in progress` for minutes | Some object in that layer is not healthy: `flux tree kustomization <name>`, then `kubectl describe` what is not ready |
| An error about a field or a missing kind | The manifest. `task stage3:test` should have caught it; if it did not, add what it missed |
| `violates PodSecurity` | `kubectl -n <ns> get events`. Fix the security context before you loosen the namespace's label |
| `Secret ... not found`, `CreateContainerConfigError` | Is it pushed to homelab-secrets and in the `kustomization.yaml` there? Is `<layer>-secrets` ready? |
| HelmRelease failed | `flux events -n <ns> --for HelmRelease/<name>`, then the pods |
| A pod crashes | `kubectl -n <ns> logs <pod> --previous`, and `kubectl -n <ns> describe pod <pod>` |
| A claim stays `Pending` | `kubectl -n <ns> describe pvc <name>`; the nodes' `topology.kubernetes.io/region` and `/zone` labels, which `stage2-cluster` sets |
| An NFS mount fails | The directory is not there: `task stage1:nas` |
| Certificate not issued | `kubectl -n gateways describe certificaterequest`, then the logs of `cert-manager` or `origin-ca-issuer` in the namespace `cert-manager` |
| A name does not resolve | Its HTTPRoute has to be `Accepted`; then the logs of `external-dns-internal` or `external-dns-external`. For internal names also Unbound's *Private Domains* (stage 1 README) |
| It resolves, but does not answer | `kubectl -n <ns> get httproute,endpointslices`. Outside the LAN: `task stage3:verify -- --public` |
| It cannot reach a host in another VLAN | The switch blocks it: skill `network-change` |

Logs of pods that are gone are in Grafana, under *Explore*, *Loki*.

Say what you know and what you are guessing. Before you blame a token or a
setting, find the line in a log that says so.

## Fix

1. Make the change in Git, on a branch, with a check that would have caught it
   where that is reasonable: `tools/validate.py`, `tools/verify.py`, or a line in
   the README.
2. After the merge, Flux needs a minute or two. To hurry it along:

   ```sh
   flux reconcile source git flux-system
   flux reconcile kustomization <name>
   flux reconcile helmrelease -n <ns> <name> --reset --force     # when it gave up
   ```

   A Kustomization in the middle of waiting does not notice until its timeout.
   `kubectl -n flux-system rollout restart deployment/kustomize-controller` ends
   the wait, and restarts nothing but Flux.
3. `task stage3:verify`.

If the merge broke something that worked, revert it first and look for the cause
afterwards. That is not enough for anything that already migrated its data.

Never as a try-out: deleting a claim, a namespace, a CRD or the PostgreSQL
cluster, or uninstalling Cilium. Each of those loses data or the network. For the
database, follow *Putting the database back* in the stage 3 README.
