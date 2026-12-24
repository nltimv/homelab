#!/usr/bin/env python3
"""Render cilium/cilium.yaml, the Cilium in the machine config, with `helm template`.

    render_cilium.py            write cilium/cilium.yaml
    render_cilium.py --check    fail if it is not up to date (CI)

Version and values come from the HelmRelease that owns Cilium once Flux runs:
stage3-platform/infrastructure/controllers/cilium.yaml. The chart is the
published one, from helm.cilium.io. Set CILIUM_CHART to an unpacked copy of it
to work without that host; the chart in Cilium's source tree is not the same, as
it lacks the image digests. Every object gets the annotations Helm puts on what
it owns, so that the HelmRelease can adopt the running Cilium as an upgrade.
"""

import difflib
import os
import pathlib
import re
import subprocess
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "cilium" / "cilium.yaml"
SOURCE = ROOT.parent / "stage3-platform/infrastructure/controllers/cilium.yaml"


def render() -> str:
    helmrelease = next(d for d in yaml.safe_load_all(SOURCE.read_text()) if d["kind"] == "HelmRelease")
    release, namespace = helmrelease["spec"]["releaseName"], helmrelease["metadata"]["namespace"]
    version, values = helmrelease["spec"]["chart"]["spec"]["version"], helmrelease["spec"]["values"]
    # Left out on purpose: it is what restarts the operator on adoption.
    values["operator"].pop("podAnnotations")

    kubernetes = re.search(r"^kubernetesVersion: v(\S+)", (ROOT / "talenv.yaml").read_text(), re.M).group(1)
    chart = os.environ.get("CILIUM_CHART")
    source = [chart] if chart else ["cilium", "--repo", "https://helm.cilium.io"]
    text = subprocess.run(
        ["helm", "template", release, *source, "--version", version, "--namespace", namespace,
         "--kube-version", kubernetes, "--values", "-"],
        check=True, stdout=subprocess.PIPE, input=yaml.safe_dump(values), text=True).stdout
    documents = [d for d in yaml.safe_load_all(text) if d]
    for document in documents:
        meta = document["metadata"]
        meta.setdefault("labels", {})["app.kubernetes.io/managed-by"] = "Helm"
        meta["annotations"] = {**(meta.get("annotations") or {}),
                               "meta.helm.sh/release-name": release,
                               "meta.helm.sh/release-namespace": namespace}
    header = (f"# Cilium {version}, rendered by tools/render_cilium.py from the HelmRelease in\n"
              "# stage3-platform/infrastructure/controllers/cilium.yaml.\n"
              "# Do not edit: change that and render again.\n")
    return header + yaml.safe_dump_all(documents, sort_keys=False, width=1000)


def main() -> int:
    text = render()
    if "--check" in sys.argv[1:]:
        if OUT.read_text() != text:
            sys.stdout.writelines(difflib.unified_diff(
                OUT.read_text().splitlines(True), text.splitlines(True), "committed", "rendered", n=2))
            print("cilium/cilium.yaml is out of date: run `task stage2:render`", file=sys.stderr)
            return 1
        print("cilium/cilium.yaml is up to date")
        return 0
    OUT.write_text(text)
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
