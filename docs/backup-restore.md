# Backup restore and disaster recovery

Architecture: [backup.md](backup.md). All commands on pve as root unless a host is named.

VM IDs: 100 hermes-ops, 101 ops-runner, 102 quizdon-backend. All in pool `iac`.

## Check backups

```bash
pvesm list nas-backup
ls -l /mnt/pve/nas-backup/host/ | tail -n 3
systemctl status pve-host-config-backup.service --no-pager | head -n 5
pvesh get /nodes/pve/tasks --typefilter vzdump --limit 5 --output-format json-pretty | grep -E '"(starttime|status)"'
```
- One file per VM and day; newest from last night.
- `status` must be `OK`.

## Back up now

```bash
vzdump <vmid> --storage nas-backup --mode snapshot --compress zstd
```
All VMs: `--all` instead of `<vmid>`.

## Restore a VM in place

Use when a VM is broken. Replaces the VM with the backup; data since the backup is lost.

1. Pick the backup:
   ```bash
   pvesm list nas-backup --vmid <vmid>
   ```
2. Restore (stops and overwrites VM `<vmid>`):
   ```bash
   f=<volid from step 1>
   qm stop <vmid>; qmrestore "$f" <vmid> --force 1 --storage local-lvm --pool iac && qm start <vmid>
   ```
3. jukebox, `infra/proxmox`: `./pve-tofu.sh plan` → `No changes`.

VM 101 (ops-runner): restoring it also rolls back the OpenTofu state to the backup time. Before step 2, run on the runner `sudo systemctl stop ops-runner-deploy.timer`; after step 3, `sudo systemctl start ops-runner-deploy.timer`.

## Restore single files

1. Restore as VM 999 without starting it:
   ```bash
   f=<volid>
   qmrestore "$f" 999 --storage local-lvm --unique 1
   ```
2. Mount its disk read-only:
   ```bash
   lvchange -ay pve/vm-999-disk-0; dev=$(losetup -fP --show --read-only /dev/pve/vm-999-disk-0); mkdir -p /mnt/restore && mount -o ro "${dev}p1" /mnt/restore
   ```
3. Copy what you need from `/mnt/restore`.
4. Clean up:
   ```bash
   umount /mnt/restore && losetup -d "$dev" && qm destroy 999 --purge
   ```

OpenTofu state only: dumps are in VM 101 under `/var/backups/tofu-state/` (step 2 path: `/mnt/restore/var/backups/tofu-state/`).

## Restore test

Monthly. Restores the newest backup of VM 102 as VM 999 without network.

```bash
f=$(pvesm list nas-backup --vmid 102 | awk 'NR>1{print $1}' | sort | tail -n1)
qmrestore "$f" 999 --storage local-lvm --unique 1 && qm set 999 --name restore-test --onboot 0 --net0 "$(qm config 999 | sed -n 's/^net0: //p'),link_down=1"
qm start 999 && sleep 90 && qm status 999 --verbose | grep -E '^(status|uptime)'
```
- Proxmox UI → VM 999 → Console: login prompt visible.
- Clean up: `qm stop 999 && qm destroy 999 --purge`

## Backups deleted or encrypted on the NAS

1. DSM → Snapshot Replication → Snapshots → `pve-backup` → pick a snapshot from before the damage.
2. Restore to this snapshot (or browse it and copy single `.vma.zst` files back to `dump/`).
3. pve: `pvesm list nas-backup` shows the files again.

## pve lost (disk or host)

1. Install Proxmox VE 9: hostname `pve`, IP `10.10.10.10/24`, gateway `10.10.10.1`, storage `local-lvm`.
2. Root SSH and the backup storage: [backup.md § Setup](backup.md#setup) steps 3 and 4 (the OPNsense rule and the NAS are unchanged).
3. Unpack the newest host configuration:
   ```bash
   f=$(ls /mnt/pve/nas-backup/host/pve-host-*.tar.gz | sort | tail -n1); mkdir -p /root/restore && tar -xzf "$f" -C /root/restore
   ```
4. Network (from the local console; check NIC names first with `ip -br link`):
   ```bash
   diff /etc/network/interfaces /root/restore/etc/network/interfaces
   cp /root/restore/etc/network/interfaces /etc/network/interfaces && ifreload -a
   ```
5. Users, roles, ACLs and pools:
   ```bash
   cp /root/restore/etc/pve/user.cfg /etc/pve/user.cfg
   ```
6. Restore all VMs, ops-runner first:
   ```bash
   for id in 101 100 102; do
     f=$(pvesm list nas-backup --vmid $id | awk 'NR>1{print $1}' | sort | tail -n1)
     qmrestore "$f" $id --storage local-lvm --pool iac && qm start $id
   done
   ```
7. Tokens (secrets are not in the archive): list with `pveum user token list ops-runner@pve` and `pveum user token list opentofu@pve`; for each, `pveum user token remove <user> <name>`, then re-create it and its ACLs: [ops-runner.md](ops-runner.md) steps 2, 5 and 10 for `ops-runner@pve`; for `opentofu@pve`, the ACL lines for its token in `/root/restore/etc/pve/user.cfg`, secret into its Bitwarden item; for `monitoring@pve`, remove the token and its Bitwarden item, then rerun `ansible-playbook monitoring.yml`.
8. Debian cloud image to `local:import/debian-13-generic-amd64.qcow2` (needed for new VMs only).
9. Check: runner `sudo systemctl start ops-runner-check.service` all OK; jukebox `./pve-tofu.sh plan` → `No changes`.

Other files from the archive (`datacenter.cfg`, `sdn/`, `qemu-server/*.conf`): compare with `diff -r /root/restore/etc/pve /etc/pve` and copy what is missing.

## NAS lost

VMs keep running; all backups are gone.

1. New NAS or new volume: [backup.md § Setup](backup.md#setup) step 1, same IP `10.10.20.30`.
2. jukebox: `ansible-playbook pve-backup.yml -e pve_backup_update_password=true`.
3. pve: back up now (`vzdump --all ...` above).
