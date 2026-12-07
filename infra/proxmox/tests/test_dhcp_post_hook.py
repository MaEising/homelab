import ipaddress
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import dhcp_post_hook as hook

OWN = '02:00:00:00:00:01'
OTHER = '02:00:00:00:00:02'
NET = ipaddress.IPv4Network('192.0.2.0/24')


def lease(ip='192.0.2.11', mac=OWN):
    return dict(address=ip, hwaddr=mac, expire=0, if_name='opt1', client_id='*')


def host(ip, mac):
    return dict(ip=ip, hwaddr=mac, client_id='', ignore='0')


class Router:
    def __init__(self):
        self.leases = [lease()]
        self.hosts = []
        self.writes = []
        self.error = False
        self.running = True
        self.ranges = [dict(start_addr='192.0.2.10', end_addr='192.0.2.12', interface='opt1', mode='')]

    def search(self, section):
        if self.error:
            raise hook.HookError('API unavailable')
        return {'leases': self.leases, 'hosts': self.hosts, 'ranges': self.ranges}[section][:]

    def add(self, mac, ip):
        self.writes.append(('add', mac, str(ip)))
        self.hosts.append(host(str(ip), mac))

    def activate(self):
        self.writes.append(('activate',))

    def require_running(self):
        if not self.running:
            raise hook.HookError('Service not running')


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.router = Router()

    def reserve(self, dry_run=False):
        return hook.reserve(self.router, OWN, NET, dry_run, 'opt1', {ipaddress.IPv4Address('192.0.2.1')})

    @patch('builtins.print')
    def test_own_lease_and_repeat(self, _):
        self.reserve()
        first = self.router.writes[:]
        self.assertEqual(first, [('add', OWN, '192.0.2.11'), ('activate',)])
        self.reserve()
        self.assertEqual(self.router.writes, first)

    @patch('builtins.print')
    def test_conflict_uses_first_free_same_pool(self, _):
        self.router.hosts.append(host('192.0.2.11', OTHER))
        self.router.leases.append(lease('192.0.2.10', OTHER))
        self.reserve()
        self.assertEqual(self.router.writes[0], ('add', OWN, '192.0.2.12'))

    def test_api_error_never_writes(self):
        self.router.error = True
        with self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [])

    def test_stopped_service_never_writes(self):
        self.router.running = False
        with self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [])

    def test_lease_racing_save_prevents_activation(self):
        self.router.hosts.append(host('192.0.2.11', OTHER))
        add = self.router.add
        def racing_add(mac, ip):
            add(mac, ip)
            self.router.leases.append(lease(str(ip), OTHER))
        with patch.object(self.router, 'add', side_effect=racing_add), self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [('add', OWN, '192.0.2.10')])

    def test_service_stopping_during_save_prevents_activation(self):
        add = self.router.add
        def stop_after_add(mac, ip):
            add(mac, ip)
            self.router.running = False
        with patch.object(self.router, 'add', side_effect=stop_after_add), self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [('add', OWN, '192.0.2.11')])

    def test_client_id_rule_racing_save_prevents_activation(self):
        self.router.leases[0]['client_id'] = '01:02:00:00:00:00:01'
        add = self.router.add
        def racing_add(mac, ip):
            add(mac, ip)
            self.router.hosts.append(dict(host('192.0.2.12', ''), client_id=self.router.leases[0]['client_id']))
        with patch.object(self.router, 'add', side_effect=racing_add), self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [('add', OWN, '192.0.2.11')])

    @patch('builtins.print')
    def test_dry_run_never_writes(self, _):
        self.reserve(dry_run=True)
        self.assertEqual(self.router.writes, [])

    def test_out_of_pool_lease_does_not_trigger_fallback(self):
        self.router.leases = [lease('192.0.2.99')]
        with self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [])

    def test_full_pool_stops(self):
        self.router.hosts = [host(f'192.0.2.{i}', OTHER) for i in (10, 11, 12)]
        with self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [])

    @patch('builtins.print')
    def test_recheck_observes_new_foreign_reservation(self, _):
        read = self.router.search
        def search(section):
            if section == 'hosts':
                self.reads += 1
                if self.reads == 2:
                    self.router.hosts.append(host('192.0.2.11', OTHER))
            return read(section)
        self.reads = 0
        self.router.search = search
        self.reserve()
        self.assertEqual(self.router.writes[0], ('add', OWN, '192.0.2.10'))

    @patch.object(hook.time, 'sleep')
    def test_wait_is_bounded_and_no_lease_means_no_write(self, sleep):
        self.router.leases = [lease('198.51.100.11'), lease(mac=OTHER)]
        with self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(sleep.call_count, 4)
        self.assertEqual(self.router.writes, [])

    def test_write_needs_readback(self):
        with patch.object(self.router, 'add'), self.assertRaisesRegex(hook.HookError, 'readback'):
            self.reserve()


