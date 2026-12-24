#!/usr/bin/env python3
"""Apply everything stage 3 deploys to a throwaway Kubernetes API server.

    tests/apply.py

Starts etcd and kube-apiserver (no nodes, no controllers) on this machine,
follows clusters/homelab the way Flux does, renders each HelmRelease's chart
with its values, and applies the lot with strict validation. That finds unknown
fields, wrong API versions, missing CRDs, values a chart rejects, and pods that
the namespace's Pod Security level would refuse, all before Flux meets them.

Needs git, helm and kubectl, and internet for the charts and CRDs. CHARTS_DIR
holds unpacked charts, by chart name, to use instead of the published ones.
"""

import hashlib
import io
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from make_secrets import SECRETS, mail_values, people_blueprint  # noqa: E402

# kube-apiserver and etcd as the Kubernetes project builds them for tests.
# Keep the minor version that of stage 2's talenv.yaml.
ENVTEST = "v1.36.2"
ENVTEST_SHA512 = ("ea743186c8a799f5cf8faf16969f86189d003cb7d130e0ac4b58789f1e5748dc"
                  "f30ebe91c837a10d5ac415383da3e10b9e64d65785c938c23e739781cfb76f08")
CACHE = pathlib.Path(os.environ.get("XDG_CACHE_HOME", pathlib.Path.home() / ".cache")) / f"homelab-envtest-{ENVTEST}"
KUBERNETES = re.search(r"^kubernetesVersion: v(\S+)", (ROOT.parent / "stage2-cluster/talenv.yaml").read_text(), re.M).group(1)

# Talos's own default: `baseline` everywhere but kube-system.
ADMISSION = {
    "apiVersion": "apiserver.config.k8s.io/v1", "kind": "AdmissionConfiguration", "plugins": [{
        "name": "PodSecurity", "configuration": {
            "apiVersion": "pod-security.admission.config.k8s.io/v1", "kind": "PodSecurityConfiguration",
            "defaults": {"enforce": "baseline", "enforce-version": "latest"},
            "exemptions": {"namespaces": ["kube-system"]}}}]}


def run(*command, **kwargs):
    done = subprocess.run([str(c) for c in command], text=True, capture_output=True, **kwargs)
    if done.returncode:
        sys.exit(f"FAILED: {' '.join(map(str, command))}\n{done.stdout[-2000:]}{done.stderr[-6000:]}")
    return done.stdout


