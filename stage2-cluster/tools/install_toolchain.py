#!/usr/bin/env python3
"""Install the runner's pinned toolchain into a directory (CI, or a laptop).

    tools/install_toolchain.py ~/.local/bin

The same versions and checksums stage 1 puts on the runner, from the same
list: stage1-bootstrap/roles/toolchain/defaults/main.yml. Linux amd64.
"""

import hashlib
import io
import pathlib
import sys
import tarfile
import urllib.request

import yaml

TOOLS = pathlib.Path(__file__).resolve().parents[2] / "stage1-bootstrap/roles/toolchain/defaults/main.yml"


def main() -> int:
    target = pathlib.Path(sys.argv[1]).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    for tool in yaml.safe_load(TOOLS.read_text())["toolchain_tools"]:
        with urllib.request.urlopen(tool["url"].replace("@VERSION@", tool["version"])) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != tool["sha256"]:
            print(f"{tool['name']}: checksum mismatch", file=sys.stderr)
            return 1
        files = {tool["binaries"][0]: data}
        if tool["archive"]:
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                files = {pathlib.PurePath(m.name).name: archive.extractfile(m).read()
                         for m in archive if m.isfile() and pathlib.PurePath(m.name).name in tool["binaries"]}
        for name, content in files.items():
            (target / name).write_bytes(content)
            (target / name).chmod(0o755)
        print(f"{tool['name']} {tool['version']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
