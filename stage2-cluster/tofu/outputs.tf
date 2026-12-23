output "nodes" {
  description = "Every node with its address and Proxmox VM ID."
  value       = { for name, n in local.nodes : name => { ip = n.ip, vm_id = n.vm_id, role = n.role } }
}
