# Homelab

Infrastructure as code for my homelab: a segmented network behind OPNsense, Proxmox VMs created by an automation runner on merge, monitoring with log-based security alerts, and tested backups. I use it to practise operations and security engineering.

## Architecture

```mermaid
flowchart LR
  internet((Internet)) --- opnsense[OPNsense<br/>router, firewall, DHCP, DNS, IDS]
  cloudflare((Cloudflare Tunnel)) -.outbound only.- sandbox
  opnsense --- mgmt[VLAN 10 MGMT<br/>Proxmox, switch, access point]
  opnsense --- dienste[VLAN 20 DIENSTE<br/>ops-runner, monitoring, hermes-ops, NAS]
  opnsense --- iot[VLAN 30 IoT]
  opnsense --- sandbox[VLAN 40 Sandbox / DMZ<br/>quizdon-backend]
  tailscale((Tailscale)) -.remote access.- mgmt
```

Topology diagram: [`images/homelab.drawio`](images/homelab.drawio). Zones and traffic policy: [`docs/network.md`](docs/network.md).

## How a change gets deployed

1. A VM is described in OpenTofu (`infra/proxmox/*.tf`) and proposed as a pull request.
2. Merging to `main` is the approval. Every 5 minutes the **ops-runner** plans `main` with its own Proxmox token and a shared, locked state in PostgreSQL.
3. A deploy gate applies plans that only create or change VMs in allowed VLANs, and holds deletions, replacements and anything touching management for manual approval.
4. After the apply, the runner reserves the VM's address in OPNsense under the VM name.
5. Ansible playbooks configure the guests: hardened Debian baseline, Docker services, monitoring agents.

The runner treats repository content as untrusted input: an input policy rejects HCL that could run commands or read local files, and the plan runs in a systemd sandbox without network access except to Proxmox. Details: [`docs/ops-runner.md`](docs/ops-runner.md).

## Building blocks

| Area | Implementation | Docs |
|---|---|---|
| Virtualisation | Proxmox VE 9, VMs from the Debian 13 cloud image | [vm-provision](docs/vm-provision.md) |
| Automation | OpenTofu (bpg/proxmox), Ansible, ops-runner with deploy gate | [ops-runner](docs/ops-runner.md) |
| Network | OPNsense, four VLANs, default deny between zones, Tailscale | [network](docs/network.md) |
| Monitoring | Prometheus, Alertmanager → Telegram, Grafana, Loki, Alloy, Suricata alerts | [monitoring](docs/monitoring.md) |
| Backups | nightly vzdump and host configuration to a Synology NAS, immutable snapshots | [backup](docs/backup.md), [restore](docs/backup-restore.md) |
| Public service | game backend in the DMZ, published only through Cloudflare Tunnel | [quizdon-backend](docs/quizdon-backend.md) |
| Secrets | Bitwarden (Vaultwarden) via `bw`; nothing secret in this repository | |

## Operator agent

Day-to-day changes are prepared by **Freddy**, an AI operator (Hermes agent) on its own VM: it writes code and runbooks, tests what it can reach, and pushes branches. `main` accepts changes only through pull requests; merging and every live step stay with me. Its rules: [`AGENTS.md`](AGENTS.md).

## Repository layout

```
infra/proxmox/   OpenTofu: one file per VM, wrapper pve-tofu.sh, DHCP reservation hook, tests
ansible/         playbooks per host or service, shared tasks, templates, runner programs
docs/            architecture notes and runbooks
images/          topology diagram
```

## Roadmap

- Suricata in IPS mode after tuning the IDS rules
- NetBox as source of truth for devices and addresses
- Lab VLAN with Kali on a Raspberry Pi
- Off-site copy of the backups
