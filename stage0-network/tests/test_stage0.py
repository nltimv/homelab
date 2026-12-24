#!/usr/bin/env python3
"""Tests for the stage 0 model, renderer and drift check.

Deliberately stdlib-only and hardware-free: this runs in CI, and it is the
only thing that can tell you the switch config is wrong *before* you apply it
to the switch you are reaching the switch through.

    tests/test_stage0.py
"""

from __future__ import annotations

import copy
import importlib
import pathlib
import sys
import tempfile

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "filter_plugins"))

import comware  # noqa: E402
import netutil  # noqa: E402
import render  # noqa: E402
import validate  # noqa: E402

GOLDEN = ROOT / "tests" / "golden" / "5130.cfg"
MODEL = yaml.safe_load((ROOT / "group_vars" / "all" / "network.yml").read_text())

failures: list[str] = []


def check(condition: bool, description: str) -> None:
    print(f"{'ok  ' if condition else 'FAIL'}  {description}")
    if not condition:
        failures.append(description)


def validate_model(model: dict) -> bool:
    """Run the validator over a modified model. True when it accepts it."""
    with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as handle:
        yaml.safe_dump(model, handle)
        path = pathlib.Path(handle.name)
    module = importlib.reload(validate)
    module.NETWORK = path
    try:
        return module.main() == 0
    finally:
        path.unlink()


def mutate(**changes):
    """A copy of the real model with one thing broken."""
    model = copy.deepcopy(MODEL)
    for path, value in changes.items():
        target = model
        keys = path.split(".")
        for key in keys[:-1]:
            target = target[int(key)] if isinstance(target, list) else target[key]
        last = keys[-1]
        if isinstance(target, list):
            target[int(last)] = value
        else:
            target[last] = value
    return model


# --- the model itself -------------------------------------------------------

check(validate_model(copy.deepcopy(MODEL)), "the committed network.yml validates")

servers = next(i for i, v in enumerate(MODEL["vlans"]) if v["name"] == "servers")
trunk = next(i for i, p in enumerate(MODEL["ports"]) if p["type"] == "trunk")

check(
    not validate_model(mutate(**{f"vlans.{servers}.svi": "10.100.99.9"})),
    "an SVI outside its own subnet is rejected",
)
check(
    not validate_model(
        mutate(**{f"vlans.{servers}.allocations": {"control_plane": ["10.100.20.150"]}})
    ),
    "a static node address inside the DHCP pool is rejected",
)
check(
    not validate_model(
        mutate(**{f"vlans.{servers}.lb_pool": {"start": "10.100.20.150", "end": "10.100.20.250"}})
    ),
    "an LB-IPAM pool overlapping the DHCP pool is rejected",
)
check(
    not validate_model(mutate(**{f"vlans.{servers}.gateways.external": "10.100.20.30"})),
    "a gateway address outside the LB-IPAM pool is rejected",
)
check(
    not validate_model(mutate(**{"public_ingress.0.gateway": "internal"})),
    "forwarding the internet to the internal gateway is rejected",
)
check(
    not validate_model(mutate(**{"split_dns.0.gateway": "nonexistent"})),
    "a public name answered inside by a gateway that does not exist is rejected",
)
check(
    not validate_model(mutate(**{"split_dns.0.name": "auth.example"})),
    "a public name answered inside that is not one label is rejected",
)
check(
    not validate_model(mutate(**{"infra_hosts.pve.ip": "10.100.20.41"})),
    "a named host in the wrong VLAN is rejected",
)
check(
    not validate_model(mutate(**{"policy.0.to": "nonexistent"})),
    "a policy rule naming a VLAN that does not exist is rejected",
)
check(
    not validate_model(mutate(**{"policy.0.from": "clients"})),
    "a policy rule sourced from a trusted tier is rejected",
)
check(
    not validate_model(mutate(**{f"ports.{trunk}.pvid": 40})),
    "a trunk whose PVID is not in its permit list is rejected",
)
IDRAC = {"name": "GigabitEthernet1/0/1", "description": "R640 iDRAC", "type": "access", "vlan": 10}
with_idrac = copy.deepcopy(MODEL)
with_idrac["ports"].append(dict(IDRAC))
check(validate_model(with_idrac), "a named port inside a group, in the group's VLAN, is accepted")
with_idrac["ports"][-1]["vlan"] = 40
check(
    not validate_model(with_idrac),
    "a named port that contradicts its port group's VLAN is rejected",
)
check(
    not validate_model(mutate(**{"port_groups.1.first": 5})),
    "overlapping port groups are rejected",
)
check(
    not validate_model(mutate(**{"port_groups.3.vlan": 70})),
    "a port group in a VLAN that does not exist is rejected",
)
check(
    not validate_model(mutate(**{"default_gateway": "10.100.99.9"})),
    "a default gateway that is not the router is rejected",
)

