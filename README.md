# homelab

Automation for my homelab

GitOps automation for a single-server Proxmox VE homelab, in four stages, each
of which can rebuild the one above it:

0. **[Network](stage0-network/)** — VLANs, inter-VLAN routing and ACLs, DHCP/resolver, the router↔switch boundary. Ansible, run by hand from a workstation, never reconciled
1. **[Bootstrap](stage1-bootstrap/)** — Proxmox host config, internal DNS, secrets root, job-runner UI, NAS. Ansible, run from a workstation
2. **Cluster lifecycle** — Kubernetes cluster creation, upgrades and maintenance
3. **Platform & apps** — ingress, certificates, storage, monitoring, PostgreSQL, applications

The full design, with the reasoning behind every choice, is in
[docs/PLAN.md](docs/PLAN.md).

## How the stages depend on each other

Each stage runs on top of the one below it and is applied by something that
does not depend on the stage it is changing. That is what lets a lower stage
rebuild everything above it.

```mermaid
flowchart BT
    S0["<b>Stage 0 — Network</b><br/>HPE 5130 + OPNsense<br/><i>Ansible, by hand, from the workstation</i>"]
    S1["<b>Stage 1 — Bootstrap</b><br/>Proxmox host, netcore, runner, nas LXCs<br/><i>Ansible, from the workstation</i>"]
    S2["<b>Stage 2 — Cluster lifecycle</b><br/>Talos VMs, etcd, Cilium<br/><i>OpenTofu + talhelper + talosctl, as Semaphore jobs on the runner</i>"]
    S3["<b>Stage 3 — Platform & apps</b><br/>Gateways, storage, monitoring, CloudNativePG, Nextcloud<br/><i>Flux, continuously reconciled</i>"]

    S0 --> S1 --> S2 --> S3

    WS(["Workstation"]) -. applies .-> S0
    WS -. applies .-> S1
    RUN(["runner LXC"]) -. applies .-> S2
    FLUX(["Flux in the cluster"]) -. reconciles .-> S3
```

| Stage | Applied by | Triggered |
|---|---|---|
| 0 Network | Ansible on the workstation | by hand |
| 1 Bootstrap | Ansible on the workstation | by hand |
| 2 Cluster | Semaphore jobs on the `runner` LXC | on demand or on a schedule |
| 3 Platform | Flux in the workload cluster | continuously |

Stage 0 is the only stage nothing above it can repair, which is why it is never
reconciled automatically and never runs from the `runner` LXC: the runner sits
behind the switch it would be reconfiguring.

## Network layout

Two boxes carry the network. **OPNsense** owns the internet edge: NAT, the
stateful north-south firewall, DHCP, the resolver and WireGuard. The **HPE
5130** is a layer-3 switch that routes between VLANs in hardware, so traffic
between the server and the PC stays at 10 Gb even across VLANs. The router
sits alone in a `/30` transit VLAN and is in no user subnet.

```mermaid
flowchart TB
    ISP(("ISP"))

    subgraph EDGE["Internet edge"]
        OPN["<b>OPNsense</b><br/>10.100.99.1<br/>NAT · north-south firewall<br/>Kea DHCP · Unbound · WireGuard"]
    end

    subgraph CORE["Core switch"]
        SW["<b>HPE 5130 EI</b><br/>SVIs: .10.2 · .20.2 · .40.2 · .99.2<br/>inter-VLAN routing + ACLs<br/>DHCP relay → 10.100.99.1"]
    end

    subgraph R640["Dell R640"]
        PVE["<b>Proxmox VE</b> 10.100.10.41<br/>vmbr0, VLAN-aware"]
        IDRAC["iDRAC<br/>10.100.10.40"]
    end

    LR["<b>Living-room switch</b><br/>unmanaged<br/>PC · laptops · TV · APs"]
    VPN["WireGuard peers<br/>10.100.98.0/24"]

    ISP --- OPN
    VPN -. "UDP 51820 via<br/>ddns.nltimv.com" .-> OPN
    OPN ---|"1 GbE access, VLAN 99<br/>10.100.99.0/30"| SW
    SW ===|"Ten-Gig 1/0/50 trunk<br/>PVID 10, tagged 20, 50"| PVE
    SW ===|"Ten-Gig 1/0/49 access<br/>VLAN 40"| LR
    SW ---|"1 GbE access, VLAN 10"| IDRAC
```

The switch has a single static default route, `0.0.0.0/0 → 10.100.99.1`.
OPNsense has a static route back, `10.100.0.0/16 → 10.100.99.2`, and a manual
outbound NAT rule for the whole `/16`.

### VLANs and addresses

VLAN ID equals the third octet, out of the `10.100.0.0/16` supernet.

