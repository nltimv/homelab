---
name: network-change
description: Change the homelab network - publish an internal web UI on nltimv.net, open a path between VLANs, assign a switch port, add a host address or VLAN, forward a port from the internet. Use for anything in stage0-network or network.yml.
---

# Network changes

`stage0-network/group_vars/all/network.yml` is the only place addresses, VLANs and
policy are written. Everything else renders from it or is checked against it, and
its comments explain each section. Read those, and `stage0-network/README.md`,
before editing.

**Claude prepares; the person applies.** A mistake here can cut off the switch,
the Proxmox host and the iDRAC at once. Never run `task stage0:apply*`, or
`task stage1:host` with `CONFIRM=network`, unless the person asks for that run,
and never from the `runner` container. Merging changes nothing on the devices:
Flux does not manage this stage.

## What to edit

| Change | In `network.yml` | Then |
|---|---|---|
| Web UI of a host **outside the cluster** on `<name>.nltimv.net` | `https.services`, with `proxy: { host, port }`; the host in `infra_hosts` | `task stage0:apply:router` |
| A name only | `https.services`, with `direct:` and no `deploy` | `task stage0:apply:router` |
| Let the cluster or nas reach something in mgmt | `policy`, an `except` with host, protocol, port and a comment that says why | `task stage0:apply:switch`; if the host is `pve`, also `task stage1:host TAGS=network CONFIRM=network` |
| Let the servers VLAN reach a service on the router | `router_access` | `task stage0:apply:router` |
| Open a port from the internet | `public_ingress`. Only to the external Gateway, only from Cloudflare | `task stage0:apply:router` |
| A switch port | Plug into a port of the right `port_groups` block: no change needed. Otherwise `ports` | `task stage0:apply:switch` |
| An address for a new host | `infra_hosts`, outside every pool | whatever makes that host |
| A cluster node | `allocations`, and a node in `stage2-cluster/talconfig.yaml` | `stage2-cluster` in Semaphore |
| A Gateway address or the load balancer pool | `gateways`, `lb_pool` | Change stage 3 too: `task stage3:validate` names the files |
| A new VLAN | `vlans`, and take it out of `reserved_vlans`; `policy`, `internet_egress`, and the trunk's `permit` if VMs need it | `task stage0:apply`; `task stage1:host TAGS=network CONFIRM=network` if the trunk changed |

An app **in** the cluster needs none of this: its HTTPRoute makes the name and the
certificate (skill `flux-app`).

WireGuard peers are in the vault, not here: see the stage 0 README and the
`manage-secrets` skill.

## Rules to keep

- Open the narrowest path: one host, one port. `servers` stays unable to reach
  `mgmt` and `clients` in general.
- The switch's ACLs are stateless. TCP replies pass; a UDP service that clients use
  needs its port in `allow_reply_udp_ports`.
- Never put a filter on VLAN 99.
- **Taking a line out does not always take it off the device.** The switch, in its
  default `merge` mode, only adds and updates. On the router, port forwards and
  WireGuard peers stay. Say what the person has to remove by hand, and where.

## Check

```sh
task stage0:validate      # needs Ansible; tools/validate.py does the same without
task stage0:diff          # what changes in the switch's config
task stage0:golden        # only if that diff is what you meant
task stage0:test
task stage1:validate      # the other stages read this file as well
task stage2:validate
task stage3:validate
```

Show the person the switch config's diff in the PR. When only the router is
affected there is none.

A new kind of rule needs a check in `tools/validate.py` and a test in
`tests/test_stage0.py`.

## Hand over

Give the exact commands in order, and what to expect:

1. `task stage0:verify` first. If it already reports drift, sort that out before
   adding to it.
2. For the switch: the USB-serial adapter within reach. `apply` shows the
   difference and waits for Enter. If contact is lost, the switch reboots to its
   old config within ten minutes.
3. The apply from the table.
4. `task stage0:verify` again, and one test of the thing itself, such as opening
   the page or connecting to the port.
