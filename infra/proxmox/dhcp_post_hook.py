#!/usr/bin/env python3
"""Reserve the DHCP leases of Proxmox VMs in OPNsense Dnsmasq and print their IPv4 addresses.

pve-tofu.sh runs this with --plan after every apply. It only handles VMs that the
plan creates or replaces. Pass resource addresses instead to retry a reservation.
ops-runner passes --plan-json and --state-json from its apply instead.
"""

import argparse
import base64
from collections import namedtuple
from contextlib import contextmanager
import fcntl
from ipaddress import IPv4Address, IPv4Interface, ip_address
import json
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import (HTTPSHandler, HTTPRedirectHandler, ProxyHandler,
                            Request, build_opener)


class HookError(Exception):
    pass


ROOT = Path(__file__).resolve().parent
VM_TYPE = 'proxmox_virtual_environment_vm'
ENV_KEYS = ('OPNSENSE_API_KEY', 'OPNSENSE_API_SECRET', 'OPNSENSE_CA_FILE')
MAC = re.compile(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', re.I | re.ASCII)
SEARCH = {'leases': '/leases/search', 'hosts': '/settings/search_host',
          'ranges': '/settings/search_range'}
MAX_BODY = 16 * 1024 * 1024
# A new VM needs time to boot and request a lease; wait at most three minutes.
LEASE_ATTEMPTS = 36
LEASE_INTERVAL = 5

Target = namedtuple('Target', 'address vm_id nic vlan mac')
Scope = namedtuple('Scope', 'net interface router_ips pool')


def mac_address(value):
    if not isinstance(value, str) or not MAC.fullmatch(value):
        raise HookError('Invalid MAC in state or Dnsmasq response')
    return value.lower()


def load_config():
    with (ROOT / 'config/homelab.json').open() as file:
        config = json.load(file)
    vlans = {}
    for tag, entry in config['vlans'].items():
        start, end = (IPv4Address(addr) for addr in entry['dhcp_range'])
        if start > end:
            raise HookError(f'config/homelab.json: invalid DHCP range for VLAN {tag}')
        vlans[int(tag)] = (start, end)
    return config['opnsense']['base_url'], vlans


def load_credentials():
    """Read OPNsense credentials from .env; exported variables take precedence."""
    values = {}
    path = ROOT / '.env'
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise HookError('.env must be a regular file owned by you with mode 600')
        for number, line in enumerate(path.read_text().splitlines(), 1):
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            key, separator, value = line.partition('=')
            if not separator or key.strip() not in ENV_KEYS:
                raise HookError(f'.env line {number}: unsupported entry')
            values[key.strip()] = value.strip()
    values.update({key: os.environ[key] for key in ENV_KEYS if key in os.environ})
    for key in ENV_KEYS[:2]:
        if not values.get(key) or values[key].startswith('replace-with-'):
            raise HookError('Copy .env.example to .env and fill in the OPNsense API credentials')
    if ':' in values['OPNSENSE_API_KEY']:
        raise HookError('Invalid OPNSENSE_API_KEY')
    return values


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Router:
    def __init__(self, url, credentials):
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            raise HookError('OPNsense base URL must be a plain HTTPS origin')
        token = f'{credentials["OPNSENSE_API_KEY"]}:{credentials["OPNSENSE_API_SECRET"]}'
        self.auth = 'Basic ' + base64.b64encode(token.encode()).decode('ascii')
        self.origin = url.rstrip('/') + '/api'
        context = ssl.create_default_context(cafile=credentials.get('OPNSENSE_CA_FILE') or None)
        self.client = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=context))

    def request(self, path, body=None, namespace='dnsmasq'):
        headers = {'Authorization': self.auth, 'Accept': 'application/json'}
        data = None
        if body is not None:
            # Only with a body: OPNsense rejects a GET that announces JSON without one.
            data = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        req = Request(f'{self.origin}/{namespace}{path}', data=data, headers=headers)
        try:
            with self.client.open(req, timeout=5) as response:
                raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise ValueError
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (URLError, OSError, ValueError):
            # Never include bodies, credentials, or raw exception text in output.
            raise HookError(f'OPNsense API failed or returned invalid data: {namespace}{path.split("?")[0]}') from None

    def search(self, section):
        # Leases uses a fixed GET default; fail closed if any search truncates.
        suffix = '' if section == 'leases' else '?current=1&rowCount=-1'
        return complete_rows(self.request(SEARCH[section] + suffix), section)

    def interfaces(self):
        return complete_rows(self.request('/overview/interfaces_info', namespace='interfaces'), 'interfaces')

    def add(self, mac, ip):
        result = self.request('/settings/add_host', {'host': {'hwaddr': mac, 'ip': str(ip)}})
        if result.get('result') != 'saved' or not result.get('uuid'):
            raise HookError('Dnsmasq did not confirm saving the reservation')

    def activate(self):
        if self.request('/service/reconfigure', {}).get('status') != 'ok':
            raise HookError('Dnsmasq did not confirm reconfigure; check for a saved reservation')

    def require_running(self):
        if self.request('/service/status').get('status') != 'running':
            raise HookError('Dnsmasq is not confirmed running')


