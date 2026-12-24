import contextlib
import io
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

# Anonymized fixtures: documentation network and locally administered MACs only.
OWN = '02:00:00:00:00:01'
OTHER = '02:00:00:00:00:02'
NET = ipaddress.IPv4Network('192.0.2.0/24')
POOL = (ipaddress.IPv4Address('192.0.2.10'), ipaddress.IPv4Address('192.0.2.12'))
SCOPE = hook.Scope(NET, 'opt1', {ipaddress.IPv4Address('192.0.2.1')}, POOL)
VLANS = {20: POOL}
VM = 'proxmox_virtual_environment_vm.fixture'


def lease(ip='192.0.2.11', mac=OWN):
    return dict(address=ip, hwaddr=mac, expire=0, if_name='opt1', client_id='*')


def host(ip, mac, name='', uuid='00000000-0000-0000-0000-000000000001'):
    return dict(uuid=uuid, ip=ip, hwaddr=mac, client_id='', ignore='0', host=name)


def vm_values(nics=(('dhcp', 20, OWN),), started=True, vm_id=101, name='fixture-vm'):
    return dict(vm_id=vm_id, started=started, name=name,
                network_device=[dict(enabled=True, disconnected=False, vlan_id=vlan, mac_address=mac)
                                for _, vlan, mac in nics],
                initialization=[dict(ip_config=[dict(ipv4=[dict(address=addr)]) for addr, _, _ in nics])])


