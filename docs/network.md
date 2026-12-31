# Network

OPNsense routes and filters between all VLANs. Each VLAN is a zone with default deny towards the others; only the flows below are allowed. The rules themselves live in OPNsense (System → Configuration → Backups), not in this repository.

## Zones

| VLAN | Zone | Purpose | Reaches |
|---|---|---|---|
| 10 | MGMT | Proxmox, OPNsense UI, switch, access point, admin laptop | everything (admin laptop only) |
| 20 | DIENSTE | internal services: ops-runner, hermes-ops, monitoring, NAS | internet; MGMT only on named ports (Proxmox API, monitoring scrapes) |
| 30 | IoT | untrusted devices | internet |
| 40 | Sandbox | internet-facing services (DMZ) | DNS and time from OPNsense, outbound HTTPS and the Cloudflare tunnel; no private networks |

## Principles

- Nothing is forwarded from the WAN. Public services connect out through Cloudflare Tunnel.
- Hosts get their address from a DHCP reservation in OPNsense (Dnsmasq), created by the deploy that creates the VM.
- Cross-zone exceptions name a single source host, destination and port, using OPNsense aliases.
- Monitoring pulls metrics from the zones; only log shipping (Loki) and syslog flow towards the monitoring VM.

## Remote access

Tailscale. The access point is the subnet router; it forwards tailnet traffic to the VLANs, where OPNsense filters it like any other source. Access to MGMT is limited on the access point itself, because that traffic does not pass OPNsense.
