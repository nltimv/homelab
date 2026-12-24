#!/usr/bin/env python3
"""Check stage 3 on the running cluster, from a machine on the LAN or VPN.

    tools/verify.py                 everything but the public side
    tools/verify.py --public        also hello.nltimv.com through Cloudflare
    tools/verify.py --no-storage    skip the test volumes
    tools/verify.py --test-alert    also send an alert, to see that its mail arrives

Reads only, except for that alert and one namespace it creates to test storage
with and deletes again: a pod writes to a volume of every StorageClass and to
the NAS.
Uses $KUBECONFIG, or else what `task stage2:access` fetched. Needs kubectl and
curl.
"""

import argparse
import json
import os
import pathlib
import subprocess
import sys
import urllib.parse

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
REPO = ROOT.parent
NAMESPACE = "stage3-verify"
NAS_GID = 2000      # stage 1, roles/nas: the group that may write to the shares

os.environ.setdefault("KUBECONFIG", str(REPO / "stage2-cluster/clusterconfig/kubeconfig"))
failures = []


def report(ok, what, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'}  {what}" + (f": {detail}" if detail and not ok else ""), flush=True)
    if not ok:
        failures.append(what)


def run(*command, **kwargs):
    return subprocess.run(command, text=True, capture_output=True, **kwargs)


def get(kind):
    done = run("kubectl", "get", kind, "-A", "-o", "json")
    if done.returncode:
        report(False, f"read {kind}", done.stderr.strip())
        return []
    return json.loads(done.stdout)["items"]


def ready(kind, condition="Ready"):
    """Every object of a kind has the condition; what it says if not."""
    items = get(kind)
    short = kind.split(".")[0]
    report(bool(items), f"there are {short}")
    for item in items:
        name = item["metadata"]["name"]
        if item["spec"].get("suspend"):
            report(False, f"{short} {name}", "suspended")
            continue
        state = next((c for c in item.get("status", {}).get("conditions", []) if c["type"] == condition), {})
        report(state.get("status") == "True", f"{short} {name}", state.get("message", "no status yet"))
    return items


def page(what, url, *options, text="hello from the homelab"):
    done = run("curl", "--silent", "--show-error", "--fail", "--max-time", "15", *options, url)
    report(done.returncode == 0 and text in done.stdout, what, done.stderr.strip() or "another page answered")


def sso(public, vlan):
    """The login page, by the name everything uses, on both Gateways."""
    name, brand = f"auth.{public}", f"https://auth.{public}/api/v3/core/brands/current/"
    page(f"{name} is answered inside by the internal Gateway", f"https://{name}/-/health/ready/",
         "--output", os.devnull, "--write-out", "%{remote_ip}", text=vlan["gateways"]["internal"])
    # The blueprints come from Git, so this is also whether authentik took them.
    page(f"{name} has the login page from Git", brand, "--resolve", f"{name}:443:{vlan['gateways']['internal']}", text="homelab-login")
    page(f"https://{name}, straight from its external Gateway", brand,
         "--insecure", "--resolve", f"{name}:443:{vlan['gateways']['external']}", text="homelab-login")


def service(name, path):
    """The API server's own way to a Service, so nothing has to be published for this."""
    return f"/api/v1/namespaces/monitoring/services/{name}/proxy{path}"


def query(name, path, expression):
    done = run("kubectl", "get", "--raw", service(name, f"{path}?query={urllib.parse.quote(expression, safe='')}"))
    if done.returncode:
        report(False, f"query {name}", done.stderr.strip())
        return []
    return json.loads(done.stdout)["data"]["result"]


def databases():
    ready("clusters.postgresql.cnpg.io")
    for database in get("databases.postgresql.cnpg.io"):
        status = database.get("status", {})
        report(status.get("applied") is True, f"database {database['metadata']['name']}", status.get("message", "no status yet"))
    done = [b for b in get("backups.postgresql.cnpg.io") if b.get("status", {}).get("phase") == "completed"]
    report(bool(done), "there is a full PostgreSQL backup", "see kubectl -n databases get backups")


def usage():
    """What k9s and `kubectl top` show: metrics-server has a measurement of every node."""
    done = run("kubectl", "get", "--raw", "/apis/metrics.k8s.io/v1beta1/nodes")
    measured = {n["metadata"]["name"] for n in json.loads(done.stdout)["items"]} if done.returncode == 0 else set()
    missing = sorted({n["metadata"]["name"] for n in get("nodes")} - measured)
    report(done.returncode == 0 and not missing, "metrics-server measures every node",
           done.stderr.strip() or "nothing from " + ", ".join(missing))


def monitoring():
    up = {}
    for series in query("vmsingle-vm:8428", "/api/v1/query", "min by (job) (up)"):
        up[series["metric"].get("job", "")] = series["value"][1] == "1"
    down = sorted(job for job, works in up.items() if not works)
    report(bool(up) and not down, "every scrape target answers", ", ".join(down) or "there are none")
    report(up.get("proxmox", False), "proxmox is measured", "no answer from prometheus-pve-exporter.service on the host")
    log = "" if up.get("idrac") else run("kubectl", "-n", "monitoring", "logs", "deployment/idrac-exporter", "--tail=8").stdout
    report(up.get("idrac", False), "idrac is measured", f"no answer from its exporter, whose log ends with\n{log}")
    logs = query("loki:3100", "/loki/api/v1/query", 'sum(count_over_time({namespace="flux-system"}[1h]))')
    report(bool(logs), "logs arrive in Loki", "nothing from flux-system in the last hour")
    for series in query("vmsingle-vm:8428", "/api/v1/query", 'ALERTS{alertstate="firing", severity=~"warning|critical"}'):
        labels = series["metric"]
        print(f"      firing now: {labels['alertname']} " + " ".join(
            f"{k}={v}" for k, v in sorted(labels.items()) if k in ("namespace", "name", "id", "pod", "job")))


def alert():
    done = run("kubectl", "-n", "monitoring", "exec", "vmalertmanager-vm-0", "-c", "alertmanager", "--",
               "amtool", "--alertmanager.url=http://localhost:9093", "alert", "add", "TestAlert", "severity=warning",
               '--annotation=summary="This is a test"', '--annotation=description="Alerts from the homelab reach you."')
    report(done.returncode == 0, "Alertmanager takes a test alert", done.stderr.strip())
    if not done.returncode:
        print("      its mail should arrive within a few minutes, and one that it is resolved some ten minutes after")


def storage(nas):
    classes = [c["metadata"]["name"] for c in get("storageclasses.storage.k8s.io")
               if c["provisioner"] == "csi.proxmox.sinextra.dev"]
    report(len(classes) == 2, "both Proxmox StorageClasses exist", str(classes))
    objects = [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}}]
    targets = {name: {"persistentVolumeClaim": {"claimName": name}} for name in classes}
    for name in classes:
        objects.append({"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": name, "namespace": NAMESPACE}, "spec": {
            "accessModes": ["ReadWriteOnce"], "storageClassName": name, "resources": {"requests": {"storage": "1Gi"}}}})
    targets["nas"] = {"nfs": {"server": nas, "path": "/srv/nas/shared"}}
    for name, volume in targets.items():
        objects.append({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": NAMESPACE}, "spec": {
            "restartPolicy": "Never", "automountServiceAccountToken": False,
            "securityContext": {"runAsUser": 1000, "runAsGroup": 1000, "runAsNonRoot": True, "fsGroup": NAS_GID,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{"name": "write", "image": "busybox:1.37", "volumeMounts": [{"name": "data", "mountPath": "/data"}],
                            "command": ["sh", "-ec", "f=/data/.stage3-verify; echo works > $f; sync; grep -q works $f; rm $f"],
                            "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}}],
            "volumes": [{"name": "data", **volume}]}})
    try:
        done = run("kubectl", "create", "-f", "-", input=yaml.safe_dump_all(objects))
        report(done.returncode == 0, "create the test volumes", done.stderr.strip())
        if done.returncode:
            return
        for name in targets:
            done = run("kubectl", "-n", NAMESPACE, "wait", "--for=jsonpath={.status.phase}=Succeeded", "--timeout=4m", f"pod/{name}")
            detail = ""
            if done.returncode:
                detail = run("kubectl", "-n", NAMESPACE, "get", "events", "--sort-by=.lastTimestamp",
                             "-o", "custom-columns=ON:.involvedObject.name,MESSAGE:.message", "--no-headers").stdout.strip()[-1500:]
            report(done.returncode == 0, f"a pod writes to {name}", "\n" + detail)
    finally:
        print("      removing the test volumes", flush=True)
        done = run("kubectl", "delete", "namespace", NAMESPACE, "--ignore-not-found", "--timeout=4m")
        report(done.returncode == 0, "the test volumes are gone again", done.stderr.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--public", action="store_true")
    parser.add_argument("--no-storage", action="store_true")
    parser.add_argument("--test-alert", action="store_true")
    options = parser.parse_args()

    network = yaml.safe_load((REPO / "stage0-network/group_vars/all/network.yml").read_text())
    vlan = next(v for v in network["vlans"] if v["name"] == "servers")
    internal, public = network["site"]["internal_zone"], network["site"]["public_domain"]
    if run("kubectl", "version").returncode:
        sys.exit(f"The cluster does not answer. KUBECONFIG is {os.environ['KUBECONFIG']}; `task stage2:access` fetches it.")

    ready("kustomizations.kustomize.toolkit.fluxcd.io")
    ready("helmreleases.helm.toolkit.fluxcd.io")
    ready("certificates.cert-manager.io")
    for gateway in ready("gateways.gateway.networking.k8s.io", "Programmed"):
        name = gateway["metadata"]["name"]
        have = [a["value"] for a in gateway.get("status", {}).get("addresses", [])]
        report(have == [vlan["gateways"].get(name)], f"the {name} Gateway has its address", str(have))

    # By name, so this covers DNS, ARP, the route and a certificate that curl trusts.
    page(f"https://hello.{internal}", f"https://hello.{internal}/")
    page(f"https://grafana.{internal}", f"https://grafana.{internal}/api/health", text='"database"')
    page(f"https://nextcloud.{internal}", f"https://nextcloud.{internal}/status.php", text='"installed":true')
    # The certificate is Cloudflare's to trust, not ours, hence --insecure.
    page(f"https://hello.{public}, straight from its Gateway", f"https://hello.{public}/",
         "--insecure", "--resolve", f"hello.{public}:443:{vlan['gateways']['external']}")
    if options.public:
        page(f"https://hello.{public}, through Cloudflare", f"https://hello.{public}/")
    sso(public, vlan)
    databases()
    usage()
    monitoring()
    if options.test_alert:
        alert()
    if not options.no_storage:
        storage(network["infra_hosts"]["nas"]["ip"])

    print(f"\n{len(failures)} failed" if failures else "\nstage 3 works")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