class StateAndWrapperTests(unittest.TestCase):
    def test_router_interface_requires_vlan_and_cidr_to_match(self):
        rows = [dict(identifier='opt1', enabled=True, vlan_tag='20', ipv4=[dict(ipaddr='192.0.2.1/24')])]
        self.assertEqual(hook.resolve_interface(rows, 20, NET), ('opt1', {ipaddress.IPv4Address('192.0.2.1')}))
        with self.assertRaises(hook.HookError):
            hook.resolve_interface(rows, 30, NET)
        with self.assertRaises(hook.HookError):
            hook.resolve_interface(rows * 2, 20, NET)

    @patch.object(hook.subprocess, 'run')
    def test_reads_only_selected_vm_and_nic(self, run):
        resource = 'proxmox_virtual_environment_vm.fixture'
        kind = 'proxmox_virtual_environment_vm'
        def nic(mac):
            return dict(enabled=True, disconnected=False, vlan_id=20, mac_address=mac)
        state = {'format_version': '1.0', 'values': {'root_module': {'resources': [
            dict(address=kind + '.other', mode='managed', type=kind, values={}),
            dict(address=resource, mode='managed', type=kind,
                 values=dict(vm_id=101, network_device=[nic(OTHER), nic(OWN)])),
        ]}}}
        run.return_value.stdout = json.dumps(state)
        self.assertEqual(hook.read_nic(resource, 101, 1), (OWN, 20))
        with self.assertRaises(hook.HookError):
            hook.read_nic(resource, 102, 1)

    @patch.object(hook.Router, 'request', return_value={'current': 1, 'total': 2, 'rowCount': 1, 'rows': [lease()]})
    def test_truncated_search_is_not_accepted(self, _):
        router = hook.Router.__new__(hook.Router)
        with self.assertRaises(hook.HookError):
            router.search('leases')

    def test_wrapper_gates_hook_and_does_not_repeat_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            log = root / 'trace'
            stubs = {
                'bw': "printf '%s\\n' 11111111-1111-1111-1111-111111111111",
                'tofu': 'test -z "${OPNSENSE_API_KEY:-}" || exit 99; echo "$1" >> "$TRACE"; exit "$TOFU_STATUS"',
                'python3': 'test -z "${PROXMOX_VE_API_TOKEN:-}" || exit 98; echo hook >> "$TRACE"; exit "$HOOK_STATUS"',
            }
            for name, body in stubs.items():
                executable = root / name
                executable.write_text('#!/bin/sh\n' + body + '\n')
                executable.chmod(0o700)
            args = ['--dhcp', 'proxmox_virtual_environment_vm.fixture', '101', '0', str(NET)]
            for command, tofu_status, hook_status, status, trace in (
                (['plan'], 0, 0, 0, ['plan']),
                (['plan', *args], 0, 0, 2, []),
                (['apply'], 0, 0, 0, ['apply']),
                (['apply', *args], 7, 0, 7, ['apply']),
                (['apply', *args], 0, 0, 0, ['apply', 'hook']),
                (['apply', *args], 0, 1, 3, ['apply', 'hook']),
            ):
                with self.subTest(command=command, tofu=tofu_status, hook=hook_status):
                    log.write_text('')
                    env = dict(os.environ, PATH=f'{root}:{os.environ["PATH"]}',
                               TRACE=str(log), BW_SESSION='test', OPNSENSE_API_KEY='fixture',
                               TOFU_STATUS=str(tofu_status), HOOK_STATUS=str(hook_status))
                    for var in ('TF_CLI_ARGS', 'TF_CLI_ARGS_apply'):
                        env.pop(var, None)
                    result = subprocess.run(['bash', str(hook.ROOT / 'pve-tofu.sh'), *command],
                                            env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertEqual(log.read_text().splitlines(), trace)
                    if status == 3:
                        self.assertIn('VM provisioned, DHCP reservation not confirmed', result.stderr)
            for var in ('TF_CLI_ARGS', 'TF_CLI_ARGS_apply'):
                log.write_text('')
                result = subprocess.run(['bash', str(hook.ROOT / 'pve-tofu.sh'), 'apply', *args],
                                        env=dict(env, **{var: '-help'}), capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(log.read_text(), '')
