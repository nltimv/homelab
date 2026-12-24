---
name: manage-secrets
description: Add, rotate or remove a secret for the homelab - passwords, API tokens and keys in the private homelab-secrets repo, for Flux apps (stage 3) and for the Ansible vaults (stages 0 to 2). Use when an app needs a password or token, or one has to be replaced.
---

# Secrets

Values live only in the private repo `homelab-secrets`, encrypted with SOPS. This
repo is public and refers to them by name.

- Never write a value in this repo, a PR, a commit message or the chat, and never
  ask the person to paste one. Do not print one either: no `sops decrypt`, no
  `kubectl get secret -o yaml`, no `flux debug ... --show-values`.
- The person runs the commands that ask for a value. They need the age key and
  the homelab-secrets checkout, which is on their workstation.
- A value that was committed in plaintext, or shown in a chat, is burnt. Rotate
  it; deleting it is not enough.

## A new Secret for stage 3

Everything goes through `stage3-platform/tools/make_secrets.py`, so that a rebuild
knows what to make.

1. **Add an entry to `SECRETS`**: the layer (`infrastructure`, `observability`,
   `databases`, `identity` or `apps`), the namespace, the Secret's name, its keys, and where
   the value comes from:

   | Value | Copy |
   |---|---|
   | Made up here | `nextcloud-admin`, which uses `login()` |
   | Asked for, such as an API token | `cloudflare-api-token` or `idrac`. Print where to make it and with which permissions, the narrowest that work |
   | Already in stage 1's vault | `external-dns-pdns` |
   | The same in two namespaces | `nextcloud-db`, which has `copy=` |

2. **Put its namespace** in `infrastructure/base/namespaces.yaml`.
3. **Refer to it** in the app by name.
4. **Run `task stage3:validate`.** It compares what is made with what is used,
   but knows only the ways of referring that are in use: see
   `secret_references()` in `tools/validate.py`. *Made but never used* for a
   Secret that you do use means the chart has a field of its own for it, or that
   you use `envFrom` or a `secret` volume. Teach that function the new form. Do
   not work around it.

The person then runs, on the branch:

```sh
task stage3:secrets          # makes the ones that are missing
```

and commits and pushes homelab-secrets. Best shortly before the merge: until this
repo's `main` has the namespace, Flux reports `apps-secrets` as failing, and tries
again by itself.

## Rotating one

```sh
task stage3:secrets -- --list
task stage3:secrets -- --rotate <name>
```

Commit and push homelab-secrets, then
`flux reconcile kustomization <layer>-secrets --with-source`. Revoke the old token
at its provider only once the new one works.

A pod that reads a Secret as an environment variable keeps the old value until it
restarts:

| Secret | Then |
|---|---|
| `cloudflare-api-token`, `cloudflare-origin-ca` | nothing |
| `external-dns-cloudflare`, `external-dns-pdns` | `kubectl -n external-dns rollout restart deployment` |
| `proxmox-csi-plugin` | `kubectl -n csi-proxmox rollout restart deployment` |
| `grafana-admin` | `kubectl -n monitoring rollout restart deployment vm-grafana` |
| `idrac` | change it in the iDRAC as well, then `kubectl -n monitoring rollout restart deployment idrac-exporter` |
| `nextcloud-db` | PostgreSQL takes it over by itself; then `kubectl -n nextcloud rollout restart deployment nextcloud` |
| `authentik-db` | PostgreSQL takes it over by itself; then `kubectl -n authentik rollout restart deployment` |
| `authentik-people` | do not rotate it, which asks for everybody again: edit it with `sops`. authentik takes it over by itself, within the hour |
| `authentik-keys` | leave it: a new secret key logs everybody out, and the password is only used for the installation. Change that one in authentik |
| `nextcloud-admin` | only used for the installation: change the password in Nextcloud |
| `postgres-backup` | check that the next backup works: `kubectl -n databases get backups` |

For an app that is not listed, look at how it reads the Secret, and add a row.

## Stages 0, 1 and 2

These are Ansible vaults, one file per stage, edited in place:

```sh
sops stage1-bootstrap/vault.sops.yml       # in homelab-secrets
```

A new key also goes in `vault.example.yml` beside it, with a comment and no real
value. Then run the stage's task (`task --list`). Tokens that OPNsense stores need
an extra flag, see *Secrets fields* in the stage 0 README. The Proxmox API tokens
are written by `task stage1:host TAGS=api`; `-- -e pve_api_rotate=<name>` replaces
one, and for `csi` rotate `proxmox-csi-plugin` after it.

Never regenerate `stage2-cluster/talsecret.sops.yaml` or the age key as routine
work: the first means a new cluster, the second makes every secret unreadable.

## Removing one

Take the entry out of `SECRETS` together with what used it, and merge that first.
Then, in homelab-secrets, delete the file and its line in `kustomization.yaml`,
and revoke the token at its provider.
