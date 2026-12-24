#!/usr/bin/env python3
"""Write the Secrets stage 3 needs into the homelab-secrets checkout, encrypted.

    tools/make_secrets.py                      make the ones that are missing
    tools/make_secrets.py --rotate <name>      make one again (a new token)
    tools/make_secrets.py --list               what there is, without values

Values stage 1 already has (the Proxmox CSI token, the PowerDNS key, the mail
relay) are read from its encrypted files, passwords only stage 3 uses are made
up, and the rest is asked for. Nothing is written in the clear. The checkout is
found through the vault symlink, as in stage 1; --secrets-repo overrides that.
Needs sops and the age key.
"""

import argparse
import getpass
import pathlib
import re
import secrets
import subprocess
import sys
import typing

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
VAULT = REPO / "stage1-bootstrap/group_vars/all/vault.sops.yml"
LAYERS = "stage3-platform"


class Sources:
    def __init__(self, secrets_repo):
        self.repo = secrets_repo

    def decrypt(self, path):
        out = subprocess.run(["sops", "decrypt", str(self.repo / path)], check=True, stdout=subprocess.PIPE, text=True).stdout
        return yaml.safe_load(out)

    def vault(self):
        return self.decrypt("stage1-bootstrap/vault.sops.yml")

    def ask(self, prompt):
        value = getpass.getpass(f"  {prompt} (not shown): ").strip()
        if not value:
            sys.exit("Nothing given, so this one was not written. Run this again when you have it.")
        return value

    def cloudflare(self, what, permission):
        print(f"\n{what}\n  Cloudflare dashboard > My Profile > API Tokens > Create Custom Token\n  {permission}")
        return {"api-token": self.ask("token")}

    def idrac(self):
        print("\nidrac-exporter: reads the server's hardware health\n"
              f"  iDRAC > iDRAC Settings > Users > Add: user name {IDRAC_USER}, role Read Only")
        return {"username": IDRAC_USER, "password": self.ask("its password")}

    def bucket(self):
        print("\npostgres-backup-bucket: where PostgreSQL's backups go. The README says how to make the bucket")
        bucket = input("  bucket name: ").strip()
        endpoint = input("  its endpoint (s3.<region>.backblazeb2.com): ").strip()
        region = re.fullmatch(r"(?:https://)?s3\.([a-z0-9-]+)\.backblazeb2\.com/?", endpoint)
        if not re.fullmatch(r"[a-zA-Z0-9-]{6,63}", bucket) or not region:
            sys.exit("That is not a bucket name and an endpoint, so this one was not written. Run this again.")
        return {"BACKUP_BUCKET": bucket, "BACKUP_REGION": region[1]}

    def bucket_key(self):
        print("\npostgres-backup: the application key for that bucket only, Read and Write")
        return {"access-key-id": self.ask("keyID"), "secret-access-key": self.ask("applicationKey")}

    def mail(self):
        vault = self.vault()
        missing = [k for k in ("vault_alert_email", "vault_smtp_relay") if not vault.get(k)]
        if missing:
            sys.exit(f"\nalertmanager-email: {' and '.join(missing)} not in stage1-bootstrap/vault.sops.yml. Add them with\n"
                     "`sops stage1-bootstrap/vault.sops.yml` (vault.example.yml shows how) and run this again.")
        return {"values.yaml": mail_values(vault["vault_alert_email"], vault["vault_smtp_relay"])}

    def people(self):
        print("\nauthentik-people: who can log in. The name and the email address are what apps get to see")
        people = []
        while username := input("\n  user name (nothing when done): ").strip().lower():
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", username) or username in ("admin", "root", "akadmin", *(p[0] for p in people)):
                print("  That is taken, or has more than letters, digits, dots and dashes. Another one, please.")
                continue
            people.append((username, input("  full name: ").strip(), input("  email address: ").strip(),
                           input("  manages the infrastructure too? [y/N]: ").strip().lower() in ("y", "yes")))
        if not people:
            sys.exit("Nobody given, so this one was not written. Run this again.")
        return {"people.yaml": people_blueprint(people)}

    def csi(self):
        network = yaml.safe_load((REPO / "stage0-network/group_vars/all/network.yml").read_text())
        cluster = yaml.safe_load((REPO / "stage2-cluster/talconfig.yaml").read_text())["clusterName"]
        # By the name Proxmox's certificate is for.
        pve = next(s for s in network["https"]["services"] if s.get("deploy") == "proxmox")
        token = self.decrypt("stage1-bootstrap/pve-api-tokens/csi.sops.yml")
        return {"config.yaml": yaml.safe_dump({"clusters": [{
            "url": f"https://{pve['name']}.{network['site']['domain']}:{pve['port']}/api2/json",
            "insecure": False,
            "token_id": token["token_id"],
            "token_secret": token["token_secret"],
            "region": cluster,
        }]}, sort_keys=False)}