class Cluster:
    """etcd and kube-apiserver in a scratch directory."""

    def __init__(self, scratch):
        self.scratch = pathlib.Path(scratch)
        self.processes = []

    def binaries(self):
        if not (CACHE / "kube-apiserver").exists():
            url = ("https://github.com/kubernetes-sigs/controller-tools/releases/download/"
                   f"envtest-{ENVTEST}/envtest-{ENVTEST}-linux-amd64.tar.gz")
            with urllib.request.urlopen(url) as response:
                archive = response.read()
            if hashlib.sha512(archive).hexdigest() != ENVTEST_SHA512:
                sys.exit(f"{url} does not have the expected checksum")
            CACHE.mkdir(parents=True, exist_ok=True)
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                for name in ("etcd", "kube-apiserver"):
                    member = next(m for m in tar if m.name.endswith("/" + name))
                    (CACHE / name).write_bytes(tar.extractfile(member).read())
                    (CACHE / name).chmod(0o755)

    def start(self, name, *arguments):
        log = open(self.scratch / f"{name}.log", "w")
        self.processes.append(subprocess.Popen([CACHE / name, *arguments], stdout=log, stderr=log))

    def __enter__(self):
        self.binaries()
        s = self.scratch
        run("openssl", "genrsa", "-out", s / "sa.key", "2048")
        (s / "tokens.csv").write_text('admin,admin,admin,"system:masters"\n')
        (s / "admission.yaml").write_text(yaml.safe_dump(ADMISSION))
        self.start("etcd", f"--data-dir={s}/etcd", "--listen-client-urls=http://127.0.0.1:23790",
                   "--advertise-client-urls=http://127.0.0.1:23790", "--listen-peer-urls=http://127.0.0.1:23800",
                   "--initial-advertise-peer-urls=http://127.0.0.1:23800", "--initial-cluster=default=http://127.0.0.1:23800")
        self.start("kube-apiserver", "--etcd-servers=http://127.0.0.1:23790", "--secure-port=16443",
                   "--bind-address=127.0.0.1", f"--cert-dir={s}/certs", f"--token-auth-file={s}/tokens.csv",
                   "--authorization-mode=RBAC", "--allow-privileged=true",
                   "--service-cluster-ip-range=10.245.0.0/16",
                   "--service-account-issuer=https://localhost", f"--service-account-key-file={s}/sa.key",
                   f"--service-account-signing-key-file={s}/sa.key", "--disable-admission-plugins=ServiceAccount",
                   f"--admission-control-config-file={s}/admission.yaml")
        for _ in range(60):
            if subprocess.run([*self.kubectl(), "get", "namespace", "default"], capture_output=True).returncode == 0:
                return self
            if any(p.poll() is not None for p in self.processes):
                break
            time.sleep(1)
        self.stop()
        sys.exit("The API server did not start:\n" + (s / "kube-apiserver.log").read_text()[-3000:])

    def stop(self):
        for process in reversed(self.processes):
            process.terminate()
            process.wait()

    def __exit__(self, *_):
        self.stop()

    def kubectl(self, namespace="default"):
        """`namespace` is for objects that name none; -n would refuse the others."""
        config = self.scratch / f"kubeconfig-{namespace}"
        config.write_text(yaml.safe_dump({
            "apiVersion": "v1", "kind": "Config", "current-context": "test",
            "clusters": [{"name": "test", "cluster": {"server": "https://127.0.0.1:16443", "insecure-skip-tls-verify": True}}],
            "users": [{"name": "admin", "user": {"token": "admin"}}],
            "contexts": [{"name": "test", "context": {"cluster": "test", "user": "admin", "namespace": namespace}}]}))
        return ["kubectl", f"--kubeconfig={config}", f"--cache-dir={self.scratch}/kube-cache"]

    def apply(self, documents, namespace="default"):
        """Server-side apply, as Flux does, refusing fields the API does not know."""
        crds = [d for d in documents if d["kind"] in ("CustomResourceDefinition", "Namespace")]
        kubectl = self.kubectl(namespace)
        # There is no webhook to answer, so registering one would block its objects.
        rest = [d for d in documents if d not in crds and not d["kind"].endswith("WebhookConfiguration")]
        for batch in (crds, rest):
            if batch:
                run(*kubectl, "apply", "--server-side", "--force-conflicts", "--validate=strict", "-f", "-",
                    input=yaml.safe_dump_all(batch))
        names = [f"crd/{d['metadata']['name']}" for d in crds if d["kind"] == "CustomResourceDefinition"]
        if names:
            run(*kubectl, "wait", "--for=condition=Established", "--timeout=60s", *names)
        for document in rest:
            template = document.get("spec", {}).get("template") if isinstance(document.get("spec"), dict) else None
            if document["kind"] in ("Deployment", "DaemonSet", "StatefulSet", "Job"):
                # Only pods are held to the Pod Security level, not what creates them.
                claimed = [{"name": c["metadata"]["name"], "emptyDir": {}} for c in document["spec"].get("volumeClaimTemplates") or []]
                pod = {"apiVersion": "v1", "kind": "Pod", "spec": {
                    **template["spec"], "volumes": (template["spec"].get("volumes") or []) + claimed}, "metadata": {
                    "name": "admission-test", "labels": template["metadata"].get("labels", {})}}
                run(*kubectl, "create", "--dry-run=server", "-n", document["metadata"].get("namespace", namespace), "-f", "-",
                    input=yaml.safe_dump(pod))


# Where the content of a Secret matters: Helm values, and what tests/identity.py logs in as.
STAND_INS = {("alertmanager-email", "values.yaml"): mail_values(
    "me@example.com", {"host": "mail.example.com", "user": "me", "password": "stand-in"}),
    ("authentik-people", "people.yaml"): people_blueprint([
        ("ann", "Ann Example", "ann@example.com", True), ("bob", "Bob: \"the 2nd\"", "bob@example.com", False)]),
    ("postgres-backup-bucket", "BACKUP_BUCKET"): "bucket", ("postgres-backup-bucket", "BACKUP_REGION"): "eu-central-003"}


def merge(into, values):
    for key, value in values.items():
        into[key] = merge(into.get(key) or {}, value) if isinstance(value, dict) else value
    return into


def build(directory):
    if not (directory / "kustomization.yaml").exists():  # Flux then takes every manifest it finds
        return [d for path in sorted(directory.rglob("*.yaml")) for d in yaml.safe_load_all(path.read_text()) if d]
    return [d for d in yaml.safe_load_all(run("kubectl", "kustomize", directory)) if d]


