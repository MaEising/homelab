# Acceptance test for ops-runner deploys; removed again after the test.
resource "proxmox_virtual_environment_vm" "runner_test" {
  name          = "runner-test"
  vm_id         = 900
  node_name     = "pve"
  pool_id       = "iac"
  started       = true
  scsi_hardware = "virtio-scsi-pci"
  boot_order    = ["scsi0"]

  operating_system { type = "l26" }
  cpu { cores = 1 }
  memory { dedicated = 1024 }

  disk {
    interface    = "scsi0"
    datastore_id = "local-lvm"
    import_from  = "local:import/debian-13-generic-amd64.qcow2"
    size         = 8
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
      keys     = [trimspace(var.admin_ssh_public_key)]
    }
  }

  serial_device {}
  vga { type = "serial0" }
}
