# Provision a Proxmox VM

All commands run in `~/git/homelab/infra/proxmox`.
The OpenTofu state lives on ops-runner (see `docs/ops-runner.md`); `pve-tofu.sh` reaches it over SSH as `ops_runner.ssh` from `config/homelab.json`.

## One-time setup

1. OPNsense: own API user for jukebox with *Interfaces: Overview* and the Dnsmasq privileges; create an API key.
2. Fill in `.env` (set `OPNSENSE_CA_FILE` to the exported web certificate, System → Trust → Certificates → download → Certificate):
   ```bash
   install -m 600 .env.example .env
   ```
3. Resolve the name from the OPNsense web certificate (`opnsense.base_url`):
   ```bash
   grep -qi 'opnsense.internal' /etc/hosts || echo '10.10.10.1 OPNsense.internal' | sudo tee -a /etc/hosts
   ```
4. Check: `./pve-tofu.sh reserve --dry-run proxmox_virtual_environment_vm.ops_runner` prints `10.10.20.170 (unchanged)`.

VLANs outside `ops_runner.auto_vlans` are applied from jukebox with `./pve-tofu.sh apply`. The jukebox token needs `SDN.Use` on `/sdn/zones/localnetwork/vmbr0/<vlan>` for each VLAN it uses.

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