| VLAN | Name | Subnet | Gateway | Holds |
|---|---|---|---|---|
| 1 | quarantine | — | *none* | Every port not assigned below. No SVI, no route |
| 10 | mgmt | `10.100.10.0/24` | `.10.2` | Switch `.2`, `netcore` `.10`, `runner` `.11`, iDRAC `.40`, Proxmox `.41` |
| 20 | servers | `10.100.20.0/24` | `.20.2` | Talos VIP `.10`, control plane `.11–.13`, workers `.21–.23`, `nas` `.30`, DHCP `.100–.199`, LB VIPs `.200–.250` |
| 40 | clients | `10.100.40.0/24` | `.40.2` | Everything behind the living-room switch, DHCP `.50–.250` |
| 50 | iot | — | *none* | Layer 2 only, not routed |
| 60 | guest | — | *none* | Layer 2 only, not routed |
| 98 | vpn | `10.100.98.0/24` | OPNsense | WireGuard tunnel, lives entirely on OPNsense |
| 99 | transit | `10.100.99.0/30` | — | OPNsense `.1` ↔ switch `.2`. No hosts |

Every 1 GbE port has a fixed VLAN, so a new device only needs the right block
of ports:

| Ports | VLAN | |
|---|---|---|
| `GigabitEthernet1/0/1–8` | 10 | mgmt |
| `GigabitEthernet1/0/9–16` | 20 | servers |
| `GigabitEthernet1/0/17–24` | 40 | clients |
| `GigabitEthernet1/0/25–32` | 50 | iot |
| `GigabitEthernet1/0/33–40` | 60 | guest |
| `GigabitEthernet1/0/41–46` | 1 | free |
| `GigabitEthernet1/0/47–48` | 99 | transit |
| `Ten-GigabitEthernet1/0/49` | 40 | living-room switch |
| `Ten-GigabitEthernet1/0/50` | trunk | R640 Proxmox |

### What runs where on the R640

The R640 uplink is the only trunk in the network. The Proxmox host and its
LXCs use the untagged PVID (VLAN 10); VMs and the `nas` LXC choose VLAN 20 as a
NIC tag, so nothing inside a guest knows VLANs exist.

```mermaid
flowchart LR
    SW["HPE 5130<br/>Ten-Gig 1/0/50"]

    subgraph HOST["Proxmox VE host · vmbr0"]
        direction TB
        subgraph V10["VLAN 10 · mgmt · untagged"]
            PVEH["PVE host<br/>.10.41"]
            NETCORE["netcore LXC<br/>.10.10<br/>PowerDNS"]
            RUNNER["runner LXC<br/>.10.11<br/>Semaphore"]
        end
        subgraph V20["VLAN 20 · servers · tag 20"]
            NAS["nas LXC<br/>.20.30<br/>SMB + NFS"]
            subgraph K8S["Talos cluster"]
                CP["control plane ×3<br/>.20.11–.13<br/>VIP .20.10"]
                WK["workers ×3<br/>.20.21–.23"]
                LB["Gateway VIPs<br/>.20.200–.250"]
            end
        end
    end

    SW === HOST
```

## How the components interact

### East-west policy: the trust tiers

Traffic between VLANs never reaches OPNsense. The switch filters it with
stateless ACLs applied inbound on each VLAN interface, and a trust order keeps
that to one ACL:

```mermaid
flowchart TB
    subgraph TRUSTED["Trusted tier: may initiate to anything, no ACL"]
        direction LR
        MGMT["mgmt<br/>VLAN 10"]
        CLIENTS["clients<br/>VLAN 40"]
        VPNT["vpn<br/>10.100.98.0/24"]
    end
    SERVERS["servers<br/>VLAN 20<br/>ACL 3020 inbound"]
    NET(("Internet<br/>via OPNsense"))

    TRUSTED -- "permit" --> SERVERS
    SERVERS -- "deny, except the<br/>service ports below" --x MGMT
    SERVERS -- "deny, except TCP<br/>replies" --x CLIENTS
    TRUSTED --> NET
    SERVERS --> NET
```

The only ACL is on VLAN 20. It permits DHCP relay, TCP replies to connections
clients opened, and these paths up into mgmt, then denies the rest of mgmt
and clients and permits everything else:

| From VLAN 20 to | Port | Used by |
|---|---|---|
| Proxmox `10.100.10.41` | tcp 8006 | Proxmox CSI |
| Proxmox `10.100.10.41` | tcp 9221 | PVE exporter scrape |
| `netcore` `10.100.10.10` | udp/tcp 53 | PowerDNS |
| `netcore` `10.100.10.10` | tcp 8081 | PowerDNS API for `external-dns` |
| iDRAC `10.100.10.40` | tcp 443 | Redfish scrape |

Internet egress is filtered on OPNsense, statefully, per source VLAN.

### DHCP and DNS