class Router:
    def __init__(self):
        self.leases = [lease()]
        self.hosts = []
        self.writes = []
        self.error = False
        self.running = True
        self.ranges = [dict(start_addr='192.0.2.10', end_addr='192.0.2.12', interface='opt1', mode='')]
        self.ifaces = [dict(identifier='opt1', enabled=True, vlan_tag='20', ipv4=[dict(ipaddr='192.0.2.1/24')])]

    def search(self, section):
        if self.error:
            raise hook.HookError('API unavailable')
        return {'leases': self.leases, 'hosts': self.hosts, 'ranges': self.ranges}[section][:]

    def interfaces(self):
        if self.error:
            raise hook.HookError('API unavailable')
        return self.ifaces[:]

    def add(self, mac, ip, name=None):
        self.writes.append(('add', mac, str(ip)))
        self.hosts.append(host(str(ip), mac, name or '', f'00000000-0000-0000-0000-{len(self.hosts) + 100:012d}'))

    def delete(self, uuid):
        self.writes.append(('delete', uuid))
        self.hosts = [row for row in self.hosts if row['uuid'] != uuid]

    def activate(self):
        self.writes.append(('activate',))

    def require_running(self):
        if not self.running:
            raise hook.HookError('Service not running')


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.router = Router()

    def reserve(self, dry_run=False):
        return hook.reserve(self.router, SCOPE, OWN, dry_run)

    def test_own_lease_is_reserved_and_repeat_changes_nothing(self):
        self.assertEqual(self.reserve()[0], ipaddress.IPv4Address('192.0.2.11'))
        first = self.router.writes[:]
        self.assertEqual(first, [('add', OWN, '192.0.2.11'), ('activate',)])
        self.assertEqual(self.reserve()[2], 'unchanged')
        self.assertEqual(self.router.writes, first)

    def test_conflict_uses_first_free_address_in_range(self):
        self.router.hosts.append(host('192.0.2.11', OTHER))
        self.router.leases.append(lease('192.0.2.10', OTHER))
        ip, current, status = self.reserve()
        self.assertEqual((str(ip), str(current), status), ('192.0.2.12', '192.0.2.11', 'reserved'))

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
        def racing_add(mac, ip, **kw):
            add(mac, ip, **kw)
            self.router.leases.append(lease(str(ip), OTHER))
        with patch.object(self.router, 'add', side_effect=racing_add), self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [('add', OWN, '192.0.2.10')])

    def test_service_stopping_during_save_prevents_activation(self):
        add = self.router.add
        def stop_after_add(mac, ip, **kw):
            add(mac, ip, **kw)
            self.router.running = False
        with patch.object(self.router, 'add', side_effect=stop_after_add), self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [('add', OWN, '192.0.2.11')])

    def test_client_id_rule_racing_save_prevents_activation(self):
        self.router.leases[0]['client_id'] = '01:02:00:00:00:00:01'
        add = self.router.add
        def racing_add(mac, ip, **kw):
            add(mac, ip, **kw)
            self.router.hosts.append(dict(host('192.0.2.12', ''), client_id=self.router.leases[0]['client_id']))
        with patch.object(self.router, 'add', side_effect=racing_add), self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [('add', OWN, '192.0.2.11')])

    def test_dry_run_never_writes(self):
        self.assertEqual(self.reserve(dry_run=True)[2], 'dry run, not reserved')
        self.assertEqual(self.router.writes, [])

    def test_lease_outside_range_does_not_trigger_fallback(self):
        self.router.leases = [lease('192.0.2.99')]
        with self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [])

    def test_full_range_stops(self):
        self.router.hosts = [host(f'192.0.2.{i}', OTHER) for i in (10, 11, 12)]
        with self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(self.router.writes, [])

    def test_recheck_observes_new_foreign_reservation(self):
        read = self.router.search
        reads = []
        def search(section):
            if section == 'hosts':
                reads.append(section)
                if len(reads) == 2:
                    self.router.hosts.append(host('192.0.2.11', OTHER))
            return read(section)
        with patch.object(self.router, 'search', side_effect=search):
            self.reserve()
        self.assertEqual(self.router.writes[0], ('add', OWN, '192.0.2.10'))

    @patch.object(hook.time, 'sleep')
    def test_wait_is_bounded_and_no_lease_means_no_write(self, sleep):
        self.router.leases = [lease('198.51.100.11'), lease(mac=OTHER)]
        with self.assertRaises(hook.HookError):
            self.reserve()
        self.assertEqual(sleep.call_count, hook.LEASE_ATTEMPTS - 1)
        self.assertEqual(self.router.writes, [])

    @patch.object(hook.time, 'sleep')
    def test_waits_for_lease_of_new_vm(self, sleep):
        self.router.leases = []
        def boot(_):
            self.router.leases = [lease()]
        sleep.side_effect = boot
        self.assertEqual(str(self.reserve()[0]), '192.0.2.11')
        self.assertEqual(sleep.call_count, 1)

    def test_write_needs_readback(self):
        with patch.object(self.router, 'add'), self.assertRaisesRegex(hook.HookError, 'readback'):
            self.reserve()


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.router = Router()

    def test_vlan_range_maps_to_tagged_interface_and_dnsmasq_range(self):
        self.assertEqual(hook.resolve_scope(self.router, 20, POOL), SCOPE)

    def test_mismatches_stop(self):
        cases = {
            'wrong VLAN tag': lambda r: r.ifaces[0].update(vlan_tag='30'),
            'two interfaces': lambda r: r.ifaces.append(dict(r.ifaces[0], identifier='opt2')),
            'no interface': lambda r: r.ifaces[0].update(ipv4=[dict(ipaddr='198.51.100.1/24')]),
            'Dnsmasq range differs': lambda r: r.ranges[0].update(end_addr='192.0.2.20'),
            'range on other interface': lambda r: r.ranges[0].update(interface='opt2'),
        }
        for name, change in cases.items():
            with self.subTest(name):
                router = Router()
                change(router)
                with self.assertRaises(hook.HookError):
                    hook.resolve_scope(router, 20, POOL)


