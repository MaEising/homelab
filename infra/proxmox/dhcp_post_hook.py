#!/usr/bin/env python3
"""Reserve one OpenTofu VM NIC's IPv4 address in OPNsense Dnsmasq."""

import argparse
import base64
from contextlib import contextmanager
import fcntl
from ipaddress import IPv4Address, IPv4Interface, IPv4Network, ip_address
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import (HTTPSHandler, HTTPRedirectHandler, ProxyHandler,
                            Request, build_opener)


class HookError(Exception):
    pass


MAC = re.compile(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', re.I | re.ASCII)
SEARCH = {'leases': '/leases/search', 'hosts': '/settings/search_host',
          'ranges': '/settings/search_range'}
MAX_BODY = 16 * 1024 * 1024
ROOT = Path(__file__).resolve().parent


def mac_address(value):
    if not isinstance(value, str) or not MAC.fullmatch(value):
        raise HookError('Invalid MAC in state or Dnsmasq response')
    return value.lower()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Router:
    def __init__(self):
        url = os.environ.get('OPNSENSE_BASE_URL')
        if url is None:
            with (ROOT / 'config/homelab.json').open() as config:
                url = json.load(config)['opnsense']['base_url']
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            raise HookError('OPNsense base URL must be a plain HTTPS origin')
        key = os.environ.get('OPNSENSE_API_KEY')
        secret = os.environ.get('OPNSENSE_API_SECRET')
        if not key or not secret or ':' in key:
            raise HookError('Set OPNSENSE_API_KEY and OPNSENSE_API_SECRET securely')
        self.auth = 'Basic ' + base64.b64encode(f'{key}:{secret}'.encode()).decode('ascii')
        self.origin = url.rstrip('/') + '/api'
        self.client = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(
            context=ssl.create_default_context(cafile=os.environ.get('OPNSENSE_CA_FILE'))))

    def request(self, path, body=None, namespace='dnsmasq'):
        data = None if body is None else json.dumps(body).encode()
        req = Request(f'{self.origin}/{namespace}{path}', data=data, headers={
            'Authorization': self.auth, 'Accept': 'application/json',
            'Content-Type': 'application/json',
        })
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
            raise HookError(f'Dnsmasq API failed or returned invalid data: {path.split("?")[0]}') from None

    def search(self, section):
        # Leases uses a fixed GET default; fail closed if any search truncates.
        suffix = '' if section == 'leases' else '?current=1&rowCount=-1'
        return self.complete_rows(self.request(SEARCH[section] + suffix), section)

    @staticmethod
    def complete_rows(result, section):
        rows = result.get('rows')
        if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
                or type(result.get('total')) is not int or len(rows) != result['total']
                or result.get('rowCount') != len(rows) or result.get('current') != 1):
            raise HookError(f'Incomplete or ambiguous Dnsmasq search: {section}')
        return rows

    def interface(self, vlan, net):
        result = self.request('/overview/interfaces_info', namespace='interfaces')
        return resolve_interface(self.complete_rows(result, 'interfaces'), vlan, net)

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


def resolve_interface(rows, vlan, net):
    matches = []
    for row in rows:
        identifier = row.get('identifier')
        if not identifier or row.get('enabled') is not True:
            continue
        addresses = [IPv4Interface(entry['ipaddr']) for entry in row.get('ipv4', [])]
        if any(addr.network == net for addr in addresses):
            matches.append((identifier, str(row.get('vlan_tag')), {addr.ip for addr in addresses if addr.ip in net}))
    if len(matches) != 1 or matches[0][1] != str(vlan):
        raise HookError('Target CIDR does not identify a unique enabled OPNsense interface on the VM VLAN')
    return matches[0][0], matches[0][2]


