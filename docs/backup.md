# Backups

Every VM on pve is backed up nightly at 02:30 to the SMB share `pve-backup` on the Synology NAS (`10.10.20.30`, VLAN 20), as Proxmox storage `nas-backup`. The job covers all VMs, including new ones. The OpenTofu state is included through the ops-runner VM (its database and the local `tofu-state-backup` dumps).

## Space limits

- Proxmox keeps 7 daily and 4 weekly backups per VM and deletes older ones after each successful run.
- The share has no recycle bin, so deleted backups free their space.
- Immutable Btrfs snapshots (daily 04:00, 7 days) keep deleted or overwritten backups for 7 more days; a compromised pve cannot remove them.
- The shared folder quota is the hard limit. When it is reached the backup fails; existing backups and the rest of the NAS are untouched.

## Setup

1. NAS (DSM), once:
   - Storage Manager: the volume is Btrfs.
   - Control Panel → File Services → SMB: enable; Advanced: maximum SMB3, minimum SMB2 and Large MTU or higher, transport encryption **Force**.
   - Bitwarden: item `NAS pve-backup`, username `pve-backup`, generated password.
   - Control Panel → Shared Folder → Create `pve-backup`: hide in My Network Places, recycle bin **off**, quota 200 GB.
   - Control Panel → User → Create `pve-backup` with the password from Bitwarden: Read/Write on `pve-backup`, **No access** on every other shared folder, application permission only for SMB.
   - Snapshot Replication → Snapshots → `pve-backup` → Settings: daily at 04:00, keep 7 days, immutable snapshots 7 days.
2. OPNsense: alias `nas` = `10.10.20.30`; MGMT rule pass TCP from `10.10.10.10` to `nas` port 445.
3. jukebox: root SSH to pve with the key only (the web UI and its console keep the root password):
   ```bash
   ssh-copy-id -i ~/.ssh/id_ed25519_proxmox.pub root@10.10.10.10
   ssh -i ~/.ssh/id_ed25519_proxmox -o IdentitiesOnly=yes -o PasswordAuthentication=no root@10.10.10.10 pveversion
   ```
   Then on pve, keeping the session open until a new key login works:
   ```bash
   printf 'PermitRootLogin prohibit-password\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n' > /etc/ssh/sshd_config.d/10-homelab.conf
   sshd -t && systemctl reload ssh
   ```
4. jukebox, from `ansible/` with an exported `BW_SESSION`:
   ```bash
   ansible-playbook pve-backup.yml
   ```
5. pve: first backup and restore test (restores the newest backup of VM 102 as VM 999 without network, then removes it):
   ```bash
   vzdump --all --storage nas-backup --mode snapshot --compress zstd --notes-template '{{guestname}}'
   f=$(pvesm list nas-backup --vmid 102 | awk 'NR>1{print $1}' | sort | tail -n1)
   qmrestore "$f" 999 --storage local-lvm --unique 1 && qm set 999 --name restore-test --onboot 0 --net0 "$(qm config 999 | sed -n 's/^net0: //p'),link_down=1"
   qm start 999 && sleep 90 && qm status 999 --verbose | grep -E '^(status|uptime)'
   qm stop 999 && qm destroy 999 --purge
   pvesm list nas-backup
   ```
   Open the console of VM 999 in the Proxmox UI before the stop to see the login prompt.

## Changing the NAS password

Change it in DSM and in Bitwarden, then: `ansible-playbook pve-backup.yml -e pve_backup_update_password=true`.

## Restore

Proxmox UI → Storage `nas-backup` → Backups → select → Restore. For a VM that OpenTofu manages, restore to its own VM ID so the state still matches.
