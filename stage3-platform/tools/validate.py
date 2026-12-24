#!/usr/bin/env python3
"""Check stage 3 against the files it shares facts with. Offline.

    tools/validate.py            # exits non-zero if anything disagrees

Flux reads only this directory, so addresses, zones and storage names from the
stages below are repeated here. This is what keeps those copies honest.
"""

import ipaddress
import pathlib
import re
import sys

import yaml

from make_secrets import SECRETS

ROOT = pathlib.Path(__file__).resolve().parent.parent
REPO = ROOT.parent


def load(path):
    return yaml.safe_load((REPO / path).read_text())


def secret_references(node, namespace):
    """Every (namespace, name, key) a manifest reads from a Secret by reference."""
    if isinstance(node, dict):
        for field, value in node.items():
            if field in ("secretKeyRef", "apiTokenSecretRef", "tokenRef", "accessKeyId", "secretAccessKey"):
                yield namespace, value["name"], value["key"]
            elif field == "valuesFrom":
                yield from ((namespace, v["name"], v["valuesKey"]) for v in value if v["kind"] == "Secret")
            elif field == "substituteFrom":
                yield from ((namespace, v["name"], key) for v in value for key in ("BACKUP_BUCKET", "BACKUP_REGION"))
            elif field == "passwordSecret":                         # CloudNativePG
                yield from ((namespace, value["name"], key) for key in ("username", "password"))
            elif field == "existingSecret" and isinstance(value, dict):     # Nextcloud's chart
                yield from ((namespace, value["secretName"], value[key]) for key in ("usernameKey", "passwordKey"))
            elif field == "blueprints" and "secrets" in value:      # authentik's chart
                yield from ((namespace, name, f"{name.removeprefix('authentik-')}.yaml") for name in value["secrets"])
            elif field == "admin" and "existingSecret" in value:    # Grafana's chart
                yield from ((namespace, value["existingSecret"], key) for key in ("admin-user", "admin-password"))
            else:
                yield from secret_references(value, namespace)
    elif isinstance(node, list):
        for item in node:
            yield from secret_references(item, namespace)


