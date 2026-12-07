resource "proxmox_virtual_environment_vm" "ops_runner" {
  name          = "ops-runner"
  node_name     = "pve"
  vm_id         = 101
  pool_id       = "iac"
  started       = true
  on_boot       = true
  scsi_hardware = "virtio-scsi-pci"
  boot_order    = ["scsi0"]

  agent {
    enabled = true
    wait_for_ip {
      ipv4 = true
    }
  }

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

output "ops_runner_ipv4" {
  value = [
    for ip in flatten(proxmox_virtual_environment_vm.ops_runner.ipv4_addresses) :
    ip if startswith(ip, "10.10.20.")
  ]
}

