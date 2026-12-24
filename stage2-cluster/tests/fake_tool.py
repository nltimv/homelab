#!/usr/bin/env python3
"""Stands in for tofu, talosctl, kubectl and curl in test_jobs.py.

Installed under each of those names, it keeps a small model of the estate in
$FAKE_ESTATE (JSON) and logs every call that changes something, so the tests
can check what the jobs do and in which order. It knows only the calls the
jobs make and fails on any other.
"""

import hashlib
import json
import os
import pathlib
import re
import sys

import yaml

STATE = pathlib.Path(os.environ["FAKE_ESTATE"])
TALCONFIG = pathlib.Path(__file__).resolve().parent.parent / "talconfig.yaml"
ADDRESS = 'proxmox_virtual_environment_vm.node["%s"]'

before = STATE.read_text()
estate = json.loads(before)
nodes = estate["nodes"]            # name -> {ip, cp, state, etcd, config, talos, k8s, schematic}


def log(*what):
    estate["log"].append(" ".join(what))


def done(code=0):
    # Two of these can run in one pipe: only write when something changed.
    after = json.dumps(estate)
    if after != before:
        STATE.write_text(after)
    sys.exit(code)


def die(message, code=1):
    print(message, file=sys.stderr)
    done(code)


def option(args, *names):
    for i, a in enumerate(args):
        for n in names:
            if a == n:
                return args[i + 1]
            if a.startswith(n + "="):
                return a[len(n) + 1:]
    return None


def at(ip):
    for name, n in nodes.items():
        if n["ip"] == ip:
            return name, n
    die(f"no route to {ip}")


def tofu(args):
    command = args[0]
    if command == "init":
        return
    if command == "plan":
        want = {n["hostname"]: n for n in yaml.safe_load(TALCONFIG.read_text())["nodes"]}
        if "-destroy" in args:
            want = {}
        replace = [a for a in args if a.startswith("-replace=")]
        changes = [{"name": n, "actions": ["create"]} for n in want if n not in nodes]
        changes += [{"name": n, "actions": ["delete"]} for n in nodes if n not in want]
        changes += [{"name": n, "actions": ["delete", "create"]} for n in nodes
                    if any(f'["{n}"]' in r for r in replace)]
        pathlib.Path(option(args, "-out")).write_text(json.dumps(changes))
        print(f"{len(changes)} changes")
        done(2 if changes else 0)
    if command == "show":
        changes = json.loads(pathlib.Path(args[-1]).read_text())
        print(json.dumps({"resource_changes": [
            {"type": "proxmox_virtual_environment_vm", "address": ADDRESS % c["name"], "index": c["name"],
             "change": {"actions": c["actions"]}} for c in changes]}))
        return
    if command == "apply":
        config = {n["hostname"]: n for n in yaml.safe_load(TALCONFIG.read_text())["nodes"]}
        for c in json.loads(pathlib.Path(args[-1]).read_text()):
            for action in c["actions"]:
                log("tofu", action, c["name"])
                if action == "delete":
                    del nodes[c["name"]]
                else:
                    n = config[c["name"]]
                    nodes[c["name"]] = {"ip": n["ipAddress"], "cp": n["controlPlane"], "state": "maintenance", "etcd": False}
        return
    if command == "output":
        print("pve-host", end="")
        return
    die(f"fake tofu: {args}")


def read_config(path):
    text = pathlib.Path(path).read_text()
    machine = next(d for d in yaml.safe_load_all(text) if "machine" in d)
    return {"config": hashlib.sha256(text.encode()).hexdigest(),
            "config_k8s": machine["machine"]["kubelet"]["image"].rsplit(":", 1)[1],
            "installer": machine["machine"]["install"]["image"]}


