#!/usr/bin/env python3
"""Make a link that logs someone in at auth.nltimv.com, once.

    tools/login_link.py <user name> [minutes]

For a first login, and for someone who lost their passkey or password. Whoever
opens it first is logged in as that person, so send it to nobody else. It works
for an hour unless told otherwise. Uses $KUBECONFIG, or else what
`task stage2:access` fetched.
"""

import argparse
import os
import pathlib
import subprocess
import sys

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
os.environ.setdefault("KUBECONFIG", str(REPO / "stage2-cluster/clusterconfig/kubeconfig"))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("user")
    parser.add_argument("minutes", nargs="?", type=int, default=60)
    options = parser.parse_args()

    public = yaml.safe_load((REPO / "stage0-network/group_vars/all/network.yml").read_text())["site"]["public_domain"]
    done = subprocess.run(["kubectl", "-n", "authentik", "exec", "deploy/authentik-worker", "--",
                           "ak", "create_recovery_key", str(options.minutes), options.user], text=True, capture_output=True)
    path = next((line for line in done.stdout.splitlines() if line.startswith("/recovery/")), None)
    if not path:
        sys.exit(f"No link was made.\n{done.stderr.strip()[-1500:]}")
    print(f"https://auth.{public}{path}")


if __name__ == "__main__":
    main()
