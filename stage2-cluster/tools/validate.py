#!/usr/bin/env python3
"""Check stage 2 against the files it shares facts with.

    tools/validate.py            # exits non-zero if anything disagrees

talconfig.yaml has to repeat addresses from stage 0's network.yml, because
talhelper reads nothing else, and the runner's tools have to fit the versions
in talenv.yaml. This is what keeps those copies honest.
"""

import ipaddress
import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
REPO = ROOT.parent


def load(path):
    return yaml.safe_load((REPO / path).read_text())


def main() -> int:
    errors = []

    def check(ok, message):
        if not ok:
            errors.append(message)

    talconfig = load("stage2-cluster/talconfig.yaml")
    versions = load("stage2-cluster/talenv.yaml")
    network = load("stage0-network/group_vars/all/network.yml")
    tools = {t["name"]: t["version"] for t in load("stage1-bootstrap/roles/toolchain/defaults/main.yml")["toolchain_tools"]}
    jobs = load("stage2-cluster/jobs.yml")["jobs"]

    vlan = next(v for v in network["vlans"] if v["name"] == "servers")
    prefix = ipaddress.ip_network(vlan["subnet"]).prefixlen
    vip = vlan["allocations"]["talos_vip"][0]
    router = network["infra_hosts"]["opnsense"]["ip"]
    nodes = talconfig["nodes"]

    for role, control_plane in (("control_plane", True), ("workers", False)):
        have = [n["ipAddress"] for n in nodes if n["controlPlane"] is control_plane]
        check(have == vlan["allocations"][role], f"{role}: talconfig.yaml has {have}, network.yml {vlan['allocations'][role]}")
    check(len([n for n in nodes if n["controlPlane"]]) % 2 == 1, "etcd needs an odd number of control-plane nodes")
    check(len({n["hostname"] for n in nodes}) == len(nodes), "two nodes share a hostname")
    check(talconfig["endpoint"] == f"https://{vip}:6443", f"the endpoint is not the Talos VIP {vip}")
    for group in ("controlPlane", "worker"):
        check(talconfig[group]["nameservers"] == [router], f"{group}: the nameserver is not the router ({router})")
    for node in nodes:
        name, (nic,) = node["hostname"], node["networkInterfaces"]
        check(nic["addresses"] == [f"{node['ipAddress']}/{prefix}"], f"{name}: its interface does not have its address")
        check(nic["routes"] == [{"network": "0.0.0.0/0", "gateway": vlan["svi"]}], f"{name}: the gateway is not {vlan['svi']}")
        check((nic.get("vip") or {}).get("ip") == (vip if node["controlPlane"] else None), f"{name}: wrong VIP")

    # Not left to the defaults: an overlap keeps etcd and the kubelet from starting.
    ranges = {"the supernet": [network["supernet"]], "the VPN": [network["vpn"]["subnet"]],
              "clusterPodNets": talconfig.get("clusterPodNets", []), "clusterSvcNets": talconfig.get("clusterSvcNets", [])}
    ranges = {name: [ipaddress.ip_network(r) for r in values] for name, values in ranges.items()}
    for name in ("clusterPodNets", "clusterSvcNets"):
        check(ranges[name], f"talconfig.yaml does not set {name}")
        for other, values in ranges.items():
            check(other == name or not any(a.overlaps(b) for a in ranges[name] for b in values), f"{name} overlaps {other}")

    minor = lambda v: v.lstrip("v").split(".")[:2]
    check(minor(versions["talosVersion"]) == minor(tools["talosctl"]),
          f"talenv.yaml has Talos {versions['talosVersion']}, the runner talosctl {tools['talosctl']}")
    check(minor(versions["kubernetesVersion"]) == minor(tools["kubectl"]),
          f"talenv.yaml has Kubernetes {versions['kubernetesVersion']}, the runner kubectl {tools['kubectl']}")
    flux = re.search(r"Flux Version: v(\S+)", (REPO / "stage3-platform/clusters/homelab/flux-system/gotk-components.yaml").read_text())
    check(flux.group(1) == tools["flux"], f"gotk-components.yaml is Flux {flux.group(1)}, the runner has {tools['flux']}")

    for job in jobs:
        check((REPO / job["playbook"]).is_file(), f"jobs.yml: {job['name']}: no such playbook")

    for error in errors:
        print(f"ERROR: {error}", file=sys.stderr)
    if not errors:
        print("stage 2 agrees with network.yml and the pinned toolchain")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
