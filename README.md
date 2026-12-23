# homelab

Automation for my homelab

GitOps automation for a single-server Proxmox VE homelab, in four stages, each
of which can rebuild the one above it:

0. **[Network](stage0-network/)** — VLANs, inter-VLAN routing and ACLs, DHCP/resolver, the router↔switch boundary. Ansible, run by hand from a workstation, never reconciled
1. **[Bootstrap](stage1-bootstrap/)** — Proxmox host config, internal DNS, secrets root, job-runner UI, NAS. Ansible, run from a workstation
2. **[Cluster lifecycle](stage2-cluster/)** — Kubernetes cluster creation, upgrades and maintenance. OpenTofu, talhelper and `talosctl`, run as Semaphore jobs
3. **[Platform & apps](stage3-platform/)** — ingress, certificates, storage, monitoring, PostgreSQL, applications