class TargetTests(unittest.TestCase):
    def test_plan_selects_only_created_or_replaced_vms(self):
        def change(address, actions):
            return dict(address=address, mode='managed', type=hook.VM_TYPE,
                        change=dict(actions=actions, after=vm_values()))
        plan = {'resource_changes': [
            change(VM, ['create']), change(VM + '_replaced', ['delete', 'create']),
            change(VM + '_existing', ['update']), change(VM + '_unchanged', ['no-op']),
            dict(change(VM + '_other', ['create']), type='null_resource'),
        ]}
        self.assertEqual(sorted(hook.planned_vms(plan)), [VM, VM + '_replaced'])

    def test_only_dhcp_nics_with_their_mac_and_vlan(self):
        values = vm_values((('10.0.0.5/24', 99, OTHER), ('dhcp', 20, OWN)))
        self.assertEqual(hook.dhcp_targets(VM, values, VLANS), [hook.Target(VM, 101, 1, 20, OWN, 'fixture-vm')])

    def test_stopped_vm_has_no_targets(self):
        self.assertEqual(hook.dhcp_targets(VM, vm_values(started=False), VLANS), [])

    def test_dhcp_nic_on_unknown_vlan_stops(self):
        with self.assertRaisesRegex(hook.HookError, 'VLAN 40'):
            hook.dhcp_targets(VM, vm_values((('dhcp', 40, OWN),)), VLANS)

    def test_config_has_the_homelab_ranges(self):
        _, vlans = hook.load_config()
        self.assertEqual({tag: tuple(map(str, pool)) for tag, pool in vlans.items()}, {
            10: ('10.10.10.100', '10.10.10.200'),
            20: ('10.10.20.100', '10.10.20.200'),
            30: ('10.10.30.100', '10.10.30.200'),
            40: ('10.10.40.100', '10.10.40.200'),
        })


class RunTests(unittest.TestCase):
    def run_hook(self, addresses, dry_run=False):
        router = Router()
        state: dict = {'format_version': '1.0', 'values': {'root_module': {'resources': [
            dict(address=VM, mode='managed', type=hook.VM_TYPE, values=vm_values()),
            dict(address=VM + '_other', mode='managed', type=hook.VM_TYPE, values=vm_values(vm_id=102)),
        ]}}}
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as home, \
                patch.dict(os.environ, HOME=home), \
                patch.object(hook, 'tofu_json', return_value=state), \
                patch.object(hook, 'load_config', return_value=('https://router.invalid', VLANS)), \
                patch.object(hook, 'load_credentials', return_value={}), \
                patch.object(hook, 'Router', return_value=router), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = hook.run(addresses, dry_run, retry_hint=True)
        return status, out.getvalue(), err.getvalue(), router

    def test_reserves_only_requested_vm_and_prints_ipv4(self):
        status, out, _, router = self.run_hook([VM])
        self.assertEqual(status, 0)
        self.assertEqual(out, f'{VM} (VM 101, net0): 192.0.2.11 (reserved)\n')
        self.assertEqual(router.writes, [('add', OWN, '192.0.2.11'), ('activate',)])

    def test_failure_prints_retry_command(self):
        with patch.object(hook, 'reserve', side_effect=hook.HookError('API unavailable')):
            status, _, err, router = self.run_hook([VM])
        self.assertEqual(status, 1)
        self.assertIn(f'./pve-tofu.sh reserve {VM}', err)
        self.assertEqual(router.writes, [])

    def test_unknown_address_stops(self):
        with self.assertRaises(hook.HookError):
            self.run_hook([VM + '_missing'])

    def test_json_files_replace_opentofu_calls(self):
        state = {'format_version': '1.0', 'values': {'root_module': {'resources': [
            dict(address=VM, mode='managed', type=hook.VM_TYPE, values=vm_values()),
            dict(address=VM + '_other', mode='managed', type=hook.VM_TYPE, values=vm_values(vm_id=102)),
        ]}}}
        plan = {'format_version': '1.2', 'resource_changes': [
            dict(address=VM, mode='managed', type=hook.VM_TYPE, change={'actions': ['create'], 'after': {}}),
            dict(address=VM + '_other', mode='managed', type=hook.VM_TYPE, change={'actions': ['update'], 'after': {}}),
            # Created by a failed (partial) apply: not in state, skipped.
            dict(address=VM + '_gone', mode='managed', type=hook.VM_TYPE, change={'actions': ['create'], 'after': {}}),
        ]}
        router = Router()
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name, data in (('plan.json', plan), ('state.json', state)):
                path = os.path.join(tmp, name)
                with open(path, 'w') as file:
                    json.dump(data, file)
                paths.append(path)
            argv = ['hook', '--plan-json', paths[0], '--state-json', paths[1]]
            with patch.dict(os.environ, HOME=tmp), patch.object(sys, 'argv', argv), \
                    patch.object(hook, 'tofu_json', side_effect=AssertionError), \
                    patch.object(hook, 'load_config', return_value=('https://router.invalid', VLANS)), \
                    patch.object(hook, 'load_credentials', return_value={}), \
                    patch.object(hook, 'Router', return_value=router), contextlib.redirect_stdout(out):
                self.assertEqual(hook.main(), 0)
        self.assertEqual(out.getvalue(), f'{VM} (VM 101, net0): 192.0.2.11 (reserved)\n')
        with patch.object(sys, 'argv', ['hook', '--plan-json', 'p']), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            hook.main()

    def test_preflight_without_new_vms_needs_no_credentials(self):
        with patch.object(hook, 'tofu_json', return_value={'format_version': '1.0', 'resource_changes': []}), \
                patch.object(hook, 'load_credentials', side_effect=AssertionError):
            hook.preflight('plan')


