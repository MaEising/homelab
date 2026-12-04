variable "admin_ssh_public_key_path" {
  description = "Path on the operator laptop to the public SSH key to be deployed."
  type        = string
}

resource "proxmox_virtual_environment_vm" "hermes_ops" {
  name          = "hermes-ops"
  node_name     = "pve"
  vm_id         = 100
  pool_id       = "iac"
  started       = true
  scsi_hardware = "virtio-scsi-pci"
  boot_order    = ["scsi0"]

  operating_system { type = "l26" }
  cpu { cores = 2 }
  memory { dedicated = 4096 }

  disk {
    interface    = "scsi0"
    datastore_id = "local-lvm"
    import_from  = "local:import/debian-13-generic-amd64.qcow2"
    size         = 32
  }

  network_device {
    bridge  = "vmbr0"
    model   = "virtio"
    vlan_id = 20
  }

  initialization {
    datastore_id = "local-lvm"
    ip_config {
      ipv4 { address = "dhcp" }
    }
    user_account {
      username = "matthis"
      keys     = [trimspace(file(pathexpand(var.admin_ssh_public_key_path)))]
    }
  }

  serial_device {}
  vga { type = "serial0" }
}
