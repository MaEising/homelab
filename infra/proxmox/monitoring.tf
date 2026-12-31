# Monitoring: Prometheus, Alertmanager, Grafana, Loki and exporters (docs/monitoring.md).
resource "proxmox_virtual_environment_vm" "monitoring" {
  name          = "monitoring"
  vm_id         = 103
  node_name     = "pve"
  pool_id       = "iac"
  started       = true
  on_boot       = true
  scsi_hardware = "virtio-scsi-pci"
  boot_order    = ["scsi0"]

  operating_system { type = "l26" }
  cpu { cores = 2 }
  memory { dedicated = 4096 }

  disk {
    interface    = "scsi0"
    datastore_id = "local-lvm"
    import_from  = "local:import/debian-13-generic-amd64.qcow2"
    size         = 64
  }

  network_device {
    bridge  = "vmbr0"
    model   = "virtio"
    vlan_id = 20 # DIENSTE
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