class RequestTests(unittest.TestCase):
    def sent(self, body):
        router = hook.Router('https://router.invalid', {'OPNSENSE_API_KEY': 'k', 'OPNSENSE_API_SECRET': 's'})
        seen = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(req, timeout):
            seen.append(req)
            return Response(b'{"status": "ok"}')

        with patch.object(router.client, 'open', side_effect=fake_open):
            router.request('/x', body)
        return seen[0]

    def test_get_has_no_content_type(self):
        req = self.sent(None)
        self.assertEqual(req.get_method(), 'GET')
        self.assertIsNone(req.get_header('Content-type'))
        self.assertIsNone(req.data)

    def test_add_sends_hostname_only_when_given(self):
        for name, expected in (('vm-a', {'hwaddr': OWN, 'ip': '192.0.2.11', 'host': 'vm-a'}),
                               (None, {'hwaddr': OWN, 'ip': '192.0.2.11'})):
            router = hook.Router('https://router.invalid', {'OPNSENSE_API_KEY': 'k', 'OPNSENSE_API_SECRET': 's'})
            seen = []
            with patch.object(router, 'request', side_effect=lambda path, body=None, **kw: seen.append((path, body)) or {'result': 'saved', 'uuid': 'u'}):
                router.add(OWN, ipaddress.IPv4Address('192.0.2.11'), name=name)
            self.assertEqual(seen, [('/settings/add_host', {'host': expected})])

    def test_delete_checks_uuid_and_result(self):
        router = hook.Router('https://router.invalid', {'OPNSENSE_API_KEY': 'k', 'OPNSENSE_API_SECRET': 's'})
        with patch.object(router, 'request', return_value={'result': 'deleted'}) as request:
            router.delete('00000000-0000-0000-0000-000000000001')
        request.assert_called_once_with('/settings/del_host/00000000-0000-0000-0000-000000000001', {})
        with self.assertRaises(hook.HookError):
            router.delete('../settings/set')
        with patch.object(router, 'request', return_value={'result': 'failed'}), self.assertRaises(hook.HookError):
            router.delete('00000000-0000-0000-0000-000000000001')

    def test_post_sends_json(self):
        req = self.sent({'a': 1})
        self.assertEqual(req.get_method(), 'POST')
        self.assertEqual(req.get_header('Content-type'), 'application/json')
        self.assertEqual(json.loads(req.data), {'a': 1})