def mail_values(to, relay):
    """Helm values for the metrics chart: the part of Alertmanager's config that is private."""
    return yaml.safe_dump({"alertmanager": {"config": {
        "global": {
            "smtp_smarthost": f"{relay['host']}:{relay.get('port', 587)}",
            "smtp_from": relay.get("from", to),
            "smtp_auth_username": relay["user"],
            "smtp_auth_password": relay["password"],
            "smtp_require_tls": True,
        },
        "receivers": [{"name": "email", "email_configs": [{"to": to, "send_resolved": True}]}, {"name": "nobody"}],
    }}}, sort_keys=False)


class KeyOf(str):
    """authentik's !KeyOf: another entry of the same blueprint."""


class Blueprint(yaml.SafeDumper):
    pass


Blueprint.add_representer(KeyOf, lambda dumper, key: dumper.represent_scalar("!KeyOf", key))


def people_blueprint(people):
    """An authentik blueprint with a user for each (user name, full name, email, is an admin)."""
    entries = [{"model": "authentik_core.group", "id": group, "identifiers": {"name": group}} for group in ("household", "infra-admins")]
    for username, name, email, admin in people:
        entries.append({"model": "authentik_core.user", "identifiers": {"username": username}, "attrs": {
            "name": name, "email": email, "groups": [KeyOf("household")] + [KeyOf("infra-admins")] * admin}})
    return yaml.dump({"version": 1, "metadata": {"name": "Homelab - People"}, "entries": entries},
                     Dumper=Blueprint, sort_keys=False, allow_unicode=True)


IDRAC_USER = "exporter"


def login(user):
    # Without characters that mean something in a connection URL.
    return {"username": user, "password": secrets.token_urlsafe(24)}


class Entry(typing.NamedTuple):
    layer: str          # the directory in homelab-secrets, a Flux Kustomization each
    namespace: str
    secret: str
    keys: tuple
    make: typing.Callable
    copy: tuple = ()    # (layer, namespace) of a second place that needs the same one

    @property
    def places(self):
        return [(self.layer, self.namespace)] + ([self.copy] if self.copy else [])


# By the file's name.
SECRETS = {
    "cloudflare-api-token": Entry("infrastructure", "cert-manager", "cloudflare-api-token", ("api-token",), lambda s: s.cloudflare(
        "cert-manager: proves internal.nltimv.net and auth.nltimv.com to Let's Encrypt",
        "Zone > Zone > Read and Zone > DNS > Edit, on nltimv.net and nltimv.com only")),
    "cloudflare-origin-ca": Entry("infrastructure", "cert-manager", "cloudflare-origin-ca", ("api-token",), lambda s: s.cloudflare(
        "origin-ca-issuer: the certificate Cloudflare trusts on the external Gateway",
        "Zone > SSL and Certificates > Edit, on nltimv.com only")),
    "external-dns-cloudflare": Entry("infrastructure", "external-dns", "cloudflare", ("api-token",), lambda s: s.cloudflare(
        "external-dns: public DNS records",
        "Zone > Zone > Read and Zone > DNS > Edit, on nltimv.com only")),
    "external-dns-pdns": Entry("infrastructure", "external-dns", "pdns", ("api-key",),
                               lambda s: {"api-key": s.vault()["vault_pdns_api_key"]}),
    "proxmox-csi-plugin": Entry("infrastructure", "csi-proxmox", "proxmox-csi-plugin", ("config.yaml",), Sources.csi),
    "alertmanager-email": Entry("observability", "monitoring", "alertmanager-email", ("values.yaml",), Sources.mail),
    "grafana-admin": Entry("observability", "monitoring", "grafana-admin", ("admin-user", "admin-password"),
                           lambda s: {"admin-user": "admin", "admin-password": secrets.token_urlsafe(24)}),
    "idrac": Entry("observability", "monitoring", "idrac", ("username", "password"), Sources.idrac),
    "postgres-backup-bucket": Entry("databases", "flux-system", "postgres-backup-bucket", ("BACKUP_BUCKET", "BACKUP_REGION"),
                                    Sources.bucket),
    "postgres-backup": Entry("databases", "databases", "postgres-backup", ("access-key-id", "secret-access-key"),
                             Sources.bucket_key),
    "nextcloud-db": Entry("databases", "databases", "nextcloud-db", ("username", "password"),
                          lambda s: login("nextcloud"), copy=("apps", "nextcloud")),
    "authentik-db": Entry("databases", "databases", "authentik-db", ("username", "password"),
                          lambda s: login("authentik"), copy=("identity", "authentik")),
    "authentik-keys": Entry("identity", "authentik", "authentik-keys", ("secret-key", "bootstrap-password"),
                            lambda s: {"secret-key": secrets.token_urlsafe(48), "bootstrap-password": secrets.token_urlsafe(24)}),
    "authentik-people": Entry("identity", "authentik", "authentik-people", ("people.yaml",), Sources.people),
    "nextcloud-admin": Entry("apps", "nextcloud", "nextcloud-admin", ("username", "password"), lambda s: login("admin")),
}


