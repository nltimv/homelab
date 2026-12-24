#!/usr/bin/env python3
"""Prove that the PostgreSQL backups can be restored, to a chosen moment.

    tools/restore_drill.py

Writes a row to a database of its own in the running cluster, notes the time,
and writes a second row. Then it builds a new cluster from nothing but the
backup bucket, as things were at the noted time: the first row has to be in it
and the second must not. The new cluster and the drill's database are removed
again. The apps' databases are not touched and keep running.

Takes some minutes. Uses $KUBECONFIG, or else what `task stage2:access` fetched.
"""

import json
import os
import pathlib
import subprocess
import sys
import time

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
NAMESPACE, SOURCE, RESTORED, DATABASE = "databases", "postgres", "restore-drill", "restore_drill"
PLUGIN = "barman-cloud.cloudnative-pg.io"

os.environ.setdefault("KUBECONFIG", str(REPO / "stage2-cluster/clusterconfig/kubeconfig"))


class Failed(Exception):
    pass


def kubectl(*command, **kwargs):
    done = subprocess.run(["kubectl", "-n", NAMESPACE, *command], text=True, capture_output=True, **kwargs)
    if done.returncode:
        raise Failed(f"kubectl {' '.join(command)}\n{done.stderr.strip()}")
    return done.stdout


def get(kind, *name):
    return json.loads(kubectl("get", kind, *name, "-o", "json"))


def create(manifest):
    kubectl("create", "-f", "-", input=yaml.safe_dump(manifest))


def sql(cluster, statement, database="postgres"):
    primary = get("clusters.postgresql.cnpg.io", cluster)["status"]["currentPrimary"]
    return kubectl("exec", primary, "-c", "postgres", "--", "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                   "-d", database, "-c", statement).strip()


def wait(what, minutes, condition):
    print(f"      waiting for {what}", flush=True)
    end = time.monotonic() + minutes * 60
    while not condition():
        if time.monotonic() > end:
            raise Failed(f"no {what} after {minutes} minutes")
        time.sleep(5)


def databases(cluster):
    return set(sql(cluster, "SELECT datname FROM pg_database WHERE NOT datistemplate").splitlines())


def backup():
    """There has to be a full backup from before the chosen moment."""
    done = [b for b in get("backups.postgresql.cnpg.io")["items"]
            if b["spec"]["cluster"]["name"] == SOURCE and b.get("status", {}).get("phase") == "completed"]
    if done:
        print(f"ok    there are {len(done)} full backups, the last from {max(b['status']['stoppedAt'] for b in done)}")
        return
    name = f"{RESTORED}-{int(time.time())}"
    create({"apiVersion": "postgresql.cnpg.io/v1", "kind": "Backup", "metadata": {"name": name},
            "spec": {"cluster": {"name": SOURCE}, "method": "plugin", "pluginConfiguration": {"name": PLUGIN}}})

    def finished():
        status = get("backups.postgresql.cnpg.io", name).get("status", {})
        if status.get("phase") == "failed":
            raise Failed(f"the backup failed: {status.get('error')}")
        return status.get("phase") == "completed"
    wait("full backup, the first one", 15, finished)


def write_rows():
    """Returns the moment between the two rows, once both have reached the bucket."""
    sql(SOURCE, f"DROP DATABASE IF EXISTS {DATABASE}")
    sql(SOURCE, f"CREATE DATABASE {DATABASE}")
    sql(SOURCE, "CREATE TABLE rows (name text); INSERT INTO rows VALUES ('before')", DATABASE)
    time.sleep(2)
    moment = sql(SOURCE, "SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US') || '+00'")
    time.sleep(2)
    sql(SOURCE, "INSERT INTO rows VALUES ('after')", DATABASE)
    segment = sql(SOURCE, "SELECT pg_walfile_name(pg_switch_wal())")
    wait("change log in the bucket", 10, lambda: sql(SOURCE, "SELECT last_archived_wal FROM pg_stat_archiver") >= segment)
    return moment


def restore(moment):
    source = get("clusters.postgresql.cnpg.io", SOURCE)["spec"]
    parameters = next(p for p in source["plugins"] if p["name"] == PLUGIN)["parameters"]
    create({"apiVersion": "postgresql.cnpg.io/v1", "kind": "Cluster", "metadata": {"name": RESTORED}, "spec": {
        "instances": 1,
        "imageName": source["imageName"],
        "storage": source["storage"],
        "resources": source.get("resources", {}),
        "postgresql": {"parameters": {k: source["postgresql"]["parameters"][k] for k in ("max_connections", "shared_buffers")}},
        "bootstrap": {"recovery": {"source": "bucket", "recoveryTarget": {"targetTime": moment}}},
        # No `plugins`: it reads the bucket and writes nothing to it.
        "externalClusters": [{"name": "bucket", "plugin": {"name": PLUGIN, "parameters": {
            "barmanObjectName": parameters["barmanObjectName"], "serverName": parameters.get("serverName", SOURCE)}}}],
    }})
    wait("new cluster, made from the bucket", 20, lambda: any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in get("clusters.postgresql.cnpg.io", RESTORED).get("status", {}).get("conditions", [])))


def clean_up():
    print("      removing the new cluster and the drill's database", flush=True)
    kubectl("delete", "clusters.postgresql.cnpg.io", RESTORED, "--ignore-not-found", "--timeout=5m")
    sql(SOURCE, f"DROP DATABASE IF EXISTS {DATABASE}")


def main():
    try:
        kubectl("delete", "clusters.postgresql.cnpg.io", RESTORED, "--ignore-not-found", "--timeout=5m")
        backup()
        try:
            moment = write_rows()
            print(f"ok    wrote a row before and a row after {moment}")
            restore(moment)
            rows = sql(RESTORED, "SELECT string_agg(name, ',') FROM rows", DATABASE)
            if rows != "before":
                raise Failed(f"the new cluster has the rows {rows!r}, not just 'before'")
            print("ok    the new cluster has the first row and not the second")
            missing = databases(SOURCE) - databases(RESTORED)
            if missing:
                raise Failed(f"the new cluster lacks the databases {sorted(missing)}")
            print(f"ok    it has every database: {', '.join(sorted(databases(RESTORED)))}")
        finally:
            clean_up()
    except Failed as failure:
        sys.exit(f"FAIL  {failure}")
    print("\nthe backups work")


if __name__ == "__main__":
    main()
