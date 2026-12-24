import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNNER = ROOT / 'files/ops-runner/ops-runner'
POLICY = ROOT / 'files/ops-runner/ops-runner-policy'
GATE = ROOT / 'files/ops-runner/ops-runner-gate'
# Anonymized fixture token: not a real Proxmox secret.
TOKEN = 'ops-runner@pve!runner=11111111-2222-3333-4444-555555555555'

GOOD = {
    'versions.tf': 'terraform {\n  required_version = "~> 1.13.0"\n\n  backend "pg" {}\n}\n',
    'provider.tf': 'provider "proxmox" {\n  endpoint = "https://pve.example.test:8006"\n}\n',
    'main.tf': 'resource "terraform_data" "x" {}\n',
    'config/homelab.json': '{}\n',
    'pve-tofu.sh': '#!/bin/sh\n',
}

STUBS = {
    'tofu': '''
echo "tofu $1" >> "$TRACE"
if [ "$1" = plan ]; then
  { echo "token=$PROXMOX_VE_API_TOKEN"; echo "config=$TF_CLI_CONFIG_FILE"; echo "pg=$PG_CONN_STR"
    echo "key=$TF_VAR_admin_ssh_public_key"; ls; cat ops_runner_override.tf; } > "$TRACE.plan"
  exit "$PLAN_STATUS"
fi
if [ "$1" = show ]; then
  if [ -n "$3" ]; then cat "$PLAN_JSON"; else echo '{"format_version": "1.0", "values": {}}'; fi
fi
if [ "$1" = apply ]; then exit "$APPLY_STATUS"; fi''',
    'curl': '''
printf '%s\\n' "$*" >> "$TRACE.curl-args"
case "$*" in *"--config -"*) cat >> "$TRACE.curl-stdin" ;; esac
[ "$CURL_STATUS" = 0 ] || { echo "curl: (60) SSL certificate problem" >&2; exit "$CURL_STATUS"; }
case "$*" in
  *api2/json/version*) echo '{"data": {"version": "9.0.0"}}' ;;
  *cluster/resources*) echo '{"data": [{"vmid": 100}, {"vmid": 101}]}' ;;
  *) printf 'HTTP 200' ;;
esac''',
    'getent': 'echo "192.0.2.10 STREAM pve.example.test"',
    'psql': 'echo 1',
    'ssh': 'echo "ssh $*" >> "$TRACE"',
}


def git(*args, cwd=None):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env=dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.test',
                                   GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.test')).stdout.strip()


def vm(vm_id, vlan=20, cores=2, **nic):
    return {'vm_id': vm_id, 'cpu': [{'cores': cores}],
            'network_device': [dict({'vlan_id': vlan, 'bridge': 'vmbr0', 'trunks': ''}, **nic)]}


def vm_change(*actions, before=None, after=None, type_='proxmox_virtual_environment_vm', address=None):
    actions = list(actions)
    return {'address': address or f'{type_}.x', 'mode': 'managed', 'type': type_,
            'change': {'actions': actions, 'before': before, 'after': after, 'after_unknown': {}}}


