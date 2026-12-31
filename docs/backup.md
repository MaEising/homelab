# Backups

Restore and disaster recovery: [backup-restore.md](backup-restore.md).

## Data flow

```
pve (10.10.10.10, MGMT)
  pvescheduler, job homelab-nightly, daily 02:30
  pve-host-config-backup.timer, daily 02:15 -> host/
  vzdump --all, mode snapshot, zstd
  -> /mnt/pve/nas-backup (Proxmox storage nas-backup, CIFS)
  -> SMB 3.11, encrypted (mount option seal), user pve-backup
  -> OPNsense MGMT rule: 10.10.10.10 -> nas (10.10.20.30) TCP 445
NAS (DS220+, 10.10.20.30, DIENSTE)
  share pve-backup on volume1 (Btrfs), VM backups in dump/, host configuration in host/
  Snapshot Replication, daily 04:00, immutable, 7 days
```

## What is backed up

| Item | Where | Covered by |
|---|---|---|
| All VMs (new ones included, `--all`) | `pve-backup/dump/vzdump-qemu-<vmid>-<date>.vma.zst` (+ `.log`, `.notes`) | nightly job |
| pve host configuration: `/etc/pve` (VM configs, users, roles, ACLs, pools, storage, jobs, SDN), `/etc/network/interfaces`, `/etc/hosts`, `/etc/ssh/sshd_config.d` | `pve-backup/host/pve-host-pve-<date>.tar.gz` (30 days) | `pve-host-config-backup.timer` |
| OpenTofu state | inside VM 101: PostgreSQL `tofu_state` and daily dumps `/var/backups/tofu-state/tofu_state-<date>.sql.gz` (30 days) | backup of VM 101 |
| Deleted or overwritten backup files | Btrfs snapshots of `pve-backup` | NAS, 7 days |

Not covered: secrets on pve (every `priv/` directory: token secrets, passwords; `*.key`, `*.pw`), ISO/import images in `local`, OPNsense configuration, NAS configuration, Vaultwarden (own backup), any copy outside the house.

## Backup mode

- `snapshot`: the VM keeps running; QEMU copies the disk while tracking writes.
- Consistency: crash-consistent. VMs with the QEMU guest agent enabled get a filesystem freeze at the start (ops-runner has it).
- Format: full backup per run, no deduplication, zstd-compressed.

## Space limits

| Limit | Value | Effect |
|---|---|---|
| Proxmox retention (`prune-backups`) | `keep-daily=7,keep-weekly=4` per VM | older files deleted after each successful run |
| Recycle bin of the share | off | deleted files free space immediately |
| Snapshot retention | 7 days, immutable | deleted files occupy space 7 more days; nobody can delete them earlier |
| User quota `pve-backup` | 200 GB | backup fails when full; existing files untouched |

## Configuration as code

| What | Where |
|---|---|
| Storage `nas-backup`, job `homelab-nightly`, host configuration timer | `ansible/pve-backup.yml` (host `pve` in `ansible/inventory.ini`) |
| SMB password | Bitwarden item `NAS pve-backup`; on pve in `/etc/pve/priv/storage/nas-backup.pw` |
| Firewall rule | OPNsense ([network.md](network.md)) |
| DSM settings | setup below (manual) |

## Setup

1. NAS (DSM):
   - SMB: max SMB3, min SMB2 and Large MTU, transport encryption mode **Force**.
   - Bitwarden item `NAS pve-backup` (username `pve-backup`, generated password).
   - Shared folder `pve-backup` on volume1: hidden in network places, recycle bin **off**.
   - User `pve-backup`: password from Bitwarden; read/write on `pve-backup`, no access elsewhere; applications: SMB only; user quota 200 GB on `pve-backup`.
   - Snapshot Replication → `pve-backup`: daily 04:00, keep 7 days, immutable 7 days.
2. OPNsense: alias `nas` = `10.10.20.30`; MGMT rule pass TCP, source `10.10.10.10`, destination `nas`, port 445.
3. jukebox: key-only root SSH to pve:
   ```bash
   ssh-copy-id -i ~/.ssh/id_ed25519_proxmox.pub root@10.10.10.10
   ssh -i ~/.ssh/id_ed25519_proxmox -o IdentitiesOnly=yes -o PasswordAuthentication=no root@10.10.10.10 pveversion
   ```
   pve (keep the session open until a new key login works):
   ```bash
   printf 'PermitRootLogin prohibit-password\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n' > /etc/ssh/sshd_config.d/10-homelab.conf
   sshd -t && systemctl reload ssh
   ```
4. jukebox, `ansible/`, with `BW_SESSION` exported:
   ```bash
   ansible-playbook pve-backup.yml
   ```
5. Test a restore: [backup-restore.md § Restore test](backup-restore.md#restore-test).

Password change (DSM and Bitwarden first): `ansible-playbook pve-backup.yml -e pve_backup_update_password=true`.
