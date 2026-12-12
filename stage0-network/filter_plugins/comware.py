"""Parse Comware configuration text and diff it against a rendered config.

`display current-configuration` cannot be compared to a rendered file line by
line: the running config carries defaults we do not manage and orders sections
its own way. So this parses both into blocks and compares only the blocks we
actually render — which is the honest definition of drift for this repo.

Block model, matching Comware's own output: a line at column 0 opens a block and
the indented lines under it are its body. Global settings (`dhcp enable`,
`ip route-static ...`) are printed indented by one space with no opener above
them, often several to a `#` section; each becomes a single-line block keyed by
itself. `#` is a separator, not a comment, and is dropped.

Some lines are defaults the device prints on its own and this repo has no reason
to render (`port link-mode bridge` on every port, the `network-operator` role on
every local user). `ignore` takes regexes for those: an extra device-side line
that matches one is not drift.

Importable standalone so `tools/drift.py` and CI can use it without Ansible.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Tuple

# Lines that exist only to steer the device while a config is being applied, or
# that the device never echoes back in `display current-configuration`.
_IGNORE_LINE = re.compile(r"^\s*(undo\s|return$|quit$|save\b|version\s)")

# Comware collapses runs of whitespace differently in places; normalise.
_WS = re.compile(r"\s+")


def _norm(line: str) -> str:
    return _WS.sub(" ", line.strip())


def _lines(text: str) -> List[str]:
    """Split device output into lines. Over ssh, Comware ends lines with
    `\r\r\n`; a plain splitlines() reads that as a blank line after every
    line, and a blank line closes the current block."""
    return text.replace("\r", "").split("\n")


def parse(text: str) -> Dict[str, List[str]]:
    """Config text -> {block header: [body lines]}. Single-line blocks map to []."""
    blocks: Dict[str, List[str]] = {}
    # The block that indented lines belong to. Only a column-0 line opens one;
    # an indented line with no opener above it is a global setting, and the
    # next indented line is another global, not its body.
    current: str | None = None

    for raw in _lines(text):
        if not raw.strip() or raw.strip() == "#":
            current = None
            continue
        if _IGNORE_LINE.match(raw):
            continue

        indented = raw[:1] in (" ", "\t")
        line = _norm(raw)

        if indented and current is not None:
            blocks[current].append(line)
        elif indented:
            blocks.setdefault(line, [])
        else:
            current = line
            blocks.setdefault(current, [])

    return blocks


def drift(
    running: str,
    rendered: str,
    strict: bool = False,
    ignore: Iterable[str] = (),
) -> Dict[str, list]:
    """Compare a device's running config against what this repo renders.

    Returns four buckets:
      missing_blocks   rendered blocks the device does not have at all
      missing_lines    (block, line) we render and the device lacks
      extra_lines      (block, line) the device has inside a block we manage
      unmanaged_blocks blocks the device has that we do not render
                       (reported only when strict=True — a stock switch has
                       plenty of these and they are not drift)

    `ignore` is a list of regexes for device-side lines that are defaults, not
    drift; they are dropped from `extra_lines` only, never from the rest.
    """
    patterns = [re.compile(p) for p in ignore]
    run = parse(running)
    ren = parse(rendered)

    missing_blocks: List[str] = []
    missing_lines: List[Tuple[str, str]] = []
    extra_lines: List[Tuple[str, str]] = []

    for header, body in ren.items():
        if header not in run:
            missing_blocks.append(header)
            continue
        have = run[header]
        for line in body:
            if line not in have:
                missing_lines.append((header, line))
        for line in have:
            if line not in body and not any(p.search(line) for p in patterns):
                extra_lines.append((header, line))

    unmanaged_blocks = [h for h in run if h not in ren] if strict else []

    return {
        "missing_blocks": missing_blocks,
        "missing_lines": missing_lines,
        "extra_lines": extra_lines,
        "unmanaged_blocks": unmanaged_blocks,
    }


def has_drift(report: Dict[str, list]) -> bool:
    return any(report[k] for k in report)


def drift_lines(report: Dict[str, list]) -> List[str]:
    """The drift report as a list, in the order you want to read it."""
    out: List[str] = []
    for header in report["missing_blocks"]:
        out.append(f"missing from device : {header}")
    for header, line in report["missing_lines"]:
        out.append(f"missing from device : {header} / {line}")
    for header, line in report["extra_lines"]:
        out.append(f"only on device      : {header} / {line}")
    for header in report["unmanaged_blocks"]:
        out.append(f"unmanaged on device : {header}")
    return out or ["no drift"]


def format_drift(report: Dict[str, list]) -> str:
    return "\n".join(drift_lines(report))


# What Comware prints when it rejects a line typed at the CLI. None of these
# contain the word "Error", so a check for that alone passes a failed apply.
_CLI_ERROR = re.compile(
    r"^\s*% ?(Unrecognized|Incomplete|Ambiguous|Wrong parameter|Too many)"
    r"|^\s*Error",
    re.MULTILINE,
)


def cli_errors(output: str) -> List[str]:
    """The lines of a CLI session's output that report a rejected command."""
    return [line.strip() for line in output.splitlines() if _CLI_ERROR.match(line)]


