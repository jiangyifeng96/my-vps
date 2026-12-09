"""Exercise the real deploy CLI with a simulated SSH transport and Mac installer."""
import os
from pathlib import Path
import pty
import shutil
import subprocess
import tempfile
import unittest


class DeployOptions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        local = self.root / 'local'
        local.mkdir()
        repo = Path(__file__).resolve().parents[1]
        self.remote = local / 'remote.sh'
        shutil.copy2(repo / 'local/remote.sh', self.remote)
        (self.root / 'server').mkdir()
        (self.root / 'rules').mkdir()
        shutil.copy2(repo / 'server/dns_priority.py', self.root / 'server/dns_priority.py')
        (self.root / 'Desktop').mkdir()
        self.calls = self.root / 'calls'
        self.env = dict(os.environ, HOME=str(self.root), PATH=str(self.root) + ':' + os.environ['PATH'],
                        CALLS=str(self.calls), SSH_CONNECTION='')
        self.stub(self.root / 'uname', 'echo Darwin')
        self.stub(local / 'install-clash-guard.sh', 'echo mac-install >> "$CALLS"')
        self.stub(self.root / 'ssh', '''
for last do :; done
echo "$last" >> "$CALLS"
case "$last" in
    "id -u") echo 0 ;;
    *"tar -xzf"*) cat >/dev/null ;;
    *"vps.py all") exit "${VERIFY_RC:-0}" ;;
    *"vps.py export") echo fixture ;;
    *"python3 -I - "*) cat >/dev/null; exit "${DNS_RC:-0}" ;;
esac''')

    def stub(self, file, body):
        file.write_text('#!/bin/sh\n' + body + '\n')
        file.chmod(0o755)

    def deploy(self, answers=None):
        args = [str(self.remote), 'tw', 'deploy', '--ip', '1.2.3.4']
        if answers is None:
            return subprocess.run(args, env=self.env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=10).returncode
        master, slave = pty.openpty()
        try:
            with subprocess.Popen(args, stdin=slave, stdout=slave, stderr=slave, env=self.env) as proc:
                os.write(master, answers.encode())
                return proc.wait(timeout=10)
        finally:
            os.close(master)
            os.close(slave)

    def test_interactive_choices_independent(self):
        for answers, dns, mac in [('\n\n', False, False), ('y\n\n', True, False),
                                  ('\ny\n', False, True), ('y\ny\n', True, True)]:
            with self.subTest(answers=answers):
                self.calls.write_text('')
                self.assertEqual(self.deploy(answers), 0)
                calls = self.calls.read_text()
                self.assertEqual('python3 -I - apply' in calls, dns)
                self.assertEqual('mac-install' in calls, mac)

    def test_failed_dns_does_not_skip_mac(self):
        self.env['DNS_RC'] = '1'
        self.assertEqual(self.deploy('y\n'), 0)
        self.assertIn('mac-install', self.calls.read_text())

    def test_noninteractive_skip(self):
        self.assertEqual(self.deploy(), 0)
        calls = self.calls.read_text()
        self.assertNotIn('python3 -I -', calls)
        self.assertNotIn('mac-install', calls)

    def test_failed_deploy_never_offers_options(self):
        self.env['VERIFY_RC'] = '7'
        self.assertEqual(self.deploy('y\ny\n'), 7)
        self.assertNotIn('python3 -I -', self.calls.read_text())
        self.assertNotIn('mac-install', self.calls.read_text())

    def test_ssh_session_leaves_mac_install_to_client(self):
        self.env['SSH_CONNECTION'] = 'fixture'
        self.assertEqual(self.deploy('\ny\n'), 0)
        self.assertNotIn('mac-install', self.calls.read_text())
