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


def parse(text: str) -> Dict[str, List[str]]:
    """Config text -> {block header: [body lines]}. Single-line blocks map to []."""
    blocks: Dict[str, List[str]] = {}
    # The block that indented lines belong to. Only a column-0 line opens one;
    # an indented line with no opener above it is a global setting, and the
    # next indented line is another global, not its body.
    current: str | None = None

    for raw in text.splitlines():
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


def merge_script(rendered: str) -> str:
    """Turn a rendered config file into something that can be typed at the CLI.

    A config file relies on `#` to close a block; the CLI does not, and a
    global setting typed while still inside `interface ...` is rejected. So each
    separator becomes `return` + `system-view`, which gets back to system view
    from any depth. `return` at the end of the file is dropped for the same
    reason, and the session ends in user view.
    """
    out = ["system-view"]
    for raw in rendered.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.strip() == "return":
            continue
        if line.strip() == "#":
            if out[-1] != "system-view":
                out += ["return", "system-view"]
            continue
        out.append(line.strip())
    if out[-1] == "system-view":
        out.pop()
    else:
        out.append("return")
    out.append("quit")
    return "\n".join(out) + "\n"


FILTERS = {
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