class NameAndReleaseTests(unittest.TestCase):
    def setUp(self):
        self.router = Router()

    def test_reservation_carries_the_vm_name(self):
        hook.reserve(self.router, SCOPE, OWN, False, name='fixture-vm')
        self.assertEqual(self.router.hosts[-1]['host'], 'fixture-vm')

    def test_only_valid_hostnames_are_used(self):
        self.assertEqual(hook.hostname({'name': 'Backup-Worker'}), 'backup-worker')
        for bad in ('bad_name', '-x', 'a' * 64, '', None, 'x.y'):
            self.assertIsNone(hook.hostname({'name': bad}), bad)

    def test_release_removes_own_reservation_once(self):
        self.router.hosts = [host('192.0.2.11', OWN), host('192.0.2.12', OTHER, uuid='00000000-0000-0000-0000-000000000002')]
        ips, status = hook.release(self.router, SCOPE, OWN, False)
        self.assertEqual(([str(ip) for ip in ips], status), (['192.0.2.11'], 'removed'))
        self.assertEqual(self.router.writes, [('delete', '00000000-0000-0000-0000-000000000001'), ('activate',)])
        self.assertEqual([row['hwaddr'] for row in self.router.hosts], [OTHER])
        self.assertEqual(hook.release(self.router, SCOPE, OWN, False)[1], 'no reservation')
        self.assertEqual(len(self.router.writes), 2)

    def test_release_never_touches_shared_or_foreign_rules(self):
        for row in (host('192.0.2.11', f'{OWN},{OTHER}'), host('198.51.100.5', OWN), host('', OWN),
                    dict(host('192.0.2.11', OWN), ignore='1'), dict(host('192.0.2.11', OWN), client_id='01:02')):
            self.router.hosts = [row]
            with self.subTest(row=row), self.assertRaises(hook.HookError):
                hook.release(self.router, SCOPE, OWN, False)
            self.assertEqual(self.router.writes, [])

    def test_dry_run_release_writes_nothing(self):
        self.router.hosts = [host('192.0.2.11', OWN)]
        self.assertEqual(hook.release(self.router, SCOPE, OWN, True)[1], 'dry run, not removed')
        self.assertEqual(self.router.writes, [])

    def run_plan(self, change, state_resources):
        plan = {'format_version': '1.2', 'resource_changes': [change]}
        state = {'format_version': '1.0', 'values': {'root_module': {'resources': state_resources}}}
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name, data in (('plan.json', plan), ('state.json', state)):
                path = os.path.join(tmp, name)
                with open(path, 'w') as file:
                    json.dump(data, file)
                paths.append(path)
            with patch.dict(os.environ, HOME=tmp), \
                    patch.object(sys, 'argv', ['hook', '--plan-json', paths[0], '--state-json', paths[1]]), \
                    patch.object(hook, 'load_config', return_value=('https://router.invalid', VLANS)), \
                    patch.object(hook, 'load_credentials', return_value={}), \
                    patch.object(hook, 'Router', return_value=self.router), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status = hook.main()
        return status, out.getvalue(), err.getvalue()

    def test_deleted_vm_reservation_is_removed_after_apply(self):
        self.router.hosts = [host('192.0.2.11', OWN)]
        change = dict(address=VM, mode='managed', type=hook.VM_TYPE,
                      change={'actions': ['delete'], 'before': vm_values(), 'after': None})
        status, out, err = self.run_plan(change, [])
        self.assertEqual(status, 0, err)
        self.assertIn(f'{VM} (VM 101, net0): reservation 192.0.2.11 (removed)', out)
        self.assertEqual(self.router.hosts, [])

    def test_vm_still_in_state_after_failed_delete_keeps_its_reservation(self):
        self.router.hosts = [host('192.0.2.11', OWN)]
        change = dict(address=VM, mode='managed', type=hook.VM_TYPE,
                      change={'actions': ['delete'], 'before': vm_values(), 'after': None})
        status, _, _ = self.run_plan(change, [dict(address=VM, mode='managed', type=hook.VM_TYPE, values=vm_values())])
        self.assertEqual(status, 0)
        self.assertEqual(self.router.writes, [])

    def test_replace_after_partial_apply_keeps_the_old_vms_reservation(self):
        self.router.hosts = [host('192.0.2.11', OWN)]
        change = dict(address=VM, mode='managed', type=hook.VM_TYPE,
                      change={'actions': ['delete', 'create'], 'before': vm_values(), 'after': {}})
        # Apply failed before destroying: the old VM with the same MAC is still in state.
        status, _, _ = self.run_plan(change, [dict(address=VM, mode='managed', type=hook.VM_TYPE, values=vm_values())])
        self.assertEqual(status, 0)
        self.assertNotIn('delete', [w[0] for w in self.router.writes])
        self.assertEqual(self.router.hosts[0]['hwaddr'], OWN)

    def test_replaced_vm_releases_old_nic_and_reserves_new_one_with_name(self):
        self.router.hosts = [host('192.0.2.10', OTHER)]
        self.router.leases = [lease('192.0.2.11', OWN)]
        change = dict(address=VM, mode='managed', type=hook.VM_TYPE,
                      change={'actions': ['delete', 'create'], 'before': vm_values(nics=(('dhcp', 20, OTHER),)), 'after': {}})
        status, out, err = self.run_plan(change, [dict(address=VM, mode='managed', type=hook.VM_TYPE, values=vm_values())])
        self.assertEqual(status, 0, err)
        self.assertEqual([(r['hwaddr'], r['ip'], r['host']) for r in self.router.hosts], [(OWN, '192.0.2.11', 'fixture-vm')])


