#!/usr/bin/env python3
"""Render cilium/cilium.yaml from cilium/values.yaml with `helm template`.

    render_cilium.py            write cilium/cilium.yaml
    render_cilium.py --check    fail if it is not up to date (CI)

The chart is the published one, from helm.cilium.io. Set CILIUM_CHART to an
unpacked copy of it to work without that host; the chart in Cilium's source tree
is not the same, as it lacks the image digests. Every object gets
the annotations Helm puts on what it owns, so that stage 3's HelmRelease can
adopt the running Cilium as an upgrade.
"""

import os
import pathlib
import re
import subprocess
import sys

import yaml

CILIUM_VERSION = "1.20.6"
RELEASE, NAMESPACE = "cilium", "kube-system"

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "cilium" / "cilium.yaml"


def render() -> str:
    kubernetes = re.search(r"^kubernetesVersion: v(\S+)", (ROOT / "talenv.yaml").read_text(), re.M).group(1)
    chart = os.environ.get("CILIUM_CHART")
    source = [chart] if chart else ["cilium", "--repo", "https://helm.cilium.io"]
    text = subprocess.run(
        ["helm", "template", RELEASE, *source, "--version", CILIUM_VERSION, "--namespace", NAMESPACE,
         "--kube-version", kubernetes, "--values", str(ROOT / "cilium" / "values.yaml")],
        check=True, stdout=subprocess.PIPE, text=True).stdout
    documents = [d for d in yaml.safe_load_all(text) if d]
    for document in documents:
        meta = document["metadata"]
        meta.setdefault("labels", {})["app.kubernetes.io/managed-by"] = "Helm"
        meta["annotations"] = {**(meta.get("annotations") or {}),
                               "meta.helm.sh/release-name": RELEASE,
                               "meta.helm.sh/release-namespace": NAMESPACE}
    header = (f"# Cilium {CILIUM_VERSION}, rendered by tools/render_cilium.py from cilium/values.yaml.\n"
              "# Do not edit: change the values and render again.\n")
    return header + yaml.safe_dump_all(documents, sort_keys=False, width=1000)


def main() -> int:
    text = render()
    if "--check" in sys.argv[1:]:
        if OUT.read_text() != text:
            print("cilium/cilium.yaml is out of date: run `task stage2:render`", file=sys.stderr)
            return 1
        print("cilium/cilium.yaml is up to date")
        return 0
    OUT.write_text(text)
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
