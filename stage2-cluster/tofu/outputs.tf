output "nodes" {
  description = "Every node with its address and Proxmox VM ID."
  value       = { for name, n in local.nodes : name => { ip = n.ip, vm_id = n.vm_id, role = n.role } }
}

output "pve_node" {
  description = "The Proxmox host's own name for itself, which is the zone Proxmox CSI looks for."
  value       = local.pve_node
}