class CredentialTests(unittest.TestCase):
    def load(self, text, mode=0o600, environ=None):
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root) / '.env'
            if text is not None:
                path.write_text(text)
                path.chmod(mode)
            clean = {k: v for k, v in os.environ.items() if k not in hook.ENV_KEYS}
            with patch.object(hook, 'ROOT', pathlib.Path(root)), \
                    patch.dict(os.environ, dict(clean, **(environ or {})), clear=True):
                return hook.load_credentials()

    def test_reads_filled_env_file(self):
        values = self.load('# comment\nOPNSENSE_API_KEY=key\nOPNSENSE_API_SECRET=se=cret==\nOPNSENSE_CA_FILE=\n')
        self.assertEqual((values['OPNSENSE_API_KEY'], values['OPNSENSE_API_SECRET']), ('key', 'se=cret=='))

    def test_example_file_is_valid_but_must_be_filled_in(self):
        example = (hook.ROOT / '.env.example').read_text()
        with self.assertRaisesRegex(hook.HookError, 'Copy .env.example'):
            self.load(example)

    def test_rejected_env_files(self):
        for name, text, mode in (('missing', None, 0o600), ('world-readable', 'OPNSENSE_API_KEY=k\n', 0o644),
                                 ('unknown key', 'PATH=/tmp\n', 0o600)):
            with self.subTest(name), self.assertRaises(hook.HookError):
                self.load(text, mode)

    def test_exported_variables_take_precedence(self):
        values = self.load('OPNSENSE_API_KEY=file\nOPNSENSE_API_SECRET=file\n', environ={'OPNSENSE_API_KEY': 'env'})
        self.assertEqual(values['OPNSENSE_API_KEY'], 'env')

    @patch.object(hook.Router, 'request', return_value={'current': 1, 'total': 2, 'rowCount': 1, 'rows': [lease()]})
    def test_truncated_search_is_not_accepted(self, _):
        router = hook.Router.__new__(hook.Router)
        with self.assertRaises(hook.HookError):
            router.search('leases')


