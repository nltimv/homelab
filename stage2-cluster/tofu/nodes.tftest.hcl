# `tofu test`: what would be created, against a mock Proxmox.

mock_provider "proxmox" {
  mock_data "proxmox_virtual_environment_nodes" {
    defaults = { names = ["pve"] }
  }
  mock_resource "proxmox_download_file" {
    defaults = { id = "local:import/talos.qcow2" }
  }
}

variables {
  image_url  = "https://factory.talos.dev/image/test/v0.0.0/nocloud-amd64.qcow2"
  image_name = "talos-v0.0.0-test.qcow2"
}

run "nodes" {
  command = plan

  assert {
    condition     = length(proxmox_virtual_environment_vm.node) == length(local.talconfig.nodes)
    error_message = "One VM per node in talconfig.yaml."
  }

  assert {
    condition     = length(distinct([for n in local.nodes : n.vm_id])) == length(local.nodes)
    error_message = "Two nodes share a VM ID."
  }

  assert {
    condition = alltrue([for name, vm in proxmox_virtual_environment_vm.node :
      vm.network_device[0].vlan_id == 20 &&
      vm.initialization[0].ip_config[0].ipv4[0].address == "${local.nodes[name].ip}/24" &&
      vm.initialization[0].ip_config[0].ipv4[0].gateway == "10.100.20.2"
    ])
    error_message = "Every node starts on VLAN 20 at its own address, behind the switch."
  }

  # docs/PLAN.md §2.6: node disks have 240 GB of the SSD tier.
  assert {
    condition     = sum([for vm in proxmox_virtual_environment_vm.node : vm.disk[0].size]) <= 240
    error_message = "Node disks exceed the SSD budget."
  }
}
