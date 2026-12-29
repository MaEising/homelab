# Network access

Rules configured by hand in OPNsense and on the access point. Keep this file in sync when you change them.

## Sandbox (VLAN 40, OPNsense interface SANDBOX)

Gateway `10.10.40.1`, DHCP `10.10.40.100–200`. Rules, top to bottom:

| Action | Proto | Source | Destination | Port |
|---|---|---|---|---|
| Pass | TCP/UDP | SANDBOX net | This Firewall | 53 |
| Pass | UDP | SANDBOX net | This Firewall | 123 |
| Block | any | SANDBOX net | RFC1918 + `100.64.0.0/10` | any |
| Pass | TCP/UDP | `quizdon_backend` | any | 7844 |
| Pass | TCP | `quizdon_backend` | any | 443 |

Alias `quizdon_backend` = `10.10.40.187`. Nothing is published inbound; quizdon.splitpack.de reaches the VM only through its outbound Cloudflare tunnel.

## Backups

- OPNsense alias `nas` = `10.10.20.30`. MGMT rule: TCP from pve (`10.10.10.10`) to `nas` port 445 (SMB3, encryption forced). See `docs/backup.md`.

## Remote access over Tailscale

- The access point (`10.10.10.3`) is the subnet router and advertises `10.10.10.0/24`, `10.10.20.0/24`, `10.10.40.0/24` (approved in the Tailscale admin console).
- Its firewall forwards Tailscale to `10.10.20.0/24`, `10.10.30.0/24` and `10.10.40.0/24` (rule `ts_services`); OPNsense filters these. Access to MGMT is limited on the access point itself (rule `ts_mgmt`), because that traffic never passes OPNsense.
- OPNsense MGMT rules for Tailscale (`100.64.0.0/10`): to DIENSTE net (any), to `quizdon_backend` TCP 22.

## Guests

- quizdon-backend: time from `10.10.40.1` (`/etc/systemd/timesyncd.conf.d/90-homelab.conf`), apt over HTTPS.