DHCP and name resolution stay on OPNsense, the most always-on box in the
house. The switch relays DHCP from each `dhcp: true` VLAN, and Kea picks the
subnet from the relay address. Unbound resolves for every client and forwards
only `internal.nltimv.net` to PowerDNS on `netcore`, which `external-dns`
writes into.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client (VLAN 40)
    participant SW as HPE 5130
    participant OPN as OPNsense (Kea + Unbound)
    participant NC as netcore (PowerDNS)
    participant CF as Internet DNS

    C->>SW: DHCPDISCOVER (broadcast)
    SW->>OPN: relayed, giaddr 10.100.40.2
    OPN-->>SW: offer from the 10.100.40.0/24 subnet
    SW-->>C: offer, gateway 10.100.40.2, DNS OPNsense

    C->>OPN: resolve app.internal.nltimv.net
    OPN->>NC: forwarded, internal zone only
    NC-->>OPN: 10.100.20.201 (internal Gateway)
    OPN-->>C: answer

    C->>OPN: resolve example.org
    OPN->>CF: recursive lookup
    CF-->>OPN: answer
    OPN-->>C: answer
```

If the Proxmox host is down, only the internal zone stops resolving, and every
name in it points at Gateways that are down too. Internet DNS and household
DHCP keep working.

### Ingress into the cluster

The cluster has two Gateways, both Cilium LB-IPAM addresses out of VLAN 20.

```mermaid
flowchart LR
    PUB(("Internet user")) --> CFP["Cloudflare proxy<br/>Origin CA cert"]
    CFP --> OPN["OPNsense<br/>port forward"]
    OPN --> EXT["External Gateway<br/>10.100.20.200"]

    LAN(("LAN or WireGuard user")) --> INT["Internal Gateway<br/>10.100.20.201<br/>Let's Encrypt cert"]

    EXT --> APPS["Apps in the cluster"]
    INT --> APPS

    EDNS["external-dns"] -. "proxied records" .-> CFP
    EDNS -. "internal records" .-> NC["netcore PowerDNS"]
```

### Storage and backup

```mermaid
flowchart LR
    subgraph POOLS["ZFS on the Proxmox host"]
        SSD["ssdpool<br/>VM disks, hot volumes"]
        HDD["hddpool<br/>NAS, bulk volumes, PBS"]
    end

    PG["Postgres, metrics"] -- "Proxmox CSI<br/>proxmox-ssd" --> SSD
    BULK["Media, Loki chunks"] -- "Proxmox CSI<br/>proxmox-hdd" --> HDD
    NC2["Nextcloud"] -- "static NFS PV, RWX" --> NAS["nas LXC"]
    HOME["Laptops"] -- "SMB" --> NAS
    NAS --> HDD

    HDD -- "PBS sync" --> B2[("Backblaze B2")]
    PG -- "CloudNativePG backups" --> B2
    NAS -- "restic" --> B2
```

## Stage 0: how the network config is produced

`stage0-network/group_vars/all/network.yml` is the only place a VLAN, subnet,
address or policy rule is written. Everything else renders from it, and later
stages read the same file.

```mermaid
flowchart LR
    NY[("network.yml")]

    NY --> VAL["validate.yml<br/>tools/validate.py"]
    NY --> COMWARE["roles/comware<br/>5130.cfg.j2"]
    NY --> OPNR["roles/opnsense<br/>REST API"]
    NY -. "later stages" .-> LATER["Proxmox bridge-vids<br/>talconfig node addresses<br/>CiliumLoadBalancerIPPool"]

    COMWARE --> CFG["rendered 5130.cfg"]
    CFG -- "scp + configuration<br/>replace or merge" --> SW["HPE 5130"]
    CFG --> DRIFT["verify.yml<br/>tools/drift.py"]
    SW -- "running config" --> DRIFT

    OPNR --> OPN["OPNsense<br/>route · NAT · rules · Kea<br/>Unbound · WireGuard · DDNS"]

    CFG --> GOLD["tests/golden/5130.cfg<br/>checked in CI"]
```

How an apply reaches the switch without locking anyone out is in
[stage0-network/README.md](stage0-network/README.md).

## Repository layout

```
homelab/
├── .github/workflows/
│   └── stage0.yml               CI: validate network.yml, render vs golden file, tests
├── docs/
│   └── PLAN.md                  the full design and decision register
├── requirements.txt             Python dependencies for the workstation
└── stage0-network/              Ansible for the switch and the router
    ├── group_vars/all/network.yml   single source of truth for the network
    ├── inventory.yml            the switch and the router
    ├── playbooks/               validate, render, verify (read-only), apply
    ├── roles/comware/           renders and applies the full 5130 config
    ├── roles/opnsense/          route, NAT, rules, Kea, Unbound, WireGuard, DDNS
    ├── filter_plugins/          Jinja filters the template and tools share
    ├── tools/                   validate, render and drift without Ansible
    └── tests/                   hardware-free tests and the golden switch config
```

Secrets live in the private `homelab-secrets` repository, encrypted with SOPS
and age. This repository holds everything else.
