terraform {
  required_version = "~> 1.13"

  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = "0.127.0"
    }
  }

  # The state stays on the runner (secrets_root_tofu_state_dir in stage 1). The
  # jobs pass its path with -backend-config, and the etcd snapshot job copies it
  # along with the snapshots.
  backend "local" {}
}

# Address and token come from the environment: PROXMOX_VE_ENDPOINT and
# PROXMOX_VE_API_TOKEN, which the jobs read from homelab-secrets
# (stage1-bootstrap/pve-api-tokens/tofu.sops.yml). Everything here goes through
# the Proxmox API; nothing needs SSH to the host.
provider "proxmox" {}