def complete_rows(result, section):
    rows = result.get('rows')
    if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
            or type(result.get('total')) is not int or len(rows) != result['total']
            or result.get('rowCount') != len(rows) or result.get('current') != 1):
        raise HookError(f'Incomplete or ambiguous OPNsense search: {section}')
    return rows


def resolve_scope(api, vlan, pool):
    """Map a VLAN's configured range to exactly one OPNsense interface and Dnsmasq range."""
    start, end = pool
    matches = {}
    for row in api.interfaces():
        if not row.get('identifier') or row.get('enabled') is not True:
            continue
        for entry in row.get('ipv4') or []:
            iface = IPv4Interface(entry['ipaddr'])
            if start in iface.network and end in iface.network:
                matches[row['identifier']] = (row, iface.network)
    if len(matches) != 1:
        raise HookError(f'VLAN {vlan}: DHCP range does not match exactly one enabled OPNsense interface')
    identifier, (row, net) = next(iter(matches.items()))
    if str(row.get('vlan_tag')) != str(vlan):
        raise HookError(f'VLAN {vlan}: the OPNsense interface for this DHCP range is not tagged {vlan}')
    if not net.network_address < start <= end < net.broadcast_address:
        raise HookError(f'VLAN {vlan}: DHCP range crosses the interface network boundary')
    router_ips = {ip for ip in (IPv4Interface(e['ipaddr']).ip for e in row['ipv4']) if ip in net}
    ranges = [r for r in api.search('ranges')
              if r['start_addr'] == str(start) and r['end_addr'] == str(end)
              and r['interface'] in ('', identifier) and 'static' not in r['mode'].split(',')]
    if len(ranges) != 1:
        raise HookError(f'VLAN {vlan}: Dnsmasq has no unique DHCP range {start}-{end} on {identifier}')
    return Scope(net, identifier, router_ips, pool)


def check_format(data):
    if str(data['format_version']).split('.')[0] != '1':
        raise HookError('Unsupported OpenTofu JSON format')
    return data


def tofu_json(*args):
    # Parse JSON in memory only. Do not refresh or print any state or plan values.
    env = {k: v for k, v in os.environ.items() if not k.startswith(('OPNSENSE_', 'TF_LOG', 'TF_CLI_ARGS'))}
    result = subprocess.run(['tofu', 'show', '-json', *args], cwd=ROOT, env=env,
                            capture_output=True, check=True, timeout=60)
    return check_format(json.loads(result.stdout))


def json_file(path):
    with open(path) as file:
        return check_format(json.load(file))


def planned_vms(plan):
    """Planned values of the VMs that this plan creates or replaces."""
    return {change['address']: change['change']['after']
            for change in plan.get('resource_changes', [])
            if change['mode'] == 'managed' and change['type'] == VM_TYPE
            and 'create' in change['change']['actions']}


def state_vms(state):
    vms = {}
    def walk(module):
        for resource in module.get('resources', []):
            if resource['mode'] == 'managed' and resource['type'] == VM_TYPE:
                vms[resource['address']] = resource['values']
        for child in module.get('child_modules', []):
            walk(child)
    walk(state.get('values', {}).get('root_module', {}))
    return vms


def dhcp_targets(address, values, vlans, with_mac=True):
    """NICs of a started VM whose cloud-init IPv4 configuration is DHCP."""
    if values.get('started') is False:
        return []
    init = values.get('initialization') or [{}]
    ip_config = init[0].get('ip_config') or []
    targets = []
    for index, nic in enumerate(values.get('network_device') or []):
        ipv4 = (ip_config[index].get('ipv4') or [{}])[0] if index < len(ip_config) else {}
        if ipv4.get('address') != 'dhcp':
            continue
        vlan = nic.get('vlan_id')
        if vlan not in vlans:
            raise HookError(f'{address} net{index}: VLAN {vlan} has no DHCP range in config/homelab.json')
        if nic.get('enabled') is False or nic.get('disconnected'):
            raise HookError(f'{address} net{index}: NIC is disabled or disconnected')
        mac = mac_address(nic['mac_address']) if with_mac else None
        targets.append(Target(address, values['vm_id'], index, vlan, mac))
    return targets


