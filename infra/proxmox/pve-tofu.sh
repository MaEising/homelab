#!/usr/bin/env bash
# Run from the trusted homelab checkout. Never source this script.
set +x
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
case ${1:-} in plan|apply) ;; *) printf 'Usage: %s plan|apply\n' "$0" >&2; exit 2;; esac
[[ $# == 1 ]] || { printf 'Extra arguments are not supported.\n' >&2; exit 2; }
if [[ $1 == apply && -n $(compgen -e TF_CLI_ARGS || true) ]]; then
  printf 'Unset all TF_CLI_ARGS* variables before apply.\n' >&2
  exit 2
fi
: "${BW_SESSION:?Unlock Bitwarden and export BW_SESSION first.}"
item='8b839dd6-295f-4f1a-bbd9-044a93c4aca6'
secret=$(bw get password "$item" --nointeraction)
unset BW_SESSION
uuid='^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$'
[[ $secret =~ $uuid ]] || { printf 'Expected the Proxmox token UUID in the item password field.\n' >&2; exit 1; }
printf -v PROXMOX_VE_API_TOKEN '%s@%s!%s=%s' opentofu pve jukebox "$secret"
unset secret
export PROXMOX_VE_API_TOKEN
export TF_VAR_admin_ssh_public_key_path="${TF_VAR_admin_ssh_public_key_path:-$HOME/.ssh/id_ed25519_proxmox.pub}"
export NO_PROXY=100.111.148.79 no_proxy=100.111.148.79

# OpenTofu never sees OPNsense credentials; the DHCP hook never sees the Proxmox token.
tofu_run() { env -u OPNSENSE_API_KEY -u OPNSENSE_API_SECRET -u OPNSENSE_CA_FILE tofu "$@"; }
hook() { env -u PROXMOX_VE_API_TOKEN python3 dhcp_post_hook.py "$@"; }

if [[ $1 == plan ]]; then
  tofu_run plan
  exit
fi

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
plan="$work/apply.tfplan"
tofu_run plan -out="$plan"
hook --preflight --plan "$plan"
read -r -p 'Apply this plan? Only "yes" is accepted: ' answer
[[ $answer == yes ]] || { printf 'Apply cancelled.\n' >&2; exit 1; }
tofu_run apply "$plan" || {
  status=$?
  printf 'Apply failed; no DHCP reservation made. For VMs it created: ./dhcp_post_hook.py <address>\n' >&2
  exit "$status"
}
if ! hook --plan "$plan"; then
  printf 'VM provisioned, DHCP reservation not confirmed. Do not rerun apply; retry with ./dhcp_post_hook.py <address>\n' >&2
  exit 3
fi
