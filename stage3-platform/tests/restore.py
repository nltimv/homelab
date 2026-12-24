#!/usr/bin/env python3
"""Run databases/ in a throwaway cluster and restore its backup.

    tests/restore.py

Makes a cluster with kind (three workers, for the anti-affinity), installs
cert-manager, CloudNativePG and its backup plugin with this repo's versions and
values, applies databases/configs, and runs tools/restore_drill.py. Backblaze B2
is played by RustFS, with a bucket that refuses deletion like the real one. Its
address and the storage class are all that differs from the homelab.

Needs docker, kind, helm, kubectl, aws and internet, and takes about ten minutes.
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import time

import yaml

from apply import ROOT, STAND_INS, build, chart, run, substitute

NAME = "homelab-restore"
S3 = "http://s3.default.svc:9000"
KEY, SECRET = "test-access-key", "test-secret-key"
BUCKET, REGION = (STAND_INS["postgres-backup-bucket", key] for key in ("BACKUP_BUCKET", "BACKUP_REGION"))


def documents(path):
    return [d for d in yaml.safe_load_all((ROOT / path).read_text()) if d]


def apply(objects, namespace="default"):
    # `namespace` is for objects that name none; -n would refuse the others.
    run("kubectl", "config", "set-context", "--current", f"--namespace={namespace}")
    run("kubectl", "apply", "--server-side", "--force-conflicts", "-f", "-", input=yaml.safe_dump_all(objects))


def install(path):
    """What Flux would do with the HelmReleases in a file, in their order."""
    found = documents(path)
    repositories = {d["metadata"]["name"]: d["spec"] for d in found if d["kind"] == "HelmRepository"}
    for release in (d for d in found if d["kind"] == "HelmRelease"):
        namespace = release["metadata"]["namespace"]
        rendered = chart(release, repositories)
        crds = [d for d in rendered if d["kind"] == "CustomResourceDefinition"]
        if crds:
            apply(crds, namespace)
            run("kubectl", "wait", "--for=condition=Established", "--timeout=60s", *(f"crd/{d['metadata']['name']}" for d in crds))
        rest = [d for d in rendered if d not in crds]
        for attempt in range(12):       # cert-manager's webhook needs a moment after its pod is up
            try:
                apply(rest, namespace)
                break
            except SystemExit:
                if attempt == 11:
                    raise
                time.sleep(5)
        run("kubectl", "-n", namespace, "wait", "--for=condition=Available", "--timeout=5m", "deployment", "--all")
        print(f"ok    {release['metadata']['name']} runs", flush=True)


def bucket():
    apply([{"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "s3", "labels": {"app": "s3"}}, "spec": {"containers": [{
        "name": "s3", "image": "rustfs/rustfs:1.1.0",
        "env": [{"name": "RUSTFS_ACCESS_KEY", "value": KEY}, {"name": "RUSTFS_SECRET_KEY", "value": SECRET},
                {"name": "RUSTFS_REGION", "value": REGION}],
        "readinessProbe": {"httpGet": {"path": "/health", "port": 9000}}}]}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "s3"},
         "spec": {"selector": {"app": "s3"}, "ports": [{"port": 9000}]}}])
    run("kubectl", "-n", "default", "wait", "--for=condition=Ready", "--timeout=3m", "pod/s3")
    login = {**os.environ, "AWS_ACCESS_KEY_ID": KEY, "AWS_SECRET_ACCESS_KEY": SECRET, "AWS_DEFAULT_REGION": REGION}
    aws = ["aws", "--endpoint-url", "http://127.0.0.1:19000", "s3api"]
    forward = subprocess.Popen(["kubectl", "-n", "default", "port-forward", "pod/s3", "19000:9000"], stdout=subprocess.DEVNULL)
    try:
        time.sleep(3)
        run(*aws, "create-bucket", "--bucket", BUCKET, "--object-lock-enabled-for-bucket",
            "--create-bucket-configuration", f"LocationConstraint={REGION}", env=login)
        run(*aws, "put-object-lock-configuration", "--bucket", BUCKET, "--object-lock-configuration",
            '{"ObjectLockEnabled": "Enabled", "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": 30}}}', env=login)
    finally:
        forward.terminate()
    print("ok    a bucket with Object Lock", flush=True)


def postgres():
    login = {"username": "nextcloud", "password": "stand-in"}
    apply([{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name}, "stringData": data} for name, data in {
        "postgres-backup": {"access-key-id": KEY, "secret-access-key": SECRET}, "nextcloud-db": login}.items()], "databases")
    post_build = next(d for d in documents("clusters/homelab/databases.yaml") if "postBuild" in d["spec"])["spec"]["postBuild"]
    manifests = substitute(build(ROOT / "databases/configs"), post_build)
    store = next(d for d in manifests if d["kind"] == "ObjectStore")
    store["spec"]["configuration"]["endpointURL"] = S3
    apply(manifests)
    run("kubectl", "-n", "databases", "wait", "--for=condition=Ready", "--timeout=12m", "clusters.postgresql.cnpg.io/postgres")
    run("kubectl", "-n", "databases", "wait", "--for=jsonpath={.status.applied}=true", "--timeout=3m",
        "databases.postgresql.cnpg.io/nextcloud", "databaseroles.postgresql.cnpg.io/nextcloud")
    tables = run("kubectl", "-n", "databases", "exec", "postgres-1", "-c", "postgres", "--", "psql", "-qAt",
                 f"postgresql://{login['username']}:{login['password']}@postgres-rw/nextcloud",
                 "-c", "CREATE TABLE mine (x int)", "-c", "SELECT current_user")
    if tables.strip() != "nextcloud":
        sys.exit(f"FAILED: logging in as nextcloud gave {tables!r}")
    print("ok    PostgreSQL runs, and Nextcloud can log in and make tables", flush=True)


def explain():
    for command in (("get", "pods,pvc,clusters,backups,databases,databaseroles", "-A", "-o", "wide"),
                    ("get", "events", "-A", "--sort-by=.lastTimestamp"),
                    ("-n", "databases", "logs", "--selector=cnpg.io/cluster", "--all-containers", "--tail=40", "--prefix"),
                    ("-n", "cnpg-system", "logs", "--selector=app.kubernetes.io/name", "--tail=40", "--prefix")):
        done = subprocess.run(["kubectl", *command], text=True, capture_output=True)
        print(f"\n--- kubectl {' '.join(command)}\n{(done.stdout + done.stderr)[-12000:]}", flush=True)


def main():
    with tempfile.TemporaryDirectory() as scratch:
        os.environ["KUBECONFIG"] = str(pathlib.Path(scratch) / "kubeconfig")
        nodes = {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4", "nodes": [{"role": "control-plane"}] + [{"role": "worker"}] * 3}
        try:
            run("kind", "create", "cluster", "--name", NAME, "--wait", "3m", "--config", "-", input=yaml.dump(nodes, Dumper=Plain))
            print("ok    a cluster", flush=True)
            apply(documents("infrastructure/base/namespaces.yaml"))
            apply([{"apiVersion": "storage.k8s.io/v1", "kind": "StorageClass", "metadata": {"name": "proxmox-ssd"},
                    "provisioner": "rancher.io/local-path", "volumeBindingMode": "WaitForFirstConsumer"}])
            install("infrastructure/controllers/cert-manager.yaml")
            install("databases/controllers/cloudnative-pg.yaml")
            bucket()
            postgres()
            if subprocess.run([ROOT / "tools/restore_drill.py"]).returncode:
                sys.exit("FAILED: the restore drill")
        except SystemExit:
            explain()
            raise
        finally:
            subprocess.run(["kind", "delete", "cluster", "--name", NAME], capture_output=True)


class Plain(yaml.SafeDumper):
    """Without anchors for the repeated workers."""

    def ignore_aliases(self, data):
        return True


if __name__ == "__main__":
    main()