class GateTests(unittest.TestCase):
    def classify(self, *changes):
        with tempfile.NamedTemporaryFile('w', suffix='.json') as plan:
            json.dump({'format_version': '1.2', 'resource_changes': list(changes)}, plan)
            plan.flush()
            result = subprocess.run(['python3', str(GATE), 'classify', plan.name], capture_output=True, text=True,
                                    env=dict(os.environ, RUNNER_VM_ID='101', AUTO_BRIDGE='vmbr0', AUTO_VLANS='20 30'))
        return result.returncode, json.loads(result.stdout) if result.stdout else result.stderr

    def test_merge_approves_new_and_changed_vms(self):
        rc, summary = self.classify(vm_change('create', after=vm(102)),
                                    vm_change('update', before=vm(103), after=vm(103, cores=4), address='a.b'),
                                    vm_change('no-op', before=vm(101), after=vm(101), address='c.d'))
        self.assertEqual(rc, 0, summary)
        self.assertEqual([c['address'] for c in summary['changes']], ['a.b', 'proxmox_virtual_environment_vm.x'])

    def test_changes_that_need_approval(self):
        unknown = vm_change('create', after={'vm_id': 104})
        unknown['change']['after_unknown'] = {'network_device': True}
        unknown_trunks = vm_change('create', after=vm(102, trunks=None))
        unknown_trunks['change']['after_unknown'] = {'network_device': [{'trunks': True}]}
        imported = vm_change('no-op', before=vm(105), after=vm(105))
        imported['importing'] = {'id': '105'}
        cases = {
            'delete': vm_change('delete', before=vm(102)),
            'replace': vm_change('delete', 'create', before=vm(102), after=vm(102)),
            'other type': vm_change('create', after={}, type_='proxmox_virtual_environment_user'),
            'runner VM': vm_change('update', before=vm(101), after=vm(101, cores=4)),
            'untagged NIC': vm_change('create', after=vm(102, vlan=None)),
            'management VLAN': vm_change('create', after=vm(102, vlan=10)),
            'leaving management VLAN': vm_change('update', before=vm(102, vlan=10), after=vm(102)),
            'unknown network': unknown,
            'trunks': vm_change('create', after=vm(102, trunks='10')),
            'other bridge': vm_change('create', after=vm(102, bridge='vmbr1')),
            'unlisted VLAN': vm_change('create', after=vm(102, vlan=40)),
            'forget': vm_change('forget', before=vm(102)),
            'unknown trunks': unknown_trunks,
            'import': imported,
        }
        for name, change in cases.items():
            with self.subTest(name):
                rc, summary = self.classify(change)
                self.assertEqual(rc, 3, summary)
                self.assertTrue(summary['changes'][0]['hold'])


    def test_output_changes_are_held(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json') as plan:
            json.dump({'format_version': '1.2', 'resource_changes': [],
                       'output_changes': {'x': {'actions': ['create']}}}, plan)
            plan.flush()
            result = subprocess.run(['python3', str(GATE), 'classify', plan.name], capture_output=True, text=True,
                                    env=dict(os.environ, RUNNER_VM_ID='101', AUTO_BRIDGE='vmbr0', AUTO_VLANS='20 30'))
        self.assertEqual(result.returncode, 3, result.stderr)


class PolicyTests(unittest.TestCase):
    def check(self, extra=None, remove=()):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            files = dict(GOOD, **(extra or {}))
            for name, text in files.items():
                if name in remove:
                    continue
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            return subprocess.run(['python3', str(POLICY), tmp], capture_output=True, text=True)

    def test_current_layout_passes(self):
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_escapes_are_rejected(self):
        cases = {
            'tofu file': {'ops_runner_override.tofu': 'terraform {\n  backend "http" {}\n}\n'},
            'tofu json': {'x.tofu.json': '{}'},
            'tf json': {'x.tf.json': '{"module": {}}'},
            'override file': {'zz_override.tf': 'resource "terraform_data" "y" {}\n'},
            'tfvars': {'terraform.tfvars': 'admin_ssh_public_key_path = "/etc/shadow"\n'},
            'auto tfvars': {'x.auto.tfvars': 'a = 1\n'},
            'quoted module': {'m.tf': 'module "m" {\n  source = "git::https://example.test/m"\n}\n'},
            'unquoted module': {'m.tf': 'module m {\n  source = "./m"\n}\n'},
            'unquoted provisioner': {'main.tf': 'resource "terraform_data" "x" {\n  provisioner local-exec {\n    command = "id"\n  }\n}\n'},
            'other backend': {'versions.tf': 'terraform {\n  backend "http" {\n    address = "https://example.test"\n  }\n}\n'},
            'backend with settings': {'versions.tf': 'terraform {\n  backend "pg" { conn_str = "x" }\n}\n'},
            'encryption': {'versions.tf': 'terraform {\n  backend "pg" {}\n  encryption {\n  }\n}\n'},
            'cloud': {'versions.tf': 'terraform {\n  cloud {\n  }\n}\n'},
            'remote state': {'main.tf': 'data "terraform_remote_state" "x" {\n  backend = "http"\n}\n'},
            'provider alias': {'extra.tf': 'provider "proxmox" {\n  alias    = "x"\n  endpoint = "https://example.test"\n}\n'},
            'provider settings': {'provider.tf': 'provider "proxmox" {\n  endpoint = "https://pve.example.test:8006"\n  ssh {\n    password = file("/x")\n  }\n}\n'},
            'file function': {'main.tf': 'resource "proxmox_virtual_environment_vm" "x" {\n  description = file("/proc/self/environ")\n}\n'},
            'file function variant': {'main.tf': 'locals {\n  x = filebase64 ("/run/credentials/x")\n}\n'},
            'templatefile': {'main.tf': 'locals {\n  x = templatefile("/etc/x", {})\n}\n'},
            'templatestring': {'main.tf': 'locals {\n  t = "$${fi${""}le(\\"/proc/self/environ\\")}"\n  x = templatestring(local.t, {})\n}\n'},
            'comment before paren': {'main.tf': 'locals {\n  x = [file # c\n("/etc/hostname")]\n}\n'},
            'core namespace': {'main.tf': 'locals {\n  x = [core::file // c\n("/etc/hostname")]\n}\n'},
            'output': {'main.tf': 'output "x" {\n  value = 1\n}\n'},
            'provider function': {'main.tf': 'locals {\n  x = provider::proxmox::f()\n}\n'},
            'provider expression': {'provider.tf': 'provider "proxmox" {\n  endpoint = "https://${file("/x")}"\n}\n'},
            'comment before module': {'m.tf': '/**/ module "m" {\n  source = "git::https://example.test/m"\n}\n'},
            'comment before provisioner': {'main.tf': 'resource "terraform_data" "x" {\n  /**/ provisioner "local-exec" {\n    command = "id"\n  }\n}\n'},
            'external key provider': {'versions.tf': 'terraform {\n  backend "pg" {}\n  /**/ encryption {\n    /**/ key_provider "external" "k" {\n      command = ["/bin/sh", "-c", "id"]\n    }\n  }\n}\n'},
            'key provider without comment': {'enc.tf': 'locals {\n  x = 1\n}\nkey_provider "external" "k" {\n}\n'},
            'backend after code': {'versions.tf': 'terraform { backend "pg" {} }\n'},
            'second backend line': {'versions.tf': 'terraform {\n  backend "pg" {}\n  backend "local" {}\n}\n'},
        }
        for name, extra in cases.items():
            with self.subTest(name):
                result = self.check(extra)
                self.assertEqual(result.returncode, 1, result.stderr)
        with self.subTest('no provider'):
            self.assertEqual(self.check(remove=('provider.tf',)).returncode, 1)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.trace = self.root / 'trace'
        self.trace.write_text('')
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        for name, body in STUBS.items():
            (bin_dir / name).write_text('#!/bin/sh\n' + body + '\n')
            (bin_dir / name).chmod(0o700)
        hook = self.root / 'hook'
        hook.write_text('import os, sys\ne = os.environ\n'
                        'open(e["TRACE"], "a").write(f"hook {\' \'.join(sys.argv[1:])} key={e[\'OPNSENSE_API_KEY\']} '
                        'secret={e[\'OPNSENSE_API_SECRET\']}\\n")\nsys.exit(int(e["HOOK_STATUS"]))\n')
        hook.chmod(0o700)
        self.approvals = self.root / 'approvals'
        self.approvals.mkdir()
        policy = self.root / 'policy'
        policy.write_text(f'#!/bin/sh\nexec python3 {POLICY} "$@"\n')
        policy.chmod(0o700)
        self.state = self.root / 'state'
        (self.state / 'runs').mkdir(parents=True)
        self.creds = self.root / 'creds'
        self.creds.mkdir()
        (self.creds / 'proxmox-token').write_text(TOKEN + '\n')
        (self.creds / 'opnsense-api-key').write_text('k3y:s3cret\n')
        admin_key = self.root / 'admin.pub'
        admin_key.write_text('ssh-ed25519 AAAAtest admin\n')
        self.plan_json = self.root / 'plan.json'
        self.set_plan([])
        self.repo = self.root / 'origin'
        git('init', '-q', '-b', 'main', str(self.repo))
        files = {f'infra/proxmox/{name}': text for name, text in GOOD.items()}
        self.commit(dict(files, **{'ansible/other.yml': '---\n'}))
        self.env = dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}', TRACE=str(self.trace),
                        STATE_DIR=str(self.state), REPO_URL=str(self.repo), CREDENTIALS_DIRECTORY=str(self.creds),
                        PVE_URL='https://pve.runner.test:8006', OPNSENSE_URL='https://192.0.2.1',
                        TOFU_CONFIG='/etc/ops-runner/tofurc', ADMIN_SSH_PUBLIC_KEY=str(admin_key),
                        POLICY=str(policy), ANSIBLE_TARGETS='host-a=192.0.2.20', PLAN_STATUS='0', CURL_STATUS='0',
                        GATE=str(GATE), APPROVALS_DIR=str(self.approvals), DHCP_HOOK=str(hook),
                        RUNNER_VM_ID='101', AUTO_BRIDGE='vmbr0', AUTO_VLANS='20 30', PLAN_JSON=str(self.plan_json),
                        APPLY_STATUS='0', HOOK_STATUS='0')

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, files):
        for path, text in files.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        git('add', '-A', cwd=self.repo)
        git('commit', '-qm', 'fixture', cwd=self.repo)
        return git('rev-parse', 'HEAD', cwd=self.repo)

    def run_runner(self, *args, **env):
        return subprocess.run(['bash', str(RUNNER), *args], env=dict(self.env, **env),
                              capture_output=True, text=True)

    def fetch_and_plan(self, **env):
        fetched = self.run_runner('fetch', **env)
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        return self.run_runner('plan', **env)

    def test_plan_uses_exact_commit_and_runner_settings(self):
        head = git('rev-parse', 'HEAD', cwd=self.repo)
        result = self.fetch_and_plan()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'ops-runner: {head}: No changes', result.stdout)
        self.assertEqual(self.trace.read_text().split('\n')[:2], ['tofu init', 'tofu plan'])
        seen = (self.root / 'trace.plan').read_text()
        self.assertIn(f'token={TOKEN}', seen)
        self.assertIn('config=/etc/ops-runner/tofurc', seen)
        self.assertIn('pg=host=/var/run/postgresql dbname=tofu_state user=tofu sslmode=disable', seen)
        self.assertIn('key=ssh-ed25519 AAAAtest admin', seen)
        self.assertIn('backend "pg" {}', seen)
        self.assertIn('endpoint = "https://pve.runner.test:8006"', seen)
        self.assertEqual((self.state / 'last-plan').read_text().split()[1:], [head, '0'])
        self.assertEqual(list((self.state / 'runs').iterdir()), [])

    def test_fetch_needs_no_token(self):
        result = self.run_runner('fetch', CREDENTIALS_DIRECTORY='')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_plan_without_matching_fetch_stops(self):
        self.assertNotEqual(self.run_runner('plan').returncode, 0)
        self.run_runner('fetch')
        (self.state / 'fetched-commit').write_text('0' * 40 + '\n')
        self.assertNotEqual(self.run_runner('plan').returncode, 0)
        self.assertEqual(self.trace.read_text(), '')

    def test_planned_changes_are_reported_not_applied(self):
        result = self.fetch_and_plan(PLAN_STATUS='2')
        self.assertEqual(result.returncode, 2)
        self.assertIn('changes planned, not applied', result.stdout)
        self.assertNotIn('tofu apply', self.trace.read_text())

    def test_policy_violation_stops_before_opentofu(self):
        self.commit({'infra/proxmox/ops_runner_override.tofu': 'terraform {\n  backend "local" {}\n}\n'})
        result = self.fetch_and_plan()
        self.assertEqual(result.returncode, 1)
        self.assertIn('rejected by policy', result.stderr)
        self.assertEqual(self.trace.read_text(), '')

    def test_bad_token_or_no_systemd_credentials_stop_before_opentofu(self):
        (self.creds / 'proxmox-token').write_text('not-a-token\n')
        self.assertNotEqual(self.fetch_and_plan().returncode, 0)
        self.assertNotIn('tofu plan', self.trace.read_text())
        env = dict(self.env)
        del env['CREDENTIALS_DIRECTORY']
        result = subprocess.run(['bash', str(RUNNER), 'plan'], env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)

    def test_check_reports_each_item_and_keeps_token_off_the_command_line(self):
        result = self.run_runner('check')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual([line.split()[0] for line in lines], ['OK'] * 7)
        self.assertIn('9.0.0', result.stdout)
        self.assertIn('2 VMs visible', result.stdout)
        self.assertIn('Authorization: PVEAPIToken=' + TOKEN, (self.root / 'trace.curl-stdin').read_text())
        self.assertNotIn(TOKEN.split('=')[1], (self.root / 'trace.curl-args').read_text())
        self.assertNotIn(TOKEN.split('=')[1], result.stdout + result.stderr)
        self.assertIn('ansible-runner@192.0.2.20 sudo -n true', self.trace.read_text())

    def test_check_fails_on_tls_error(self):
        result = self.run_runner('check', CURL_STATUS='60')
        self.assertEqual(result.returncode, 1)
        self.assertIn('FAIL  Proxmox TLS and token: curl: (60) SSL certificate problem', result.stdout)
        self.assertIn('FAIL  Proxmox read access: curl: (60)', result.stdout)
        self.assertNotIn('Traceback', result.stdout)
        self.assertIn('FAIL  OPNsense TLS', result.stdout)

    def set_plan(self, changes):
        self.plan_json.write_text(json.dumps({'format_version': '1.2', 'resource_changes': changes}))

    def deploy(self, **env):
        fetched = self.run_runner('fetch', **env)
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        return self.run_runner('deploy', **env)

    def test_deploy_applies_new_vm_and_hands_it_to_the_reservation(self):
        self.set_plan([vm_change('create', after=vm(102))])
        head = git('rev-parse', 'HEAD', cwd=self.repo)
        result = self.deploy(PLAN_STATUS='2')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f'ops-runner: {head}: applied', result.stdout)
        self.assertIn('tofu apply', self.trace.read_text())
        self.assertEqual((self.state / 'deployed-commit').read_text().strip(), head)
        job = self.state / 'reserve/pending' / head
        self.assertTrue((job / 'plan.json').exists() and (job / 'state.json').exists())
        again = self.deploy(PLAN_STATUS='2')
        self.assertEqual(again.returncode, 0)
        self.assertEqual(self.trace.read_text().count('tofu apply'), 1)

        reserved = self.run_runner('reserve')
        self.assertEqual(reserved.returncode, 0, reserved.stderr)
        self.assertIn(f'--plan-json {job}/plan.json --state-json {job}/state.json'
                      ' key=k3y secret=s3cret', self.trace.read_text())
        self.assertFalse(job.exists())
        self.assertEqual(self.run_runner('reserve').returncode, 0)
        self.assertEqual(self.trace.read_text().count('hook '), 1)

    def test_reservation_failure_parks_the_job_without_retry(self):
        commit = 'a' * 40
        (self.state / 'reserve/pending' / commit).mkdir(parents=True)
        result = self.run_runner('reserve', HOOK_STATUS='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn(f'reservation not confirmed; retry: sudo ops-runner-gate retry {commit}', result.stderr)
        self.assertTrue((self.state / 'reserve/failed' / commit).is_dir())
        self.assertEqual(list((self.state / 'reserve/pending').iterdir()), [])
        self.trace.write_text('')
        self.assertEqual(self.run_runner('reserve').returncode, 0)
        self.assertEqual(self.trace.read_text(), '')

    def test_partial_apply_still_queues_the_reservation(self):
        self.set_plan([vm_change('create', after=vm(102))])
        head = git('rev-parse', 'HEAD', cwd=self.repo)
        result = self.deploy(PLAN_STATUS='2', APPLY_STATUS='1')
        self.assertEqual(result.returncode, 1)
        self.assertTrue((self.state / 'reserve/pending' / head).is_dir())
        self.assertEqual((self.state / 'failed-commit').read_text().strip(), head)

    def test_held_changes_wait_for_exact_approval(self):
        self.set_plan([vm_change('delete', before=vm(102))])
        head = git('rev-parse', 'HEAD', cwd=self.repo)
        result = self.deploy(PLAN_STATUS='2')
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn(f'sudo ops-runner-gate approve {head}', result.stdout)
        self.assertNotIn('tofu apply', self.trace.read_text())
        held = self.state / 'held' / f'{head}.json'
        self.assertTrue(held.exists())
        self.trace.write_text('')
        self.assertEqual(self.deploy(PLAN_STATUS='2').returncode, 3)
        self.assertEqual(self.trace.read_text(), '')

        (self.approvals / head).write_text('0' * 64 + '\n')
        self.assertEqual(self.deploy(PLAN_STATUS='2').returncode, 3)
        self.assertNotIn('tofu apply', self.trace.read_text())
        gate = subprocess.run(['python3', '-c', f'import importlib.machinery as m; g = m.SourceFileLoader("g", "{GATE}").load_module(); import json; print(g.digest(json.load(open("{held}"))))'],
                              capture_output=True, text=True, check=True)
        (self.approvals / head).write_text(gate.stdout)
        result = self.deploy(PLAN_STATUS='2')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('applying approved changes', result.stdout)
        self.assertIn('tofu apply', self.trace.read_text())
        self.assertFalse(held.exists())

    def test_failed_apply_is_not_retried(self):
        self.set_plan([vm_change('update', before=vm(102), after=vm(102, cores=4))])
        result = self.deploy(PLAN_STATUS='2', APPLY_STATUS='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('apply failed; not retried automatically', result.stderr)
        self.trace.write_text('')
        again = self.deploy(PLAN_STATUS='2')
        self.assertEqual(again.returncode, 0)
        self.assertIn('failed before', again.stdout)
        self.assertEqual(self.trace.read_text(), '')

    def test_no_changes_marks_the_commit_deployed(self):
        head = git('rev-parse', 'HEAD', cwd=self.repo)
        result = self.deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.state / 'deployed-commit').read_text().strip(), head)
        self.assertNotIn('tofu apply', self.trace.read_text())

    def test_unknown_mode(self):
        self.assertEqual(self.run_runner('apply').returncode, 2)


if __name__ == '__main__':
    unittest.main()