# --- internal HTTPS -----------------------------------------------------------

semaphore = next(i for i, s in enumerate(MODEL["https"]["services"]) if s["name"] == "semaphore")
check(
    not validate_model(mutate(**{"https.proxy_address": "10.100.10.250"})),
    "a proxy address inside a VLAN is rejected",
)
check(
    not validate_model(mutate(**{"https.proxy_address": "10.100.98.1"})),
    "a proxy address inside the VPN subnet is rejected",
)
check(
    not validate_model(mutate(**{f"https.services.{semaphore}.proxy.host": "nonexistent"})),
    "a proxied service pointing at an unknown host is rejected",
)
check(
    not validate_model(mutate(**{f"https.services.{semaphore}.direct": "runner"})),
    "a service that is both proxied and direct is rejected",
)
check(
    not validate_model(mutate(**{f"https.services.{semaphore}.name": "router"})),
    "two services with the same name are rejected",
)
nas = next(i for i, s in enumerate(MODEL["https"]["services"]) if s["name"] == "nas")
check("deploy" not in MODEL["https"]["services"][nas] and validate_model(copy.deepcopy(MODEL)),
      "a direct entry without deploy (a name only) is accepted")
check(
    not validate_model(mutate(**{f"https.services.{nas}.direct": "nonexistent"})),
    "a name-only entry pointing at an unknown host is rejected",
)
check(
    not validate_model(mutate(**{"https.services.0.deploy": "scp"})),
    "an unknown deploy method is rejected",
)
check(
    not validate_model(mutate(**{"router_access.0.from": "clients"})),
    "router_access for a trusted tier is rejected",
)
check(
    not validate_model(mutate(**{"router_access.0.allow.0.port": 0})),
    "router_access with a TCP/UDP entry and no port is rejected",
)

# --- rendering --------------------------------------------------------------

config = render.render(render.load_context({"comware_safety_net": False}))
check(config == GOLDEN.read_text(), "rendering matches tests/golden/5130.cfg")

# The four permits the cluster genuinely needs (plan 4.5), and the deny that
# makes them meaningful.
for needed in [
    "rule 10 permit tcp destination 10.100.10.41 0 destination-port eq 8006",
    "rule 20 permit udp destination 10.100.10.10 0 destination-port eq dns",
    "rule 40 permit tcp destination 10.100.10.10 0 destination-port eq 8081",
    "rule 50 permit tcp destination 10.100.10.41 0 destination-port eq 9221",
    "rule 60 permit tcp destination 10.100.10.40 0 destination-port eq 443",
    "rule 70 permit tcp destination 10.100.10.0 0.0.0.255 established",
    "rule 80 deny ip destination 10.100.10.0 0.0.0.255",
    "rule 1000 permit ip",
]:
    check(f" {needed}" in config, f"ACL contains: {needed}")

check(
    " rule 5 permit udp destination-port eq bootps" in config,
    "every relayed VLAN's ACL permits DHCP (plan 4.5 note 1)",
)
check(
    "packet-filter" not in config.split("interface Vlan-interface99")[1].split("#")[0],
    "the transit interface carries no packet-filter",
)
check(
    "acl advanced 3010" not in config and "acl advanced 3040" not in config,
    "trusted tiers render no ACL at all",
)
check(
    "port trunk permit vlan 10 20 50" in config,
    "VLAN 50 is pre-permitted on the trunk, so enabling IoT needs no port change",
)
check(
    "interface GigabitEthernet1/0/30\n description iot\n port access vlan 50\n" in config,
    "port groups render one access block per port",
)
check(
    "interface GigabitEthernet1/0/44\n" not in config,
    "ports outside every group stay unconfigured, in the quarantine VLAN",
)
named = render.render(
    render.load_context({"comware_safety_net": False, "ports": MODEL["ports"] + [IDRAC]})
)
check(
    named.count("interface GigabitEthernet1/0/1\n") == 1
    and "interface GigabitEthernet1/0/1\n description R640 iDRAC\n" in named,
    "a named port inside a group is rendered once, with its own description",
)
check(" password " not in config, "no password is rendered: password-control keeps them off the config")
check("vlan 60\n name guest\n" in config, "reserved VLANs exist at layer 2")
check("Vlan-interface60" not in config, "reserved VLANs get no SVI")
check("scheduler schedule" not in config, "the safety net is not in the steady-state config")
check(
    "scheduler schedule SAFETY-NET"
    in render.render(render.load_context({"comware_safety_net": True})),
    "the safety net is rendered when apply.yml asks for it",
)
check(config.isascii(), "the rendered config is pure ASCII")

# --- drift ------------------------------------------------------------------

check(not comware.has_drift(comware.drift(config, config)), "identical configs show no drift")