@contextmanager
def vlan_lock(vlan):
    # Serializes reservations per VLAN for all checkouts of this operator account.
    folder = Path.home() / '.local/state/homelab-dhcp'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder / f'vlan-{vlan}.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HookError(f'Another reservation for VLAN {vlan} is running') from None
        yield
    finally:
        os.close(fd)


def read_leases(api, scope):
    leases = []
    now = time.time()
    for row in api.search('leases'):
        addr = ip_address(row['address'])
        if addr not in scope.net:
            continue
        expire = row['expire']
        if type(expire) is not int or expire < 0:
            raise HookError('Invalid Dnsmasq lease expiry')
        if expire == 0 or expire > now:
            if row['if_name'] != scope.interface:
                raise HookError('Active lease in the VLAN network has an unexpected interface')
            client = row['client_id']
            if not isinstance(client, str):
                raise HookError('Invalid Dnsmasq lease client ID')
            leases.append((addr, mac_address(row['hwaddr']), client.lower()))
    return leases


def read_hosts(api, scope):
    hosts = []
    for row in api.search('hosts'):
        ips = {ip_address(ip.strip()) for ip in row['ip'].split(',') if ip.strip()}
        scoped = {ip for ip in ips if ip in scope.net}
        if ips and not scoped:
            continue
        # Keep MAC-only rules too: an ignore or client-ID rule can shadow a new reservation.
        macs = {mac_address(m.strip()) for m in row['hwaddr'].split(',') if m.strip()}
        ignore = row['ignore']
        if ignore not in ('0', '1'):
            raise HookError('Invalid Dnsmasq host ignore flag')
        hosts.append((scoped, macs, row['client_id'].lower(), ignore))
    return hosts


def reservation(hosts, leases, mac, client_id):
    owned = []
    for ips, macs, client, ignore in hosts:
        if mac in macs:
            if not ips or ignore == '1' or client not in ('', '*'):
                raise HookError('Existing MAC rule is not an unambiguous IPv4 reservation')
            owned.append(ips)
        elif client_id not in ('', '*') and client == client_id:
            raise HookError('A client-ID reservation already matches the lease')
    if not owned:
        return None
    if len(owned) != 1 or len(owned[0]) != 1:
        raise HookError('Multiple reservations for the NIC')
    ip = next(iter(owned[0]))
    if (any(ip in ips and mac not in macs for ips, macs, _, _ in hosts)
            or any(addr == ip and owner != mac for addr, owner, _ in leases)):
        raise HookError('Existing reservation has a conflicting owner; not changing it')
    return ip


def choice(api, scope, mac, final_check=False):
    leases = read_leases(api, scope)
    ours = {(ip, client) for ip, owner, client in leases if owner == mac}
    if len(ours) > 1:
        raise HookError('Multiple current leases match the NIC')
    current, client_id = next(iter(ours), (None, ''))
    if current in scope.router_ips:
        raise HookError('Current lease matches an address on the router interface')
    hosts = read_hosts(api, scope)
    existing = reservation(hosts, leases, mac, client_id)
    if existing is not None or current is None:
        return current, existing, None
    start, end = scope.pool
    if not start <= current <= end:
        raise HookError(f'Current lease {current} is outside the DHCP range {start}-{end}')
    if final_check:
        # Read reservations last before a possible write.
        hosts = read_hosts(api, scope)
        if (existing := reservation(hosts, leases, mac, client_id)) is not None:
            return current, existing, None
    blocked = {ip for ip, owner, _ in leases if owner != mac}
    blocked.update(scope.router_ips)
    blocked.update(ip for ips, _, _, _ in hosts for ip in ips)
    if current not in blocked:
        return current, None, current
    for number in range(int(start), int(end) + 1):
        if (candidate := IPv4Address(number)) not in blocked:
            return current, None, candidate
    raise HookError(f'DHCP range {start}-{end} is full')


def reserve(api, scope, mac, dry_run):
    """Return (reserved or proposed IP, current lease IP or None, status)."""
    api.require_running()
    current = existing = candidate = None
    for attempt in range(LEASE_ATTEMPTS):
        current, existing, candidate = choice(api, scope, mac)
        if current is not None or existing is not None:
            break
        if attempt != LEASE_ATTEMPTS - 1:
            time.sleep(LEASE_INTERVAL)
    if existing is not None:
        return existing, current, 'unchanged'
    if candidate is None:
        raise HookError('No DHCP lease for the NIC after waiting')
    if dry_run:
        return candidate, current, 'dry run, not reserved'

    # Re-read leases and reservations under the VLAN lock before any write.
    api.require_running()
    current, existing, candidate = choice(api, scope, mac, final_check=True)
    if existing is not None:
        return existing, current, 'unchanged'
    if candidate is None:
        raise HookError('The current lease disappeared during the final check')
    api.add(mac, candidate)
    # A DHCP client can race the save. Do not activate if the new entry conflicts.
    api.require_running()
    saved_hosts = read_hosts(api, scope)
    latest = read_leases(api, scope)
    own_lease = {(ip, client) for ip, owner, client in latest if owner == mac}
    if len(own_lease) != 1 or next(iter(own_lease))[0] != current:
        raise HookError('Current lease changed after save; not activating')
    client_id = next(iter(own_lease))[1]
    if reservation(saved_hosts, latest, mac, client_id) != candidate:
        raise HookError('Saved reservation was not confirmed by Dnsmasq readback; not activating')
    api.require_running()
    api.activate()
    api.require_running()
    leases = read_leases(api, scope)
    if reservation(read_hosts(api, scope), leases, mac, client_id) != candidate:
        raise HookError('Reservation was not confirmed by Dnsmasq readback')
    current_ips = sorted(ip for ip, owner, _ in leases if owner == mac)
    return candidate, current_ips[0] if len(current_ips) == 1 else None, 'reserved'


