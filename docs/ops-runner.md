# ops-runner

The runner applies `origin/main` with its own credentials: merging to `main` approves the change. Its logic in `ansible/files/ops-runner/` takes effect only when you run `ansible/ops-runner.yml`.

Every 5 minutes `ops-runner-deploy.timer` plans the newest `main` commit once and:

- applies it if it only creates or changes Proxmox VMs with NICs on `vmbr0` in a non-management VLAN without trunks, then reserves the DHCP addresses of new VMs
- holds everything else (delete, replace, other resource types, other networks, the runner's own VM) for `sudo ops-runner-gate approve <commit>`
- does not retry a failed plan, apply, or reservation on its own

The input policy rejects functions that read local files, so commit HCL cannot copy runner secrets into a VM.

Hosts: **jukebox** = your controller, **pve** = Proxmox shell, **runner** = `ssh matthis@10.10.20.170`.

## 0. Reserve the address, then merge (jukebox)

On the current `main`, before pulling this change (`infra/proxmox`):

```bash
./dhcp_post_hook.py proxmox_virtual_environment_vm.ops_runner   # must print 10.10.20.170
```

Merge the PR, then:

```bash
cd ~/git/homelab && git restore infra/proxmox/ops-runner.tf && git pull --ff-only
```

Run all following steps from this `main` checkout.

## 1. Network (OPNsense UI)

1. Unbound host overrides: `pve.schmeisinger.de` → management IP of pve, `OPNsense.internal` → `10.10.10.1`.
2. Firewall rules on DIENSTE, source `10.10.20.170/32`:
   - TCP 8006 to pve
   - TCP 443 to `10.10.10.1` (OPNsense)
   - if outbound traffic is restricted: HTTPS to Debian mirrors, `github.com`, `registry.opentofu.org`, TCP 443 to `ssh.github.com`, NTP to `10.10.20.1`

## 2. Proxmox token (pve)

Proxmox VE 9 (`pveversion`); on 8 replace `VM.GuestAgent.Audit` with `VM.Monitor`.

```bash
pveum user add ops-runner@pve --comment 'ops-runner automation'
pveum role add OpsRunnerPlan --privs 'VM.Audit VM.GuestAgent.Audit Datastore.Audit Pool.Audit Sys.Audit SDN.Audit'
pveum acl modify / --users ops-runner@pve --roles OpsRunnerPlan
pveum user token add ops-runner@pve runner --privsep 1 --output-format json
pveum acl modify / --tokens 'ops-runner@pve!runner' --roles OpsRunnerPlan
```

Keep `value` from the JSON for step 5.

## 3. Bootstrap (jukebox, `ansible/`)

Needs on jukebox:

- pve CA at `/usr/local/share/ca-certificates/pve-root-ca.crt`
- OPNsense web certificate at `~/opnsense-ca.pem`: System → Trust → Certificates → web GUI certificate → download → **Certificate** (not PKCS12, it contains the private key)

```bash
ansible-playbook ops-runner.yml -e opnsense_ca_file=$HOME/opnsense-ca.pem
```

The last task prints the runner's public keys.

## 4. Git read access (GitHub)

Repository → Settings → Deploy keys → add the `github_homelab` key, **without** write access.

## 5. Token on the runner (runner)

```bash
read -rsp 'Token value: ' t && printf 'ops-runner@pve!runner=%s\n' "$t" | sudo install -m 600 /dev/stdin /etc/ops-runner/proxmox-token; unset t
```

## 6. Ansible access (jukebox, `ansible/`)

```bash
ansible-playbook runner-access.yml
```

## 7. Check (runner)

```bash
sudo systemctl start ops-runner-check.service; journalctl -u ops-runner-check.service -n 20 -o cat --no-pager
```

All lines must start with `OK`.

## 8. Move the state (jukebox, `infra/proxmox`)

```bash
ssh -i ~/.ssh/id_ed25519_proxmox -o IdentitiesOnly=yes matthis@10.10.20.170 true   # once: accept SHA256:80r7ivjCzLEky3cLnMvMuvk9XNwxBGiZEo/I2BzI7NQ
eval "$(ssh-agent -s)" && ssh-add ~/.ssh/id_ed25519_proxmox   # pve-tofu.sh uses BatchMode
mkdir -p ~/tofu-state-backup && install -m 600 terraform.tfstate ~/tofu-state-backup/terraform.tfstate.$(date +%F)
./pve-tofu.sh init && mv terraform.tfstate* ~/tofu-state-backup/   # answer "yes" to copy the state
set +x; BW_SESSION=$(bw unlock --raw) && export BW_SESSION && ./pve-tofu.sh plan
```

The plan must show `No changes`.

## 9. Milestone (runner)

```bash
sudo systemctl start ops-runner-plan.service; journalctl -u ops-runner-fetch.service -u ops-runner-plan.service -n 30 -o cat --no-pager
```

Done when the last line is `ops-runner: <commit>: No changes`.

## 10. Protect `main` (GitHub)

Repository → Settings → Rules → new branch ruleset for `main`: require a pull request before merging, block force pushes and deletions, no bypass. Private repositories need a paid plan for this.

## 11. Write access in Proxmox (pve)

```bash
pveum role add OpsRunnerApply --privs 'VM.Allocate VM.Audit VM.Config.CDROM VM.Config.CPU VM.Config.Cloudinit VM.Config.Disk VM.Config.HWType VM.Config.Memory VM.Config.Network VM.Config.Options VM.GuestAgent.Audit VM.PowerMgmt Datastore.AllocateSpace Datastore.Audit SDN.Use'
for p in /pool/iac /storage/local-lvm /sdn/zones/localnetwork/vmbr0/20 /sdn/zones/localnetwork/vmbr0/30; do
  pveum acl modify "$p" --users ops-runner@pve --roles OpsRunnerApply
  pveum acl modify "$p" --tokens 'ops-runner@pve!runner' --roles OpsRunnerApply
done
```

`VM.Allocate` also allows deleting VMs in the pool; the runner's gate holds deletions for approval.

## 12. OPNsense API key for DHCP reservations (OPNsense UI, runner)

1. System → Access → Users → add `ops-runner` (scrambled password) with the privileges *Status: Interfaces* and *Services: Dnsmasq DNS/DHCP*.
2. In the user, create an API key; the browser downloads `key` and `secret`.
3. On the runner:

```bash
read -rp 'Key: ' k && read -rsp 'Secret: ' s && printf '%s:%s\n' "$k" "$s" | sudo install -m 600 /dev/stdin /etc/ops-runner/opnsense-api-key; unset k s; echo
```

Delete the downloaded key file.

## 13. Install the deploy logic (jukebox, `ansible/`, after merging this change)

```bash
git pull --ff-only && ansible-playbook ops-runner.yml -e opnsense_ca_file=$HOME/opnsense-ca.pem -e ops_runner_auto_apply=false
```

On the runner, plan first; deploy by hand only if the plan shows `No changes`:

```bash
sudo systemctl start ops-runner-plan.service; journalctl -u ops-runner-plan.service -n 5 -o cat --no-pager
sudo systemctl start ops-runner-deploy.service; journalctl -u ops-runner-deploy.service -n 5 -o cat --no-pager
```

Expected both times: `ops-runner: <commit>: No changes`.

## 14. Switch on automatic deploys (jukebox, `ansible/`)

```bash
ansible-playbook ops-runner.yml -e opnsense_ca_file=$HOME/opnsense-ca.pem
```

## Operation (runner)

```bash
journalctl -u ops-runner-deploy.service -u ops-runner-reserve.service -n 40 -o cat --no-pager   # what happened
sudo ops-runner-gate approve <commit>   # apply held changes
sudo ops-runner-gate retry <commit>     # after fixing the cause: retry a failed deploy or DHCP reservation
```

- A failed reservation leaves the VM running without a reserved address. Typical causes: OPNsense key, or a VLAN without `dhcp_range` in `config/homelab.json`.
- Moving an existing VM to another VLAN does not move its reservation: `./pve-tofu.sh reserve <resource>` on jukebox.

## Files

- `ansible/ops-runner.yml` — bootstrap: OpenTofu, provider mirror, PostgreSQL state database, runner account, keys, units.
- `ansible/runner-access.yml` — runner's `ansible-runner` account on `runner_managed` hosts.
- `ansible/files/ops-runner/` — runner programs, input policy, deploy gate, systemd units.
- State backups on the runner: `/var/backups/tofu-state/` (daily, 30 days).
