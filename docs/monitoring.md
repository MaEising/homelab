# Monitoring

Metrics, logs and alerts for the whole homelab on one VM (`monitoring`, VM 103, VLAN 20). Alerts go to Telegram.

## Architecture

```
               scrape (pull, every 30 s)                         push
pve, VMs ──── node_exporter :9100 ◄──┐                 ┌── Alloy (journal) ── pve, VMs
OPNsense ──── os-node_exporter :9100 ◄┤                 │
access point ─ node-exporter-lua :9100◄┤  monitoring VM  ├── syslog :1514 ──── OPNsense (firewall, Suricata)
Proxmox API ── pve exporter ◄─────────┤  Prometheus     │
NAS ────────── SNMPv3 (snmp exporter)◄┤  Loki ◄─────────┘
URLs, ICMP, DNS ── blackbox exporter ◄┘  Grafana :3000
                                        Alertmanager ──► Telegram bot
```

| Component | Role |
|---|---|
| Prometheus | metrics and alert rules (`files/monitoring/prometheus/rules.yml`), 30 days |
| Alertmanager | groups alerts, sends them to Telegram |
| Loki | logs, 30 days; log alert rules (`files/monitoring/loki/rules/`) |
| Alloy | journal of every host and syslog of network devices into Loki |
| Grafana | dashboards (Node Exporter Full, Proxmox, Blackbox) and log search |
| blackbox exporter | availability from inside: HTTPS, ICMP, DNS |
| pve exporter | Proxmox API with a read-only token (`PVEAuditor`) |
| snmp exporter | NAS over SNMPv3 |
| `pve-backup-metrics` | age of the newest backup per VM and of the host configuration archive |

All services run as Docker Compose with host networking. Only Grafana (3000), Loki push (3100) and syslog (1514) listen on the network; 3100 and 1514 accept only known sources (nftables), node_exporter only the monitoring VM.

## Alerts

- Availability: scrape target down, probe failed, certificate expires within 14 days.
- Resources: disk below 15 % free, memory below 10 %, Proxmox storage above 85 %, reboot pending for a day.
- Backups: VM without backup job, newest backup older than 30 h, host configuration archive older than 30 h, backup storage offline.
- Security (logs): more than 10 failed SSH logins in 10 minutes on a host, any Suricata alert.

## Configuration as code

| What | Where |
|---|---|
| VM | `infra/proxmox/monitoring.tf` |
| Stack | `ansible/monitoring.yml`, `ansible/templates/monitoring/`, `ansible/files/monitoring/` |
| Agents | `ansible/monitoring-agents.yml` (hosts in `monitoring_agents`) |
| Targets, images, Bitwarden item names | `ansible/group_vars/all/monitoring.yml` |
| Secrets | Bitwarden; the playbook creates the generated ones and the Proxmox token |

## Setup

1. Telegram: in @BotFather `/newbot`, then send the new bot any message. Bitwarden item `Telegram homelab-alerts`: username = your chat ID, password = bot token.
2. jukebox, `infra/proxmox`: create the VM and note its address.
   ```bash
   ./pve-tofu.sh apply
   ```
   Set it as `ansible_host` of `monitoring` in `ansible/inventory.ini`.
3. OPNsense:
   - Alias `monitoring` = the VM address.
   - DIENSTE, source `monitoring`: TCP 8006 and 9100 to pve; TCP 9100 to the access point; TCP 443 and 9100 to This Firewall; TCP 9100 to `quizdon_backend`; ICMP to MGMT net.
   - SANDBOX, above the private-network block: TCP 3100 from `quizdon_backend` to `monitoring`.
   - MGMT: TCP 3100 from pve to `monitoring`.
   - System → Firmware → Plugins: `os-node_exporter`; Services → Node Exporter: enable, listen on DIENSTE.
   - System → Settings → Logging → Remote: target `monitoring`, UDP 1514, RFC 5424, applications `filter` and `suricata`.
   - Services → Intrusion Detection: enabled, IPS mode off, interfaces WAN and SANDBOX, syslog alerts on; Download: ET open rule sets, download and update daily.
4. NAS (DSM): Control Panel → Terminal & SNMP → SNMP: SNMPv1/v2c off, SNMPv3 on with user and password from Bitwarden item `NAS snmp monitoring` (created in step 6; auth SHA, privacy AES, same password).
5. Access point (OpenWrt):
   ```bash
   opkg update && opkg install prometheus-node-exporter-lua
   uci set prometheus-node-exporter-lua.main.listen_interface='lan' && uci commit && service prometheus-node-exporter-lua restart
   ```
6. jukebox, `ansible/`, with `BW_SESSION` exported:
   ```bash
   ansible-playbook monitoring.yml && ansible-playbook monitoring-agents.yml
   ```
   The first playbook ends with the list of targets that are down.
7. Test alert (monitoring VM):
   ```bash
   cd /opt/monitoring && sudo docker compose exec alertmanager amtool alert add HomelabTest severity=info --alertmanager.url=http://127.0.0.1:9093
   ```
   Telegram receives the alert within a minute.

Grafana: `http://<monitoring>:3000`, user `admin`, password from Bitwarden item `Grafana admin`.

## Operation

```bash
cd /opt/monitoring && sudo docker compose ps          # monitoring VM: service state
sudo docker compose logs --tail 50 <service>
```

- Change targets, rules or images in the repository, then rerun `ansible-playbook monitoring.yml`. It validates every configuration before restarting.
- New host: add it to an inventory group under `monitoring_agents`, rerun both playbooks.
- Image updates: raise the versions in `ansible/group_vars/all/monitoring.yml`, rerun.
