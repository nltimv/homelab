#!/usr/bin/env python3
"""Write the Secrets stage 3 needs into the homelab-secrets checkout, encrypted.

    tools/make_secrets.py                      make the ones that are missing
    tools/make_secrets.py --rotate <name>      make one again (a new token)
    tools/make_secrets.py --list               what there is, without values

Values stage 1 already has (the Proxmox CSI token, the PowerDNS key) are read
from its encrypted files; the Cloudflare tokens are asked for. Nothing is
written in the clear. The checkout is found through the vault symlink, as in
stage 1; --secrets-repo overrides that. Needs sops and the age key.
"""

import argparse
import getpass
import pathlib
import subprocess
import sys

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
VAULT = REPO / "stage1-bootstrap/group_vars/all/vault.sops.yml"
LAYER = "stage3-platform/infrastructure"


class Sources:
    def __init__(self, secrets_repo):
        self.repo = secrets_repo

    def decrypt(self, path):
        out = subprocess.run(["sops", "decrypt", str(self.repo / path)], check=True, stdout=subprocess.PIPE, text=True).stdout
        return yaml.safe_load(out)

    def ask(self, what, permission):
        print(f"\n{what}\n  Cloudflare dashboard > My Profile > API Tokens > Create Custom Token\n  {permission}")
        value = getpass.getpass("  token (not shown): ").strip()
        if not value:
            sys.exit("No token given. Nothing was written for this one; run this again when you have it.")
        return value

    def csi_config(self):
        network = yaml.safe_load((REPO / "stage0-network/group_vars/all/network.yml").read_text())
        cluster = yaml.safe_load((REPO / "stage2-cluster/talconfig.yaml").read_text())["clusterName"]
        # By the name Proxmox's certificate is for.
        pve = next(s for s in network["https"]["services"] if s.get("deploy") == "proxmox")
        token = self.decrypt("stage1-bootstrap/pve-api-tokens/csi.sops.yml")
        return yaml.safe_dump({"clusters": [{
            "url": f"https://{pve['name']}.{network['site']['domain']}:{pve['port']}/api2/json",
            "insecure": False,
            "token_id": token["token_id"],
            "token_secret": token["token_secret"],
            "region": cluster,
        }]}, sort_keys=False)


# file name -> namespace, name and key of the Secret, and where its value comes from.
SECRETS = {
    "cloudflare-api-token": ("cert-manager", "cloudflare-api-token", "api-token", lambda s: s.ask(
        "cert-manager: proves internal.nltimv.net to Let's Encrypt",
        "Zone > Zone > Read and Zone > DNS > Edit, on nltimv.net only")),
    "cloudflare-origin-ca": ("cert-manager", "cloudflare-origin-ca", "api-token", lambda s: s.ask(
        "origin-ca-issuer: the certificate Cloudflare trusts on the external Gateway",
        "Zone > SSL and Certificates > Edit, on nltimv.com only")),
    "external-dns-cloudflare": ("external-dns", "cloudflare", "api-token", lambda s: s.ask(
        "external-dns: public DNS records",
        "Zone > Zone > Read and Zone > DNS > Edit, on nltimv.com only")),
    "external-dns-pdns": ("external-dns", "pdns", "api-key",
                          lambda s: s.decrypt("stage1-bootstrap/vault.sops.yml")["vault_pdns_api_key"]),
    "proxmox-csi-plugin": ("csi-proxmox", "proxmox-csi-plugin", "config.yaml", lambda s: s.csi_config()),
}


def write(repo, name, value):
    namespace, secret, key, _ = SECRETS[name]
    path = f"{LAYER}/{name}.yaml"
    manifest = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": secret, "namespace": namespace},
                "type": "Opaque", "stringData": {key: value}}
    # The rule in .sops.yaml is chosen by the name it will have, not by stdin's.
    encrypted = subprocess.run(
        ["sops", "encrypt", "--filename-override", path, "--input-type", "yaml", "--output-type", "yaml", "/dev/stdin"],
        check=True, cwd=repo, input=yaml.safe_dump(manifest, sort_keys=False), stdout=subprocess.PIPE, text=True).stdout
    if value in encrypted or "\nsops:" not in encrypted:
        sys.exit(f"{path}: sops did not encrypt the value; not written")
    (repo / path).write_text(encrypted)

    # Flux applies what kustomization.yaml lists.
    listing = repo / LAYER / "kustomization.yaml"
    text = listing.read_text()
    resources = yaml.safe_load(text).get("resources") or []
    if f"{name}.yaml" not in resources:
        head = text[:text.index("resources:")]
        listing.write_text(head + "resources:\n" + "".join(f"  - {r}\n" for r in sorted([*resources, f"{name}.yaml"])))
    print(f"wrote {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rotate", action="append", default=[], choices=SECRETS, metavar="name")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--secrets-repo", type=pathlib.Path)
    args = parser.parse_args()

    repo = (args.secrets_repo or VAULT.resolve().parent.parent).resolve()
    if not (repo / ".sops.yaml").is_file() or not (repo / LAYER).is_dir():
        sys.exit(f"{repo} is not the homelab-secrets checkout. Symlink stage 1's vault into it, or pass --secrets-repo.")

    exists = {name: (repo / LAYER / f"{name}.yaml").is_file() for name in SECRETS}
    if args.list:
        for name, (namespace, secret, *_rest) in SECRETS.items():
            print(f"{'present' if exists[name] else 'MISSING'}  {name}  ({namespace}/{secret})")
        return
    todo = args.rotate or [name for name, there in exists.items() if not there]
    if not todo:
        print("All of them are there. --rotate <name> makes one again.")
        return
    sources = Sources(repo)
    for name in todo:
        write(repo, name, SECRETS[name][3](sources))
    print(f"\nCommit and push {repo}. Flux applies them within an hour, or at once with:\n"
          "  flux reconcile kustomization infrastructure-secrets --with-source")


if __name__ == "__main__":
    main()
