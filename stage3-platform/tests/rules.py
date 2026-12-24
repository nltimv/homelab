#!/usr/bin/env python3
"""Run tests/rules.yaml against the alert rules, with VictoriaMetrics' own tool.

    tests/rules.py

Downloads vmalert-tool (Linux amd64, about 150 MB, kept in ~/.cache) the first time.
"""

import hashlib
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
VERSION = "v1.159.0"
SHA256 = "e1a46285b8336b9f626a4e4291c8dc51d690f69e2dc7405bc6c14ec052c8715b"
URL = (f"https://github.com/VictoriaMetrics/VictoriaMetrics/releases/download/{VERSION}/"
       f"vmutils-linux-amd64-{VERSION}.tar.gz")
CACHE = pathlib.Path(os.environ.get("XDG_CACHE_HOME", pathlib.Path.home() / ".cache")) / f"homelab-vmutils-{VERSION}"


def tool():
    path = CACHE / "vmalert-tool-prod"
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile() as archive:
            with urllib.request.urlopen(URL) as response:
                while block := response.read(1 << 20):
                    archive.write(block)
            archive.seek(0)
            if hashlib.file_digest(archive, "sha256").hexdigest() != SHA256:
                sys.exit(f"{URL} does not have the expected checksum")
            archive.seek(0)
            with tarfile.open(fileobj=archive) as tar:
                content = tar.extractfile(path.name).read()
        path.write_bytes(content)
        path.chmod(0o755)
    return path


def main():
    rules = yaml.safe_load((ROOT / "observability/configs/rules.yaml").read_text())["spec"]
    tests = yaml.safe_load((ROOT / "tests/rules.yaml").read_text())
    with tempfile.TemporaryDirectory() as scratch:
        scratch = pathlib.Path(scratch)
        (scratch / "rules.yaml").write_text(yaml.safe_dump(rules, allow_unicode=True))
        (scratch / "tests.yaml").write_text(yaml.safe_dump({**tests, "rule_files": ["rules.yaml"]}, allow_unicode=True))
        done = subprocess.run([tool(), "unittest", f"--files={scratch}/tests.yaml"], text=True, capture_output=True, cwd=scratch)
    output = done.stdout + done.stderr
    if done.returncode or "FAILED" in output:
        sys.exit(output)
    print("the alert rules do what tests/rules.yaml says")


if __name__ == "__main__":
    main()
