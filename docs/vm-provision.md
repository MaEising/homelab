# Provision a Proxmox VM

All commands run in `~/git/homelab/infra/proxmox`.
The OpenTofu state lives on ops-runner (see `docs/ops-runner.md`); `pve-tofu.sh` reaches it over SSH as `ops_runner.ssh` from `config/homelab.json`.

## One-time setup

```bash
install -m 600 .env.example .env   # then fill in the values
```

`opnsense.base_url` in `config/homelab.json` uses the name from the OPNsense web certificate; jukebox must resolve it and trust that certificate.

## New VM

1. Copy the template and fill in the `REQUIRED` values. Next free VM ID: `pvesh get /cluster/nextid` on Proxmox.
   ```bash
   cp -i templates/vm.tf.example <vm-name>.tf
   ```
2. Open a pull request. After the merge, ops-runner applies it within 5 minutes and reserves the DHCP lease (`journalctl -u ops-runner-deploy.service -u ops-runner-reserve.service` on the runner shows the IPv4 address).

   To apply from jukebox instead, review the plan and confirm with `yes`:
   ```bash
   set +x
   BW_SESSION=$(bw unlock --raw) && export BW_SESSION && ./pve-tofu.sh apply
   ```
   The script reserves the DHCP lease of each new VM in OPNsense under the VM name, removes the reservations of deleted VMs, and prints the IPv4 addresses.

## Exit code 3: reservation not confirmed

The VM exists. Do not rerun apply. Fix the reported error, then run the printed retry command:

```bash
./pve-tofu.sh reserve proxmox_virtual_environment_vm.<label>
```

Add `--dry-run` before the address to see it without writing to OPNsense.

## Files

- `templates/vm.tf.example` — VM template.
- `<vm-name>.tf` — one managed VM.
- `config/homelab.json` — endpoints, ops-runner SSH target, and DHCP range per VLAN.
- `.env.example` — template for `.env` (OPNsense API credentials).
- `pve-tofu.sh` — `plan`, `apply`, `init`, `reserve`: runs OpenTofu against the shared state with the Proxmox token from Bitwarden, then the DHCP reservation.
- `dhcp_post_hook.py` — DHCP reservation in OPNsense Dnsmasq.
- `provider.tf`, `versions.tf`, `.terraform.lock.hcl` — provider configuration and versions.
