terraform {
  required_version = "~> 1.13.0"

  # Shared state with locking in PostgreSQL on ops-runner.
  # pve-tofu.sh and the runner set PG_CONN_STR.
  backend "pg" {}

  required_providers {
    proxmox = {
      source = "bpg/proxmox"
    }
  }
}
