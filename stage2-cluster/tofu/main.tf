# The cluster's VMs. Which nodes exist is written in ../talconfig.yaml, the
# network around them in stage 0's network.yml, and the storage name in stage
# 1's storage.yml; this only turns them into Proxmox VMs.

locals {
  talconfig = yamldecode(file("${path.module}/../talconfig.yaml"))
  network   = yamldecode(file("${path.module}/../../stage0-network/group_vars/all/network.yml"))
  storage   = yamldecode(file("${path.module}/../../stage1-bootstrap/group_vars/all/storage.yml"))

  vlan   = one([for v in local.network.vlans : v if v.name == "servers"])
  prefix = split("/", local.vlan.subnet)[1]

  nodes = { for n in local.talconfig.nodes : n.hostname => {
    ip   = n.ipAddress
    role = n.controlPlane ? "control_plane" : "worker"
    # 2000 + the last octet: talos-cp1 at .11 is VM 2011.
    vm_id = 2000 + tonumber(split(".", n.ipAddress)[3])
  } }

  # The estate has one Proxmox host.
  pve_node = one(data.proxmox_virtual_environment_nodes.all.names)
}

data "proxmox_virtual_environment_nodes" "all" {}

resource "proxmox_download_file" "talos" {
  node_name      = local.pve_node
  datastore_id   = var.image_storage
  content_type   = "import"
  file_name      = var.image_name
  url            = var.image_url
  upload_timeout = 1800
  # The name carries the version and schematic. The factory may rebuild the
  # same image with another size; that is no reason to download it again.
  overwrite = false
}

resource "proxmox_virtual_environment_vm" "node" {
  for_each = local.nodes

  name        = each.key
  vm_id       = each.value.vm_id
  node_name   = local.pve_node
  description = "Talos ${replace(each.value.role, "_", " ")}, managed by stage2-cluster/tofu"
  tags        = sort(["stage2", "talos", replace(each.value.role, "_", "-")])

  machine       = "q35"
  scsi_hardware = "virtio-scsi-single"
  on_boot       = true
  # Destroying a node means it is gone already or being replaced: do not wait
  # for a clean shutdown.
  stop_on_destroy = true
  # A change that needs the VM off fails instead of rebooting nodes behind
  # Kubernetes' back. Use the stage2-replace job, one node at a time.
  reboot_after_update = false

  operating_system {
    type = "l26"
  }

  cpu {
    type  = "host"
    cores = var.sizes[each.value.role].cores
    numa  = true
  }

  # `floating` unset: no ballooning, so kubelet sees memory it can rely on.
  memory {
    dedicated = var.sizes[each.value.role].memory_gb * 1024
  }

  disk {
    datastore_id = local.storage.pve_ssd_storage
    import_from  = proxmox_download_file.talos.id
    interface    = "scsi0"
    size         = var.sizes[each.value.role].disk_gb
    discard      = "on"
    ssd          = true
    iothread     = true
  }

  network_device {
    bridge  = "vmbr0"
    vlan_id = local.vlan.id
  }

  # Proxmox's cloud-init drive only tells the unconfigured node its address, so
  # it waits for its machine config where talconfig.yaml says it lives. After
  # that the machine config rules.
  initialization {
    datastore_id = local.storage.pve_ssd_storage
    ip_config {
      ipv4 {
        address = "${each.value.ip}/${local.prefix}"
        gateway = local.vlan.svi
      }
    }
    dns {
      servers = [local.network.infra_hosts.opnsense.ip]
    }
  }

  # The qemu-guest-agent extension only answers once the node is configured, so
  # creating the VM does not wait for it.
  agent {
    enabled = true
    wait_for_ip {
      disabled = true
    }
  }

  serial_device {}

  lifecycle {
    ignore_changes = [
      # The image is only a new node's starting point: Talos upgrades itself in
      # place. Volumes that Proxmox CSI attaches also show up here, and are not
      # ours to remove.
      disk,
      initialization,
    ]
  }
}
