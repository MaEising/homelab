# Provision a Proxmox VM

```bash
cd ~/git/homelab/infra/proxmox
cp -i templates/vm.tf.example "new-vm-name.tf"
```

In the copy, replace the three `REQUIRED` values: resource label, guest name, and a free cluster-wide VM ID (`pvesh get /cluster/nextid` on Proxmox). Check the VLAN and sizing; uncomment optional blocks only as needed. The default Debian image does not need a guest agent.

## Optional Dnsmasq reservation after apply

Run all reservation writes for a VLAN from the same operator host and account, using the initialized OpenTofu directory and its existing state. The local VLAN lock does not coordinate manual or remote writers; avoid concurrent edits. Supply `OPNSENSE_API_KEY` and `OPNSENSE_API_SECRET` via a secure environment. Allow read access to Interfaces Overview, Dnsmasq service status, leases, and host/range searches; writes additionally need host creation and reconfigure. Never commit or trace credentials. `OPNSENSE_BASE_URL` overrides `config/homelab.json`; use the certificate's DNS name if the configured IP does not match it. TLS verification stays on; optionally set `OPNSENSE_CA_FILE` to the trusted CA PEM.

From `infra/proxmox`, opt in with the exact resource address, VM ID, zero-based NIC index, and target IPv4 CIDR. The CIDR must identify the matching VLAN interface in OPNsense. Leave `TF_CLI_ARGS` and `TF_CLI_ARGS_apply` unset and review the normal OpenTofu plan before applying, including any changes to existing VMs.

```bash
set +x
BW_SESSION=$(bw unlock --raw) && export BW_SESSION && \
  ./pve-tofu.sh apply --dhcp proxmox_virtual_environment_vm.ops_runner 101 0 10.10.20.0/24
```

The hook preserves an existing matching reservation or uses the current lease, falling back within the same Dnsmasq pool only on a confirmed conflict. It checks again before saving and before activating; the router API does not provide an atomic lease-and-reservation transaction. The current lease may differ from the reservation until the guest renews. Wrapper exit `3` means the VM was provisioned but the reservation was not confirmed. An unconfirmed entry may already be saved: check the router's saved entry, conflicts, and reload status before retrying. Do not rerun apply.

Read-only dry run for VM `101` (needs its existing state and Dnsmasq read access; no apply or router write):

```bash
python3 infra/proxmox/dhcp_post_hook.py --dry-run --resource proxmox_virtual_environment_vm.ops_runner --vm-id 101 --nic 0 --network 10.10.20.0/24
```

Run this last command from the repo root. When ready to retry only the reservation, remove `--dry-run`.

## Files in `infra/proxmox/`

- `templates/vm.tf.example` — copy source; not an active VM definition.
- `<vm-name>.tf` — one managed VM. Keep this file after provisioning.
- `provider.tf` — shared Proxmox provider configuration.
- `versions.tf` / `.terraform.lock.hcl` — tool and provider constraints / selected provider version.
- `pve-tofu.sh` — runs OpenTofu with credentials from the unlocked Bitwarden vault.