def read_nic(address, vm_id, index):
    # Use state JSON in memory only. Do not refresh or print any state values.
    env = {k: v for k, v in os.environ.items() if not k.startswith(('OPNSENSE_', 'TF_LOG', 'TF_CLI_ARGS'))}
    result = subprocess.run(['tofu', 'show', '-json'], cwd=ROOT, env=env,
                            capture_output=True, check=True, timeout=25)
    state = json.loads(result.stdout)
    if state['format_version'].split('.')[0] != '1':
        raise HookError('Unsupported OpenTofu state format')
    matches = [r for r in state['values']['root_module']['resources']
               if r['address'] == address and r['mode'] == 'managed'
               and r['type'] == 'proxmox_virtual_environment_vm']
    if len(matches) != 1 or matches[0]['values']['vm_id'] != vm_id:
        raise HookError('Requested VM resource and VM ID do not match OpenTofu state')
    nic = matches[0]['values']['network_device'][index]
    vlan = nic['vlan_id']
    if not nic['enabled'] or nic['disconnected'] or type(vlan) is not int or not 1 <= vlan <= 4094:
        raise HookError('Requested NIC must be connected and have an explicit VLAN')
    return mac_address(nic['mac_address']), vlan


@contextmanager
def vlan_lock(vlan):
    # One operator account/host owns DHCP writes; independent working copies share this lock.
    folder = Path.home() / '.local/state/homelab-dhcp'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder / f'vlan-{vlan}.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HookError('Another DHCP hook holds the VLAN lock; run the hook separately later') from None
        yield
    finally:
        os.close(fd)


def read_leases(api, net, interface):
    leases = []
    now = time.time()
    for row in api.search('leases'):
        addr = ip_address(row['address'])
        if addr in net:
            expire = row['expire']
            if type(expire) is not int or expire < 0:
                raise HookError('Invalid Dnsmasq lease expiry')
            if expire == 0 or expire > now:
                if row['if_name'] != interface:
                    raise HookError('Active lease in the target CIDR has an unexpected interface')
                client = row['client_id']
                if not isinstance(client, str):
                    raise HookError('Invalid Dnsmasq lease client ID')
                leases.append((addr, mac_address(row['hwaddr']), row['if_name'], client.lower()))
    return leases


def read_hosts(api, net):
    hosts = []
    for row in api.search('hosts'):
        ips = {ip_address(ip.strip()) for ip in row['ip'].split(',') if ip.strip()}
        scoped = {ip for ip in ips if ip in net}
        if ips and not scoped:
            continue
        # Keep MAC-only rules too: an ignore or client-ID rule can shadow a new reservation.
        macs = {mac_address(m.strip()) for m in row['hwaddr'].split(',') if m.strip()}
        client = row['client_id'].lower()
        ignore = row['ignore']
        if ignore not in ('0', '1'):
            raise HookError('Invalid Dnsmasq host ignore flag')
        hosts.append((scoped, macs, client, ignore))
    return hosts


def select_pool(api, net, addr, interface):
    if not interface or not isinstance(interface, str):
        raise HookError('Dnsmasq did not identify the lease interface')
    pools = []
    for row in api.search('ranges'):
        start = ip_address(row['start_addr'])
        if not isinstance(start, IPv4Address) or row['interface'] not in ('', interface):
            continue
        if 'static' in row['mode'].split(','):
            continue
        if not row['end_addr']:
            if start in net:
                raise HookError('Dnsmasq returned an IPv4 range with no end')
            continue
        end = IPv4Address(row['end_addr'])
        if start <= addr <= end:
            if not net.network_address < start <= end < net.broadcast_address:
                raise HookError('Dnsmasq pool crosses the requested network boundary')
            pools.append((start, end))
    if len(pools) != 1:
        raise HookError('Could not identify one Dnsmasq pool for the current lease')
    return pools[0]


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
        raise HookError('Multiple reservations for the requested NIC')
    ip = next(iter(owned[0]))
    if (any(ip in ips and mac not in macs for ips, macs, _, _ in hosts)
            or any(addr == ip and owner != mac for addr, owner, _, _ in leases)):
        raise HookError('Existing reservation has a conflicting owner; not changing it')
    return ip


