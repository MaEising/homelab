#!/usr/bin/env bash
# Run from the trusted homelab checkout. Never source this script.
set +x
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
usage() { printf 'Usage: %s plan | apply | init | reserve RESOURCE...\n' "$0" >&2; exit 2; }
mode=${1:-}
(( $# )) && shift
case $mode in
  plan|apply|init) (( $# == 0 )) || usage ;;
  reserve) (( $# > 0 )) || usage ;;
  *) usage ;;
esac
if [[ -n $(compgen -e TF_CLI_ARGS || true) ]]; then
  printf 'Unset all TF_CLI_ARGS* variables first.\n' >&2
  exit 2
fi

# OpenTofu never sees OPNsense credentials; the DHCP hook never sees the Proxmox token.
tofu_run() { env -u OPNSENSE_API_KEY -u OPNSENSE_API_SECRET -u OPNSENSE_CA_FILE tofu "$@"; }
hook() { env -u PROXMOX_VE_API_TOKEN python3 dhcp_post_hook.py "$@"; }

# The shared state lives in PostgreSQL on ops-runner. Forward its socket over SSH;
# the database maps your runner account to the state role.
runner=$(python3 -c 'import json; print(json.load(open("config/homelab.json"))["ops_runner"]["ssh"])')
work=$(mktemp -d)
cleanup() {
  if [[ -S $work/ssh.ctl ]]; then ssh -S "$work/ssh.ctl" -O exit "$runner" 2>/dev/null || true; fi
  rm -rf -- "$work"
}
trap cleanup EXIT
ssh -fN -M -S "$work/ssh.ctl" -i "$HOME/.ssh/id_ed25519_proxmox" -o IdentitiesOnly=yes -o BatchMode=yes -o ExitOnForwardFailure=yes \
  -L "$work/.s.PGSQL.5432:/var/run/postgresql/.s.PGSQL.5432" "$runner"
export PG_CONN_STR="host=$work dbname=tofu_state user=tofu sslmode=disable"

case $mode in
  init) tofu_run init -migrate-state; exit ;;
  reserve) hook "$@"; exit ;;
esac

: "${BW_SESSION:?Unlock Bitwarden and export BW_SESSION first.}"
item='8b839dd6-295f-4f1a-bbd9-044a93c4aca6'
secret=$(bw get password "$item" --nointeraction)
unset BW_SESSION
uuid='^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$'
[[ $secret =~ $uuid ]] || { printf 'Expected the Proxmox token UUID in the item password field.\n' >&2; exit 1; }
printf -v PROXMOX_VE_API_TOKEN '%s@%s!%s=%s' opentofu pve jukebox "$secret"
unset secret
export PROXMOX_VE_API_TOKEN
TF_VAR_admin_ssh_public_key=$(<"${ADMIN_SSH_PUBLIC_KEY_FILE:-$HOME/.ssh/id_ed25519_proxmox.pub}")
export TF_VAR_admin_ssh_public_key
export NO_PROXY=100.111.148.79 no_proxy=100.111.148.79

if [[ $mode == plan ]]; then
  tofu_run plan
  exit
fi

plan="$work/apply.tfplan"
tofu_run plan -out="$plan"
hook --preflight --plan "$plan"
read -r -p 'Apply this plan? Only "yes" is accepted: ' answer
[[ $answer == yes ]] || { printf 'Apply cancelled.\n' >&2; exit 1; }
tofu_run apply "$plan" || {
  status=$?
  printf 'Apply failed; no DHCP reservation made. For VMs it created: ./pve-tofu.sh reserve <address>\n' >&2
  exit "$status"
}
if ! hook --plan "$plan"; then
  printf 'VM provisioned, DHCP reservation not confirmed. Do not rerun apply; retry with ./pve-tofu.sh reserve <address>\n' >&2
  exit 3
fi
