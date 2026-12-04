# Provision a Proxmox VM

```bash
cd ~/git/homelab/infra/proxmox
cp -i templates/vm.tf.example "new-vm-name.tf"
```

In the copy, replace the three `REQUIRED` values: resource label, guest nae and a free cluster-wide VM ID. Check the VLAN and sizing; uncomment optional blocks only as needed.

Find out next free VM ID (on proxmox execute): `pvesh get /cluster/nextid`
```bash
set +x
BW_SESSION=$(bw unlock --raw) && export BW_SESSION && ./pve-tofu apply
```

If all finished VM Proviosioning via:
`cd ~/git/homelab/infra/proxmox && ./pve-tofu.sh apply`

## Files in `infra/proxmox/`

- `templates/vm.tf.example` — copy source; not an active VM definition.
- `<vm-name>.tf` — one managed VM. Keep this file after provisioning.
- `provider.tf` — shared Proxmox provider configuration.
- `versions.tf` / `.terraform.lock.hcl` — tool and provider constraints / selected provider version.
- `pve-tofu` — script to run OpenTofu with credentials from the unlocked Bitwarden vault.