def main() -> int:
    errors = []

    def check(ok, message):
        if not ok:
            errors.append(message)

    network = load("stage0-network/group_vars/all/network.yml")
    storage = load("stage1-bootstrap/group_vars/all/storage.yml")
    vlan = next(v for v in network["vlans"] if v["name"] == "servers")
    hosts, site = network["infra_hosts"], network["site"]

    objects = {}
    for directory in ("clusters/homelab", "infrastructure", "observability", "databases", "identity", "apps"):
        for path in sorted((ROOT / directory).rglob("*.yaml")):
            if path.name in ("kustomization.yaml", "gotk-components.yaml") or path.parent.name == "blueprints":
                continue
            for document in yaml.safe_load_all(path.read_text()):
                if directory in ("databases", "identity", "apps") and "namespace" not in document["metadata"]:
                    # Given by the kustomization.yaml next to it.
                    listing = yaml.safe_load((path.parent / "kustomization.yaml").read_text())
                    document["metadata"]["namespace"] = listing["namespace"]
                objects[document["kind"], document["metadata"]["name"]] = document

    def values(release):
        return objects["HelmRelease", release]["spec"]["values"]

    # --- addresses -----------------------------------------------------------
    address = ipaddress.ip_address
    pools = sorted((address(b["start"]), address(b["stop"]))
                   for (kind, _), o in objects.items() if kind == "CiliumLoadBalancerIPPool" for b in o["spec"]["blocks"])
    joined = all(int(b[0]) == int(a[1]) + 1 for a, b in zip(pools, pools[1:]))
    check(joined and (pools[0][0], pools[-1][1]) == (address(vlan["lb_pool"]["start"]), address(vlan["lb_pool"]["end"])),
          "the address pools together are not exactly network.yml's lb_pool")
    reserved = objects["CiliumLoadBalancerIPPool", "gateways"]["spec"]["blocks"][0]
    for name, ip in vlan["gateways"].items():
        have = [a["value"] for a in objects["Gateway", name]["spec"]["addresses"]]
        check(have == [ip], f"the {name} Gateway has {have}, network.yml {ip}")
        check(address(reserved["start"]) <= address(ip) <= address(reserved["stop"]), f"{ip} is not in the gateways pool")

    # --- names ---------------------------------------------------------------
    zones = {"internal": site["internal_zone"], "external": site["public_domain"]}
    for name, zone in zones.items():
        https = next(l for l in objects["Gateway", name]["spec"]["listeners"] if l["protocol"] == "HTTPS")
        check(https["hostname"] == f"*.{zone}", f"the {name} Gateway does not serve *.{zone}")
        check(f"*.{zone}" in objects["Certificate", name]["spec"]["dnsNames"], f"the {name} certificate is not for *.{zone}")
        check(https["tls"]["certificateRefs"] == [{"name": objects["Certificate", name]["spec"]["secretName"]}],
              f"the {name} Gateway does not use the {name} certificate")
        dns = values(f"external-dns-{name}")
        check(dns["domainFilters"] == [zone], f"external-dns-{name} does not write to {zone}")
        check(dns["extraArgs"]["gateway-name"] == name, f"external-dns-{name} follows another Gateway")
    check(values("external-dns-internal")["extraArgs"]["pdns-server"] == f"http://{hosts['netcore']['ip']}:8081",
          "external-dns-internal does not write to netcore")
    check(objects["ClusterIssuer", "letsencrypt"]["spec"]["acme"]["solvers"][0]["selector"]["dnsZones"] == [site["domain"], site["public_domain"]],
          f"letsencrypt does not solve for {site['domain']} and {site['public_domain']}")
    # Public names that are answered inside too: the router gives the address of
    # a Gateway, and that Gateway needs a listener and a certificate for the name.
    inside = set()
    for name, o in ((n, o) for (kind, n), o in objects.items() if kind == "ListenerSet"):
        for listener in o["spec"]["listeners"]:
            inside.add((listener["hostname"], o["spec"]["parentRef"]["name"]))
            used = [c["name"] for c in listener["tls"]["certificateRefs"]]
            covered = {n for (kind, _), c in objects.items() if kind == "Certificate" and c["spec"]["secretName"] in used for n in c["spec"]["dnsNames"]}
            check(listener["hostname"] in covered, f"ListenerSet {name}: its certificate is not for {listener['hostname']}")
            allowed = objects["Gateway", o["spec"]["parentRef"]["name"]]["spec"].get("allowedListeners", {}).get("namespaces", {})
            check(allowed.get("selector", {}).get("matchLabels") == {"kubernetes.io/metadata.name": o["metadata"]["namespace"]},
                  f"ListenerSet {name}: its Gateway does not allow listeners from {o['metadata']['namespace']}")
    split = {(f"{s['name']}.{site['public_domain']}", s["gateway"]) for s in network.get("split_dns") or []}
    check(inside == split, f"network.yml's split_dns has {sorted(split)}, the ListenerSets {sorted(inside)}")
    for (kind, name), o in objects.items():
        for parent in o["spec"]["parentRefs"] if kind == "HTTPRoute" else []:
            for host in o["spec"].get("hostnames", []):
                if parent.get("kind") == "ListenerSet":
                    check(host in [l["hostname"] for l in objects["ListenerSet", parent["name"]]["spec"]["listeners"]],
                          f"HTTPRoute {name}: ListenerSet {parent['name']} has no listener for {host}")
                    continue
                zone = zones[parent["name"]]
                check(host.endswith("." + zone) and "." not in host[:-len(zone) - 1],
                      f"HTTPRoute {name}: {host} is not one label under {zone}, so the {parent['name']} certificate does not cover it")

    # --- storage -------------------------------------------------------------
    classes = {c["name"]: c["storage"] for c in values("proxmox-csi-plugin")["storageClass"]}
    check(classes == {"proxmox-ssd": storage["pve_ssd_storage"], "proxmox-hdd": storage["pve_hdd_storage"]},
          f"the storage classes {classes} do not match storage.yml")

    nas = load("stage1-bootstrap/roles/nas/defaults/main.yml")
    paths = {f"{nas['nas_root']}/{d['name']}" for d in nas["nas_shares"] + nas["nas_app_directories"]}
    for (kind, name), o in objects.items():
        if kind == "PersistentVolume" and "nfs" in o["spec"]:
            nfs = o["spec"]["nfs"]
            check(nfs["server"] == hosts["nas"]["ip"] and nfs["path"] in paths, f"volume {name} is not a directory stage 1 makes on the nas")

    # --- what monitoring watches ----------------------------------------------
    proxmox, idrac = (objects["VMStaticScrape", n]["spec"]["targetEndpoints"][0] for n in ("proxmox", "idrac"))
    check(proxmox["targets"] == [f"{hosts['pve']['ip']}:9221"], "the proxmox scrape is not of the Proxmox host's exporter")
    name = next(s["name"] for s in network["https"]["services"] if s.get("deploy") == "idrac")
    check(idrac["params"]["target"] == [f"{name}.{site['domain']}"], f"the idrac scrape is not of {name}.{site['domain']}")
    pools = f"({storage['pve_ssd_storage']}|{storage['pve_hdd_storage']})"
    for rule in (r for g in objects["VMRule", "homelab"]["spec"]["groups"] for r in g["rules"]):
        check(rule["alert"] != "ZFSPoolFillingUp" or pools in rule["expr"], f"a ZFSPoolFillingUp rule is not about {pools}")

    # `$1_` is the group named "1_", which is empty; `${1}_` is what is meant.
    for file in (ROOT / "observability").rglob("*.yaml"):
        for found in re.findall(r"\$\d+[A-Za-z_]\w*", file.read_text()):
            errors.append(f"{file.relative_to(ROOT)}: {found} is read as one name; write ${{1}}_")

    # --- versions repeated within this directory -------------------------------
    crds = objects["GitRepository", "gateway-api"]["spec"]["ref"]["tag"]
    check(values("cilium")["operator"]["podAnnotations"]["homelab/gateway-api"] == crds,
          f"the operator annotation in cilium.yaml is not the Gateway API version {crds}")

    # --- Secrets: everything referred to is something make_secrets.py makes ---
    made = {(namespace, e.secret, key) for e in SECRETS.values() for _, namespace in e.places for key in e.keys}
    wanted = {("csi-proxmox", values("proxmox-csi-plugin")["existingConfigSecret"], "config.yaml")}
    for o in objects.values():
        # Cluster-wide issuers read theirs from the controllers' namespace.
        wanted |= set(secret_references(o.get("spec"), o["metadata"].get("namespace", "cert-manager")))
    for namespace, name, key in sorted(wanted ^ made):
        errors.append(f"Secret {namespace}/{name} ({key}) is " +
                      ("used but not made by make_secrets.py" if (namespace, name, key) in wanted else "made but never used"))

    for error in errors:
        print(f"ERROR: {error}", file=sys.stderr)
    if not errors:
        print("stage 3 agrees with network.yml, storage.yml and itself")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