hand_edited = config.replace(
    " rule 80 deny ip destination 10.100.10.0 0.0.0.255",
    " rule 80 permit ip destination 10.100.10.0 0.0.0.255",
)
report = comware.drift(hand_edited, config)
check(
    any("rule 80 deny" in line for _, line in report["missing_lines"]),
    "a rule changed by hand on the device is reported as drift",
)
check(
    comware.has_drift(comware.drift(config.replace("acl advanced 3020", "acl advanced 3021"), config)),
    "a missing ACL is reported as drift",
)
check(
    not comware.has_drift(
        comware.drift(config + "\n#\nsflow agent ip 10.100.10.2\n#\n", config)
    ),
    "configuration this repo does not manage is not drift by default",
)
check(
    comware.has_drift(
        comware.drift(config + "\n#\nsflow agent ip 10.100.10.2\n#\n", config, strict=True)
    ),
    "--strict reports unmanaged configuration too",
)

# A real device prints several global settings in one `#` section, and in its
# own order. Each is its own setting, not the body of the line above it.
device_globals = config.replace(
    " ssh server enable\n scp server enable\n",
    " scp server enable\n sftp server enable\n ssh server enable\n",
)
check(
    not comware.has_drift(comware.drift(device_globals, config)),
    "global settings grouped differently on the device are not drift",
)
check(
    comware.parse(" lldp global enable\n dhcp enable\n#\n")
    == {"lldp global enable": [], "dhcp enable": []},
    "consecutive global settings parse as separate blocks",
)
check(
    comware.peer_key_lines(
        "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBBGcPPzaqzZCIbSBNhekikyWGBMqE5ncUDJyY2VANSq2Cdt17pNq+E/uC5nBgn2XbWkms/+bq5csp0aWB2fo9b8= x"
    )
    == [
        "3059301306072A8648CE3D020106082A8648CE3D03010703420004119C3CFCDAAB364221B4",
        "813617A48A4C9618132A1399DC503272636540352AB609DB75EE936AF84FEE0B99C1827D97",
        "6D6926B3FF9BAB972CA746960767E8F5BF",
    ],
    "an OpenSSH nistp256 key converts to the hex the switch prints for its peer key",
)
check(
    not comware.has_drift(comware.drift(config.replace("\n", "\r\r\n"), config)),
    "device output over ssh (lines ending \\r\\r\\n) parses like the rendered file",
)

with_defaults = config.replace(
    "interface GigabitEthernet1/0/48\n",
    "interface GigabitEthernet1/0/48\n port link-mode bridge\n",
)
check(
    comware.has_drift(comware.drift(with_defaults, config)),
    "an unexpected line inside a managed block is drift",
)
check(
    not comware.has_drift(
        comware.drift(with_defaults, config, ignore=[r"^port link-mode bridge$"])
    ),
    "a device default listed in comware_drift_ignore is not drift",
)

# --- applying ---------------------------------------------------------------

armed = render.render(render.load_context({"comware_safety_net": True}))
script = comware.merge_script(armed)
lines = script.splitlines()
check(lines[0] == "system-view" and lines[-1] == "quit", "the merge script enters and leaves system view")
check("#" not in lines, "the merge script holds no `#` lines")
check(
    lines[lines.index("interface Vlan-interface20") - 1] == "system-view",
    "every block in the merge script starts from system view",
)
check(
    comware.cli_errors("vlan 20\n % Unrecognized command found at '^' position.\n")
    == ["% Unrecognized command found at '^' position."],
    "a line Comware rejects is caught, even though it never says Error",
)
check(
    comware.cli_errors("%Nov 29 14:00:00:000 2026 sw-core SHELL/5/SHELL_LOGIN: admin logged in\n") == [],
    "a log message is not mistaken for a rejected line",
)

# Merge sends only what differs, so an apply onto a converged switch types
# nothing, and a changed ACL sends that ACL and nothing else.
check(
    comware.merge_script(config, config).strip() == "quit",
    "merging onto a switch that already matches sends no configuration",
)
drifted = config.replace(" rule 80 deny ip", " rule 80 permit ip")
partial = comware.merge_script(config, drifted)
check(
    "acl advanced 3020" in partial and "interface Vlan-interface10" not in partial,
    "merging sends only the blocks that differ",
)
trunk_less = config.replace(" port link-type trunk\n", "")
check(
    "undo port trunk permit vlan 1" in comware.merge_script(config, trunk_less),
    "a block that is sent keeps its undo lines",
)

# --- helpers ----------------------------------------------------------------

check(netutil.wildcard("10.100.20.0/24") == "0.0.0.255", "wildcard masks are inverse masks")
check(netutil.netmask("10.100.99.0/30") == "255.255.255.252", "the transit /30 renders correctly")

print()
if failures:
    print(f"{len(failures)} check(s) failed:")
    for failure in failures:
        print(f"  - {failure}")
    raise SystemExit(1)
print("all checks passed")