def report(target, ip, current, status):
    line = f'{target.address} (VM {target.vm_id}, net{target.nic}): {ip} ({status})'
    if current is not None and current != ip:
        line += f'; current lease {current} until the guest renews'
    print(line)


def preflight(plan_file):
    """Fail before apply if a planned VM's reservation could not be made."""
    url, vlans = load_config()
    targets = [t for address, values in sorted(planned_vms(tofu_json(plan_file)).items())
               for t in dhcp_targets(address, values, vlans, with_mac=False)]
    if not targets:
        return
    api = Router(url, load_credentials())
    api.require_running()
    for vlan in sorted({t.vlan for t in targets}):
        resolve_scope(api, vlan, vlans[vlan])


def run(addresses, dry_run, retry_hint, state=None):
    url, vlans = load_config()
    vms = state_vms(state if state is not None else tofu_json())
    missing = [a for a in addresses if a not in vms]
    if missing:
        raise HookError(f'Not a Proxmox VM in OpenTofu state: {", ".join(missing)}')
    targets = []
    for address in addresses:
        found = dhcp_targets(address, vms[address], vlans)
        if not found:
            print(f'{address}: no DHCP NIC on a started VM; nothing to reserve')
        targets += found
    if not targets:
        return 0
    api = Router(url, load_credentials())
    scopes = {}
    failed = []
    for target in targets:
        try:
            with vlan_lock(target.vlan):
                if target.vlan not in scopes:
                    scopes[target.vlan] = resolve_scope(api, target.vlan, vlans[target.vlan])
                report(target, *reserve(api, scopes[target.vlan], target.mac, dry_run))
        except HookError as err:
            print(f'{target.address} (VM {target.vm_id}, net{target.nic}): {err}', file=sys.stderr)
            failed.append(target.address)
    if failed:
        if retry_hint:
            print('Retry the reservation from infra/proxmox: ./pve-tofu.sh reserve '
                  + ' '.join(dict.fromkeys(failed)), file=sys.stderr)
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('addresses', nargs='*', metavar='RESOURCE', help='VM resource address in OpenTofu state')
    parser.add_argument('--plan', help='saved plan file; handle the VMs it creates or replaces')
    parser.add_argument('--preflight', action='store_true', help='with --plan: check before apply, no writes')
    parser.add_argument('--dry-run', action='store_true', help='show the address that would be reserved')
    parser.add_argument('--plan-json', help='plan as `tofu show -json` output (needs --state-json)')
    parser.add_argument('--state-json', help='state as `tofu show -json` output after the apply')
    args = parser.parse_args()
    if args.plan_json or args.state_json:
        if not (args.plan_json and args.state_json) or args.plan or args.addresses or args.preflight:
            parser.error('pass --plan-json and --state-json together, without other modes')
    elif bool(args.plan) == bool(args.addresses) or (args.preflight and not args.plan):
        parser.error('pass either --plan PLAN [--preflight] or one or more resource addresses')
    try:
        if args.plan_json:
            # After a partial apply, only the VMs that exist in state.
            state = json_file(args.state_json)
            addresses = sorted(set(planned_vms(json_file(args.plan_json))) & set(state_vms(state)))
            return run(addresses, args.dry_run, retry_hint=False, state=state)
        if args.preflight:
            preflight(args.plan)
            return 0
        addresses = sorted(planned_vms(tofu_json(args.plan))) if args.plan else list(dict.fromkeys(args.addresses))
        return run(addresses, args.dry_run, retry_hint=True)
    except HookError as err:
        print(f'DHCP hook: {err}', file=sys.stderr)
    except (OSError, KeyError, TypeError, IndexError, ValueError, subprocess.SubprocessError):
        print('DHCP hook: could not read state, configuration, or a valid API response', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