def substitute(documents, post_build):
    """${NAME} in the manifests, from the Secrets a Kustomization names."""
    known = {key: value for source in post_build["substituteFrom"] for (secret, key), value in STAND_INS.items()
             if secret == source["name"]}
    text = re.sub(r"\$\{(\w+)\}", lambda m: known[m[1]], yaml.safe_dump_all(documents))
    return list(yaml.safe_load_all(text))


def chart(release, repositories):
    """What helm-controller would install for a HelmRelease."""
    meta, spec = release["metadata"], release["spec"]
    want = spec["chart"]["spec"]
    local = pathlib.Path(os.environ.get("CHARTS_DIR", "/nonexistent")) / want["chart"]
    repository = repositories[want["sourceRef"]["name"]]
    if local.exists():
        source = [local]
    elif repository.get("type") == "oci":
        source = [f"{repository['url']}/{want['chart']}", "--version", want["version"]]
    else:
        source = [want["chart"], "--repo", repository["url"], "--version", want["version"]]
    values = {}
    for source_of in spec.get("valuesFrom", []):
        merge(values, yaml.safe_load(STAND_INS[source_of["name"], source_of["valuesKey"]]))
    merge(values, spec.get("values", {}))
    text = run("helm", "template", spec.get("releaseName", meta["name"]), *source, "--namespace", meta["namespace"],
               "--kube-version", KUBERNETES, "--include-crds", "--no-hooks", "--values", "-", input=yaml.safe_dump(values))
    return [d for d in yaml.safe_load_all(text) if d]


def main():
    with tempfile.TemporaryDirectory() as scratch, Cluster(scratch) as cluster:
        repos = {"flux-system": ROOT.parent}

        def checkout(name, url, tag):
            repos[name] = pathlib.Path(scratch) / "repos" / name
            run("git", "-c", "advice.detachedHead=false", "clone", "--quiet", "--depth=1", "--branch", tag, url, repos[name])

        entry = build(ROOT / "clusters/homelab/flux-system")
        for path in sorted((ROOT / "clusters/homelab").glob("*.yaml")):
            entry += [d for d in yaml.safe_load_all(path.read_text()) if d]
        cluster.apply(entry)
        print("ok  clusters/homelab")

        for source in entry:
            if source["kind"] == "GitRepository" and "tag" in source["spec"]["ref"]:
                checkout(source["metadata"]["name"], source["spec"]["url"], source["spec"]["ref"]["tag"])

        # In the order Flux would: each one once everything it depends on is in.
        waiting = {d["metadata"]["name"]: d["spec"] for d in entry
                   if d["kind"] == "Kustomization" and d["metadata"]["name"] != "flux-system"}
        applied = set()
        while waiting:
            ready = [n for n, s in waiting.items() if {d["name"] for d in s.get("dependsOn", [])} <= applied]
            if not ready:
                sys.exit(f"These Kustomizations wait for each other or for one that does not exist: {sorted(waiting)}")
            name = ready[0]
            spec = waiting.pop(name)
            if spec["sourceRef"]["name"] == "homelab-secrets":
                # The private repo: stand-ins with the same names and keys.
                documents = [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": e.secret, "namespace": namespace},
                              "stringData": {key: STAND_INS.get((e.secret, key), "stand-in") for key in e.keys}}
                             for e in SECRETS.values() for layer, namespace in e.places if spec["path"].endswith("/" + layer)]
            else:
                documents = build(repos[spec["sourceRef"]["name"]] / spec["path"])
            if "postBuild" in spec:
                documents = substitute(documents, spec["postBuild"])
            cluster.apply(documents)
            print(f"ok  {name}")

            repositories = {d["metadata"]["name"]: d["spec"] for d in documents if d["kind"] == "HelmRepository"}
            for release in (d for d in documents if d["kind"] == "HelmRelease"):
                cluster.apply(chart(release, repositories), release["metadata"]["namespace"])
                print(f"ok    chart of {release['metadata']['name']}")
                if release["metadata"]["name"] == "cilium":
                    # Its operator installs the CRDs, from the source tree.
                    checkout("cilium", "https://github.com/cilium/cilium.git", "v" + release["spec"]["chart"]["spec"]["version"])
                    crds = repos["cilium"] / "pkg/k8s/apis/cilium.io/client/crds"
                    cluster.apply([yaml.safe_load(p.read_text()) for p in sorted(crds.glob("*/*.yaml"))])
            applied.add(name)
    print("everything stage 3 deploys is accepted by Kubernetes " + ENVTEST)


if __name__ == "__main__":
    main()