def write(repo, name, sources):
    entry = SECRETS[name]
    data = entry.make(sources)
    for layer, namespace in entry.places:
        write_one(repo, name, layer, namespace, entry.secret, data)


def write_one(repo, name, layer, namespace, secret, data):
    path = f"{LAYERS}/{layer}/{name}.yaml"
    manifest = {"apiVersion": "v1", "kind": "Secret",
                # Lets Flux and the PostgreSQL operator notice a change at once.
                "metadata": {"name": secret, "namespace": namespace,
                             "labels": {"reconcile.fluxcd.io/watch": "Enabled", "cnpg.io/reload": "true"}},
                "type": "Opaque", "stringData": data}
    listing = repo / LAYERS / layer / "kustomization.yaml"
    if not listing.exists():
        listing.parent.mkdir()
        listing.write_text("apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
                           f"# SOPS-encrypted Secret manifests for the {layer} layer.\nresources: []\n")
    # The rule in .sops.yaml is chosen by the name it will have, not by stdin's.
    encrypted = subprocess.run(
        ["sops", "encrypt", "--filename-override", path, "--input-type", "yaml", "--output-type", "yaml", "/dev/stdin"],
        check=True, cwd=repo, input=yaml.safe_dump(manifest, sort_keys=False), stdout=subprocess.PIPE, text=True).stdout
    written = yaml.safe_load(encrypted)
    if "sops" not in written or not all(written["stringData"][key].startswith("ENC[") for key in data):
        sys.exit(f"{path}: sops did not encrypt every value; not written")
    (repo / path).write_text(encrypted)

    # Flux applies what kustomization.yaml lists.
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
    if not (repo / ".sops.yaml").is_file() or not (repo / LAYERS).is_dir():
        sys.exit(f"{repo} is not the homelab-secrets checkout. Symlink stage 1's vault into it, or pass --secrets-repo.")

    exists = {name: all((repo / LAYERS / layer / f"{name}.yaml").is_file() for layer, _ in e.places) for name, e in SECRETS.items()}
    if args.list:
        for name, e in SECRETS.items():
            print(f"{'present' if exists[name] else 'MISSING'}  {name}  ({', '.join(f'{namespace}/{e.secret}' for _, namespace in e.places)})")
        return
    todo = args.rotate or [name for name, there in exists.items() if not there]
    if not todo:
        print("All of them are there. --rotate <name> makes one again.")
        return
    sources = Sources(repo)
    for name in todo:
        write(repo, name, sources)
    print(f"\nCommit and push {repo}. Flux applies them within an hour, or at once with:\n"
          + "\n".join(f"  flux reconcile kustomization {layer}-secrets --with-source" for layer in sorted({layer for n in todo for layer, _ in SECRETS[n].places})))


if __name__ == "__main__":
    main()
