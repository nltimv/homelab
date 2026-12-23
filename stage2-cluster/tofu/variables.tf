variable "image_url" {
  description = "The Talos nocloud disk image (qcow2) new nodes start from. The jobs get it from `talhelper genurl image`."
  type        = string
}

variable "image_name" {
  description = "File name of that image on Proxmox. It names the version and schematic, so a new one never overwrites the old."
  type        = string
}

# A socket of the host has 16 cores (32 threads) and 256 GB, and a node of
# either size fits inside one. Disks are the budget in docs/PLAN.md §2.6.
variable "sizes" {
  description = "VM size per role."
  type = map(object({
    cores     = number
    memory_gb = number
    disk_gb   = number
  }))
  default = {
    control_plane = { cores = 4, memory_gb = 8, disk_gb = 20 }
    worker        = { cores = 12, memory_gb = 64, disk_gb = 60 }
  }
}

variable "image_storage" {
  description = "Proxmox storage the image is downloaded to. Stage 1 allows `import` content on it."
  type        = string
  default     = "local"
}