def talosctl(args):
    ip, rest, i = None, [], 0
    while i < len(args):
        if args[i] in ("-n", "-e"):
            ip = args[i + 1] if args[i] == "-n" else ip
            i += 2
        else:
            rest.append(args[i])
            i += 1
    command = rest[0]
    name, node = at(ip)
    insecure = "--insecure" in rest
    if insecure != (node["state"] == "maintenance"):
        die("x509: certificate signed by unknown authority")
    members = [n for n in nodes.values() if n["cp"] and n["etcd"]]

    if command == "version":
        if not insecure:
            print(f"Client:\n\tTag:         v9.9.9\nServer:\n\tNODE:        {ip}\n\tTag:         {node['talos']}")
    elif command == "ls":
        print("NODE   NAME\n" + f"{ip}   ." + (f"\n{ip}   member" if node["etcd"] else ""))
    elif command == "get" and rest[1] == "machineconfig":
        print(f"spec: |\n    image: registry.k8s.io/kube-apiserver:{node['k8s']}")
    elif command == "get" and rest[1] == "extensions":
        for item, version in (("qemu-guest-agent", "9.9.9"), ("schematic", node["schematic"])):
            print(json.dumps({"spec": {"metadata": {"name": item, "version": version}}}, indent=4))
    elif command == "apply-config":
        new = read_config(option(rest, "--file"))
        if "--dry-run" in rest:
            print("Config diff:\n\n" + ("No changes." if new["config"] == node["config"] else "- old\n+ new"), file=sys.stderr)
            return
        log("apply-config", name)
        node["config"] = new["config"]
        if insecure:
            image = new["installer"]
            node.update(state="configured", talos=image.rsplit(":", 1)[1], schematic=re.search("[0-9a-f]{64}", image).group(0),
                        k8s=new["config_k8s"], etcd=node["cp"] and bool(members))
    elif command == "bootstrap":
        if members:
            die("rpc error: code = AlreadyExists desc = etcd data directory is not empty")
        recover = option(rest, "--recover-from")
        log("bootstrap", name, *([pathlib.Path(recover).read_text()] if recover else []))
        for n in nodes.values():
            n["etcd"] = n["cp"] and n["state"] == "configured"
    elif command == "kubeconfig":
        pathlib.Path(rest[-1]).write_text("kubeconfig")
    elif command == "health":
        want = option(rest, "--control-plane-nodes").split(",") + option(rest, "--worker-nodes").split(",")
        if sorted(want) != sorted(n["ip"] for n in nodes.values() if n["state"] == "configured") or not members:
            die("unhealthy")
        log("health")
    elif command == "etcd" and rest[1] == "status":
        if not node["etcd"]:
            die("not a member")
    elif command == "etcd" and rest[1] == "members":
        print("NODE  ID  HOSTNAME  PEER URLS  CLIENT URLS  LEARNER")
        for n, v in nodes.items():
            if v["cp"] and v["etcd"]:
                print(f"{ip}  id-{n}  {n}  https://{v['ip']}:2380  https://{v['ip']}:2379  false")
    elif command == "etcd" and rest[1] == "remove-member":
        log("remove-member", rest[2])
        nodes[rest[2][3:]]["etcd"] = False
    elif command == "etcd" and rest[1] == "snapshot":
        if not node["etcd"]:
            die("no etcd")
        log("snapshot")
        pathlib.Path(rest[2]).write_text("the-etcd-data")
    elif command == "upgrade":
        log("upgrade", name)
        image = option(rest, "--image")
        node.update(talos=image.rsplit(":", 1)[1], schematic=re.search("[0-9a-f]{64}", image).group(0))
    elif command == "upgrade-k8s":
        log("upgrade-k8s", option(rest, "--to"))
        for n in nodes.values():
            n["k8s"] = "v" + option(rest, "--to")
    else:
        die(f"fake talosctl: {rest}")


def kubectl(args):
    line = " ".join(args)
    if "get kustomizations.kustomize.toolkit.fluxcd.io flux-system" in line:
        if not estate.get("flux"):
            die("not found")
    elif "apply" in args:
        source = option(args, "-f")
        if source == "-":
            log("kubectl apply secret", re.search(r"^  name: (\S+)", sys.stdin.read(), re.M).group(1))
        else:
            log("kubectl apply", pathlib.Path(source).name)
            if source.endswith("gotk-sync.yaml"):
                estate["flux"] = True
    elif "create secret generic" in line:
        for a in args:
            if a.startswith("--from-file="):
                pathlib.Path(a.split("=", 2)[2]).read_text()
        print(f"kind: Secret\nmetadata:\n  name: {args[args.index('generic') + 1]}")
    elif args[:3] == ["label", "nodes", "--all"]:
        want = [a.split("/")[1] for a in args if a.startswith("topology.kubernetes.io/")]
        for name, n in nodes.items():
            print(f"node/{name} " + ("not labeled" if n.get("labels") == want else "labeled"))
        if any(n.get("labels") != want for n in nodes.values()):
            log("kubectl label", *want)
            for n in nodes.values():
                n["labels"] = want
    elif args[0] in ("drain", "delete"):
        log("kubectl", args[0], next(a for a in args[1:] if a in nodes))
    elif "wait" in args:
        pass
    else:
        die(f"fake kubectl: {args}")


def curl(args):
    """Does anything listen on a node's Talos port? (tasks/probe.yml)"""
    ip = re.fullmatch(r"https://([0-9.]+):50000", args[-1]).group(1)
    done(56 if any(n["ip"] == ip for n in nodes.values()) else 28)


tool = pathlib.Path(sys.argv[0]).name
{"curl": curl, "tofu": tofu, "talosctl": talosctl, "kubectl": kubectl}[tool](sys.argv[1:])
done()
