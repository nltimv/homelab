#!/usr/bin/env python3
"""Run the real job playbooks against a pretend estate (fake_tool.py).

    python3 tests/test_jobs.py

talhelper, sops, age, git and ansible-playbook are the real ones and must be
on the PATH. Proxmox, Talos and Kubernetes are not touched: what is checked is
what the jobs would do to them, and in which order.
"""

import copy
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import yaml

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent.parent
REAL_TALHELPER = shutil.which("talhelper")


def run(*command, **kwargs):
    return subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE, **kwargs).stdout


class Jobs(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = pathlib.Path(scratch.name)
        # The playbooks read talconfig.yaml next to themselves: work on a copy,
        # so that a test can change it.
        for part in ("stage2-cluster", "stage0-network/group_vars", "stage3-platform"):
            shutil.copytree(REPO / part, self.dir / "repo" / part,
                            ignore=shutil.ignore_patterns(".terraform", "clusterconfig"))
        self.stage2 = self.dir / "repo" / "stage2-cluster"

        tools = self.dir / "bin"
        tools.mkdir()
        for name in ("tofu", "talosctl", "kubectl", "curl"):
            (tools / name).symlink_to(self.stage2 / "tests" / "fake_tool.py")
        # The real talhelper, without registering the schematic at the factory.
        (tools / "talhelper").write_text(
            f'#!/bin/sh\nc=$1; shift\ncase $c in genurl|genconfig) set -- "$@" --offline-mode;; esac\nexec {REAL_TALHELPER} "$c" "$@"\n')
        (tools / "talhelper").chmod(0o755)

        home = self.dir / "home"
        (home / ".config/sops/age").mkdir(parents=True)
        (home / ".ssh").mkdir()
        for name in ("homelab-secrets", "homelab-secrets.pub", "known_hosts"):
            (home / ".ssh" / name).write_text("x")
        run("age-keygen", "-o", str(home / ".config/sops/age/keys.txt"), stderr=subprocess.DEVNULL)
        recipient = run("age-keygen", "-y", str(home / ".config/sops/age/keys.txt")).strip()

        secrets = self.dir / "secrets"
        (secrets / "stage2-cluster").mkdir(parents=True)
        (secrets / "stage1-bootstrap/pve-api-tokens").mkdir(parents=True)
        (secrets / ".sops.yaml").write_text(f"creation_rules:\n  - age: {recipient}\n")
        (secrets / "stage2-cluster/talsecret.sops.yaml").write_text(run(REAL_TALHELPER, "gensecret"))
        (secrets / "stage1-bootstrap/pve-api-tokens/tofu.sops.yml").write_text("token_id: tofu@pve!stage2\ntoken_secret: s3cret\n")
        for f in ("stage2-cluster/talsecret.sops.yaml", "stage1-bootstrap/pve-api-tokens/tofu.sops.yml"):
            run("sops", "encrypt", "--age", recipient, "--in-place", f, cwd=secrets)
        git = ("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        run(*git, "init", "-q", "-b", "main", cwd=secrets)
        run(*git, "add", "-A", cwd=secrets)
        run(*git, "commit", "-qm", "x", cwd=secrets)

        self.base = self.dir / "base"
        (self.base / "tofu-state").mkdir(parents=True)
        (self.base / "tofu-state/stage2.tfstate").write_text("{}")
        self.estate = self.dir / "estate.json"
        self.estate.write_text(json.dumps({"nodes": {}, "log": []}))

    def job(self, name, ok=True, **extra):
        """Run a job; return what it changed, in order (health checks left out)."""
        state = json.loads(self.estate.read_text())
        state["log"] = []
        self.estate.write_text(json.dumps(state))
        extra = {"stage2_base": str(self.base), "stage2_home": str(self.dir / "home"),
                 "stage2_secrets_repo": str(self.dir / "secrets"), "stage2_reboot_grace": 0, "stage2_retry_delay": 0, **extra}
        result = subprocess.run(
            ["ansible-playbook", "-i", "localhost,", str(self.stage2 / "playbooks" / f"{name}.yml"), "-e", json.dumps(extra)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env={**os.environ, "PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "FAKE_ESTATE": str(self.estate),
                 "ANSIBLE_NOCOLOR": "1"})
        self.output = result.stdout
        self.assertEqual(result.returncode == 0, ok, result.stdout[-6000:])
        self.assertNotIn("s3cret", result.stdout)
        self.log = json.loads(self.estate.read_text())["log"]
        return [entry for entry in self.log if entry != "health"]

    def nodes(self):
        return json.loads(self.estate.read_text())["nodes"]

    def edit(self, name, old, new):
        text = (self.stage2 / name).read_text()
        self.assertIn(old, text)
        (self.stage2 / name).write_text(text.replace(old, new, 1))

    def test_build_and_replace(self):
        names = ["talos-cp1", "talos-cp2", "talos-cp3", "talos-w1", "talos-w2", "talos-w3"]
        self.assertEqual(self.job("plan"), [])
        built = self.job("cluster")
        self.assertEqual(sorted(built[:6]), [f"tofu create {n}" for n in names])
        self.assertEqual(built[6:], [f"apply-config {n}" for n in names] + [
            "bootstrap talos-cp1", "kubectl label region=homelab zone=pve-host", "kubectl apply gotk-components.yaml", "kubectl apply secret sops-age",
            "kubectl apply secret homelab-secrets-deploy-key", "kubectl apply gotk-sync.yaml"])

        # Again: nothing but the two Secrets that Git cannot hold.
        self.assertEqual(self.job("cluster"), ["kubectl apply secret sops-age", "kubectl apply secret homelab-secrets-deploy-key"])

        # Replacing the very node etcd was bootstrapped on must not bootstrap again.
        replaced = self.job("replace", node="talos-cp1")
        self.assertEqual(replaced, [
            "kubectl drain talos-cp1", "snapshot", "remove-member id-talos-cp1", "kubectl delete talos-cp1",
            "tofu delete talos-cp1", "tofu create talos-cp1", "apply-config talos-cp1",
            "kubectl label region=homelab zone=pve-host"])
        self.job("cluster")
        self.assertNotIn("bootstrap", " ".join(self.log))

    def test_destroy_and_restore(self):
        self.job("cluster")

        # Destroy asks for the name, snapshots, and a rebuild can start from that.
        self.assertEqual(self.job("destroy", ok=False, confirm="yes"), [])
        self.assertEqual(self.job("destroy", confirm="homelab", skip_snapshot="")[0], "snapshot")
        self.assertEqual(self.nodes(), {})
        rebuilt = self.job("cluster", restore_from="latest", confirm="")
        self.assertIn("bootstrap talos-cp1 the-etcd-data", rebuilt)
        self.assertEqual(list((self.base / "stage2").glob("*.snapshot")), [])

        # Restoring over a live cluster is refused.
        self.job("cluster", ok=False, restore_from="latest")
        self.assertIn("already has data", self.output)

    def test_upgrade(self):
        self.job("cluster")

        # A new Kubernetes version goes through the upgrade job or not at all.
        self.edit("talenv.yaml", "kubernetesVersion: v1.36.8", "kubernetesVersion: v1.36.7")
        self.assertEqual(self.job("cluster", ok=False), [])
        self.assertIn("stage2-upgrade", self.output)
        self.edit("talenv.yaml", "talosVersion: v1.13.13", "talosVersion: v1.13.12")
        upgraded = self.job("upgrade")
        order = [n["hostname"] for n in yaml.safe_load((self.stage2 / "talconfig.yaml").read_text())["nodes"]]
        self.assertEqual(upgraded, ["snapshot"] + [f"upgrade {n}" for n in order] + ["upgrade-k8s 1.36.7"]
                         + [f"apply-config {n}" for n in order])
        for i, entry in enumerate(self.log):
            if entry.startswith(("upgrade talos", "apply-config")):
                self.assertEqual(self.log[i + 1], "health", "every node is followed by a health check")
        self.assertEqual(self.job("upgrade"), ["snapshot"])

    def test_remove_a_node(self):
        self.job("cluster")

        # Taking a node out of talconfig.yaml deletes its VM only when confirmed.
        text = yaml.safe_load((self.stage2 / "talconfig.yaml").read_text())
        smaller = copy.deepcopy(text)
        smaller["nodes"] = smaller["nodes"][:-1]
        (self.stage2 / "talconfig.yaml").write_text(yaml.safe_dump(smaller, sort_keys=False))
        self.assertEqual(self.job("cluster", ok=False), [])
        self.assertIn("talos-w3", self.output)
        self.assertIn("tofu delete talos-w3", self.job("cluster", confirm="delete-vm"))


if __name__ == "__main__":
    unittest.main()