def _chunks(text: str) -> List[Tuple[str, List[str]]]:
    """Config text -> [(block header, its raw lines)], in file order.

    The same block model as parse(), but keeping each block's lines exactly as
    written, `undo` lines included, so they can be typed at the CLI.
    """
    chunks: List[Tuple[str, List[str]]] = []
    current: List[str] | None = None

    for raw in _lines(text):
        stripped = raw.strip()
        if not stripped or stripped == "#":
            current = None
            continue
        if stripped == "return":
            continue
        indented = raw[:1] in (" ", "\t")
        if indented and current is not None:
            current.append(stripped)
        else:
            current = [stripped]
            chunks.append((_norm(raw), current))
            if indented:
                current = None  # a global setting has no body
    return chunks


def merge_script(rendered: str, running: str | None = None) -> str:
    """Turn a rendered config file into something that can be typed at the CLI.

    A config file relies on `#` to close a block; the CLI does not, and a
    global setting typed while still inside `interface ...` is rejected. So
    every block starts with `system-view` and ends with `return`.

    Given the running config, only blocks that differ from it are sent: the
    fewer lines typed into a live switch, the fewer that can go wrong, and
    blocks such as an SSH public key are never re-entered unchanged.
    """
    run = parse(running) if running is not None else None
    ren = parse(rendered)

    out: List[str] = []
    for header, lines in _chunks(rendered):
        if run is not None and header in run:
            want = ren.get(header, [])
            if all(line in run[header] for line in want):
                continue
        out += ["system-view"] + lines + ["return"]
    out.append("quit")
    return "\n".join(out) + "\n"


# DER prefix of a SubjectPublicKeyInfo for an EC key on P-256 (id-ecPublicKey,
# prime256v1, then the BIT STRING header for a 65-byte uncompressed point).
_P256_SPKI_PREFIX = bytes.fromhex(
    "3059301306072A8648CE3D020106082A8648CE3D030107034200"
)


def _ssh_strings(blob: bytes) -> List[bytes]:
    out = []
    while blob:
        n = int.from_bytes(blob[:4], "big")
        out.append(blob[4 : 4 + n])
        blob = blob[4 + n :]
    return out


def peer_key_lines(openssh_pub: str, width: int = 74) -> List[str]:
    """An OpenSSH public key line -> the hex lines of a Comware
    `public-key peer` block, wrapped the way the switch prints them.

    Only ecdsa-sha2-nistp256, the key type this switch's peers use: the
    switch stores the DER SubjectPublicKeyInfo, which for P-256 is a fixed
    prefix followed by the point from the OpenSSH blob.
    """
    import base64

    parts = openssh_pub.split()
    if len(parts) < 2 or parts[0] != "ecdsa-sha2-nistp256":
        raise ValueError(
            "comware_peer_key_lines: expected an ecdsa-sha2-nistp256 public key, "
            f"got {parts[0] if parts else 'nothing'}"
        )
    kind, curve, point = _ssh_strings(base64.b64decode(parts[1]))
    if kind != b"ecdsa-sha2-nistp256" or curve != b"nistp256" or len(point) != 65:
        raise ValueError("comware_peer_key_lines: malformed nistp256 key blob")
    hexed = (_P256_SPKI_PREFIX + point).hex().upper()
    return [hexed[i : i + width] for i in range(0, len(hexed), width)]


FILTERS = {
    "comware_peer_key_lines": peer_key_lines,
    "comware_cli_errors": cli_errors,
    "comware_merge_script": merge_script,
    "comware_parse": parse,
    "comware_drift": drift,
    "comware_has_drift": has_drift,
    "comware_drift_lines": drift_lines,
    "comware_format_drift": format_drift,
}


class FilterModule(object):
    def filters(self):
        return dict(FILTERS)