class WrapperTests(unittest.TestCase):
    def wrapper(self, *args, answer='yes\n', apply_status=0, preflight_status=0, hook_status=0,
                tunnel_status=0, extra_env=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            log = root / 'trace'
            log.write_text('')
            real_python = sys.executable
            stubs = {
                'bw': "printf '%s\\n' 11111111-1111-1111-1111-111111111111",
                'tofu': 'test -z "${OPNSENSE_API_KEY:-}" || exit 99\n'
                        '[ "$1" = init ] || test "$TF_VAR_admin_ssh_public_key" = "ssh-ed25519 AAAAtest admin" || exit 96\n'
                        'case "$PG_CONN_STR" in "host=/"*" dbname=tofu_state user=tofu sslmode=disable") ;; *) exit 97;; esac\n'
                        'echo "tofu $1" >> "$TRACE"\n'
                        'if [ "$1" = apply ]; then exit "$APPLY_STATUS"; fi',
                'python3': f'if [ "$1" = -c ]; then exec {real_python} "$@"; fi\n'
                           'test -z "${PROXMOX_VE_API_TOKEN:-}" || exit 98\necho "hook $2" >> "$TRACE"\n'
                           'if [ "$2" = --preflight ]; then exit "$PREFLIGHT_STATUS"; fi\nexit "$HOOK_STATUS"',
                # Tunnel start: record the target and create the control socket path as a marker.
                'ssh': 'case "$*" in\n'
                       '  *"-O exit"*) echo "ssh close" >> "$TRACE" ;;\n'
                       '  *) [ "$TUNNEL_STATUS" = 0 ] || exit "$TUNNEL_STATUS"\n'
                       '     for last; do :; done; echo "ssh tunnel $last" >> "$TRACE"\n'
                       '     ctl=$(printf "%s\\n" "$@" | grep "ssh.ctl$")\n'
                       '     python3 -c "import socket,sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])" "$ctl" ;;\n'
                       'esac',
            }
            for name, body in stubs.items():
                (root / name).write_text('#!/bin/sh\n' + body + '\n')
                (root / name).chmod(0o700)
            env = {k: v for k, v in os.environ.items() if not k.startswith('TF_CLI_ARGS')}
            env.update(PATH=f'{root}:{os.environ["PATH"]}', TRACE=str(log), BW_SESSION='test',
                       OPNSENSE_API_KEY='fixture', APPLY_STATUS=str(apply_status),
                       PREFLIGHT_STATUS=str(preflight_status), HOOK_STATUS=str(hook_status),
                       TUNNEL_STATUS=str(tunnel_status), ADMIN_SSH_PUBLIC_KEY_FILE=str(root / 'admin.pub'))
            (root / 'admin.pub').write_text('ssh-ed25519 AAAAtest admin\n')
            env.update(extra_env or {})
            result = subprocess.run(['bash', str(hook.ROOT / 'pve-tofu.sh'), *args], input=answer,
                                    env=env, capture_output=True, text=True)
            return result.returncode, log.read_text().splitlines(), result.stderr

    OPEN = ['ssh tunnel matthis@10.10.20.170']
    CLOSE = ['ssh close']

    def test_plan_never_runs_hook(self):
        self.assertEqual(self.wrapper('plan')[:2], (0, self.OPEN + ['tofu plan'] + self.CLOSE))

    def test_apply_reserves_after_successful_apply(self):
        self.assertEqual(self.wrapper('apply')[:2],
                         (0, self.OPEN + ['tofu plan', 'hook --preflight', 'tofu apply', 'hook --plan'] + self.CLOSE))

    def test_gates(self):
        planned = self.OPEN + ['tofu plan', 'hook --preflight']
        self.assertEqual(self.wrapper('apply', answer='no\n')[:2], (1, planned + self.CLOSE))
        self.assertEqual(self.wrapper('apply', preflight_status=1)[:2], (1, planned + self.CLOSE))
        self.assertEqual(self.wrapper('apply', apply_status=7)[:2], (7, planned + ['tofu apply'] + self.CLOSE))

    def test_hook_failure_after_apply_is_exit_3(self):
        status, trace, err = self.wrapper('apply', hook_status=1)
        self.assertEqual((status, trace[-2:]), (3, ['hook --plan'] + self.CLOSE))
        self.assertIn('VM provisioned, DHCP reservation not confirmed', err)

    def test_init_and_reserve_need_no_proxmox_token(self):
        self.assertEqual(self.wrapper('init', extra_env={'BW_SESSION': ''})[:2],
                         (0, self.OPEN + ['tofu init'] + self.CLOSE))
        self.assertEqual(self.wrapper('reserve', VM, extra_env={'BW_SESSION': ''})[:2],
                         (0, self.OPEN + [f'hook {VM}'] + self.CLOSE))

    def test_no_tunnel_means_no_opentofu(self):
        status, trace, _ = self.wrapper('plan', tunnel_status=255)
        self.assertEqual((status, trace), (255, []))

    def test_cli_args_and_extra_arguments_are_rejected(self):
        for var in ('TF_CLI_ARGS', 'TF_CLI_ARGS_plan', 'TF_CLI_ARGS_apply', 'TF_CLI_ARGS_init'):
            with self.subTest(var):
                self.assertEqual(self.wrapper('apply', extra_env={var: '-help'})[:2], (2, []))
        for args in (('apply', 'extra'), ('init', 'extra'), ('reserve',), ('destroy',)):
            with self.subTest(args):
                self.assertEqual(self.wrapper(*args)[:2], (2, []))
