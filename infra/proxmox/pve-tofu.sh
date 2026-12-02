#!/usr/bin/env bash
# Run from the trusted homelab checkout. Never source this script.
set +x
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
case ${1:-} in plan|apply) ;; *) printf 'Usage: %s plan|apply\n' "$0" >&2; exit 2;; esac
[[ $# == 1 ]] || { printf 'Extra arguments are not supported.\n' >&2; exit 2; }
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
exec tofu "$1"