def choice(api, net, mac, interface, router_ips, final_check=False):
    leases = read_leases(api, net, interface)
    ours = {(ip, interface, client) for ip, owner, interface, client in leases if owner == mac}
    if len(ours) > 1:
        raise HookError('Multiple current leases match the requested NIC')
    current, _, client_id = next(iter(ours), (None, '', ''))
    if current in router_ips:
        raise HookError('Current lease matches an address on the router interface')
    hosts = read_hosts(api, net)
    existing = reservation(hosts, leases, mac, client_id)
    if existing is not None or current is None:
        return current, existing, None
    pool = select_pool(api, net, current, interface)
    if final_check:
        # Read reservations last before a possible write.
        hosts = read_hosts(api, net)
        if (existing := reservation(hosts, leases, mac, client_id)) is not None:
            return current, existing, None
    blocked = {ip for ip, owner, _, _ in leases if owner != mac}
    blocked.update(router_ips)
    blocked.update(ip for ips, _, _, _ in hosts for ip in ips)
    if current not in blocked:
        return current, None, current
    start, end = pool
    for number in range(int(start), int(end) + 1):
        if (candidate := IPv4Address(number)) not in blocked:
            return current, None, candidate
    raise HookError('Dnsmasq pool is full')


def reserve(api, mac, net, dry_run, interface, router_ips):
    api.require_running()
    current = existing = candidate = None
    for attempt in range(5):
        current, existing, candidate = choice(api, net, mac, interface, router_ips)
        if current is not None:
            break
        if attempt != 4:
            time.sleep(2)
    if existing is None and candidate is None:
        raise HookError('No current lease for the requested NIC after waiting')
    if existing is not None:
        print(f'Current IP: {current or "not observed"}; reserved IP: {existing} (unchanged)')
        return
    if dry_run:
        print(f'Current IP: {current}; proposed reservation: {candidate} (dry run)')
        return

    # Re-read pool, leases and reservations under the VLAN lock before any write.
    api.require_running()
    current, existing, candidate = choice(api, net, mac, interface, router_ips, final_check=True)
    if existing is not None:
        print(f'Current IP: {current or "not observed"}; reserved IP: {existing} (unchanged)')
        return
    if candidate is None:
        raise HookError('The current lease disappeared during the final check')
    api.add(mac, candidate)
    # A DHCP client can race the save. Do not activate if the new entry conflicts.
    api.require_running()
    saved_hosts = read_hosts(api, net)
    latest = read_leases(api, net, interface)
    own_lease = {(ip, client) for ip, owner, _, client in latest if owner == mac}
    if len(own_lease) != 1 or next(iter(own_lease))[0] != current:
        raise HookError('Current lease changed after save; not activating')
    client_id = next(iter(own_lease))[1]
    if reservation(saved_hosts, latest, mac, client_id) != candidate:
        raise HookError('Saved reservation was not confirmed by Dnsmasq readback; not activating')
    api.require_running()
    api.activate()
    api.require_running()
    leases = read_leases(api, net, interface)
    actual = reservation(read_hosts(api, net), leases, mac, client_id)
    if actual != candidate:
        raise HookError('Reservation was not confirmed by Dnsmasq readback')
    current_ips = {ip for ip, owner, _, _ in leases if owner == mac}
    current_report = ', '.join(map(str, sorted(current_ips))) or 'not observed'
    print(f'Current IP: {current_report}; reserved IP: {actual}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--resource', required=True, help='Root-module Proxmox VM resource address')
    parser.add_argument('--vm-id', required=True, type=int)
    parser.add_argument('--nic', required=True, type=int, help='Zero-based network_device index')
    parser.add_argument('--network', required=True, type=IPv4Network, help='Target IPv4 CIDR')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if args.nic < 0 or args.vm_id < 100:
        parser.error('NIC index must be nonnegative and VM ID at least 100')
    try:
        mac, vlan = read_nic(args.resource, args.vm_id, args.nic)
        with vlan_lock(vlan):
            api = Router()
            interface, router_ips = api.interface(vlan, args.network)
            reserve(api, mac, args.network, args.dry_run, interface, router_ips)
    except HookError as err:
        print(f'DHCP hook: {err}', file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, IndexError, ValueError, subprocess.SubprocessError):
        print('DHCP hook: could not read state, configuration, or a valid API response', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
