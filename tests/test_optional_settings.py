"""Offline checks for DNS rollback and macOS guard transitions."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'server'), str(ROOT / 'local/clash-guard')]
import control
import dns_priority as dns
import keeper


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        for redirect in (contextlib.redirect_stdout, contextlib.redirect_stderr):
            self.enter(redirect(io.StringIO()))

    def enter(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value


class DNS(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.resolv = self.dir / 'resolv.conf'
        self.interfaces = self.dir / 'interfaces'
        self.state = self.dir / 'private/dns-priority.json'
        self.dropin = self.dir / 'resolved.conf.d/dns.conf'
        self.original = '# local\nsearch example.test\nnameserver 8.8.8.8\noptions rotate timeout:3\n'
        self.resolv.write_text(self.original)
        self.resolv.chmod(0o640)
        self.enter(patch.multiple(dns, RESOLV=self.resolv, INTERFACES=self.interfaces,
                                  DROPIN=self.dropin, STATE=self.state))
        # Real atomic file replacement in the temporary tree; no root ownership needed.
        self.enter(patch.object(os, 'fchown'))
        self.enter(patch.object(dns, 'active', return_value=False))
        self.fetch_ok = True
        self.restarts = 0
        self.enter(patch.object(dns, 'command', side_effect=self.command))

    def command(self, *args):
        if args[0] == 'ip':
            return '[{"dev":"eth0"}]'
        if args[0] == 'curl':
            self.assertIn('--noproxy', args)
            return '@font-face {}' if self.fetch_ok else 'service unavailable'
        if args == ('systemctl', 'restart', 'systemd-resolved'):
            self.restarts += 1
            return ''
        if args == ('resolvectl', 'dns'):
            return 'Global: 1.1.1.1 8.8.8.8\n' if self.dropin.exists() else 'Global:\n'
        if args == ('resolvectl', 'domain'):
            return 'Global: ~.\n' if self.dropin.exists() else 'Global:\n'
        self.fail(args)

    def test_static_roundtrip_and_noop(self):
        stanza = self.dir / 'links/uplink'
        stanza.parent.mkdir()
        self.interfaces.write_text('source links/*\n')
        before = 'iface eth0 inet static\n dns-nameservers 8.8.8.8 # uplink\niface eth1 inet static\n dns-nameservers 10.0.0.1\n'
        stanza.write_text(before)
        dns.change('apply')
        self.assertEqual(dns.servers(self.resolv.read_text()), dns.SERVERS)
        self.assertIn('options timeout:3', self.resolv.read_text())
        self.assertEqual(stanza.read_text(), before.replace('8.8.8.8', '1.1.1.1 8.8.8.8'))
        backup = self.state.read_bytes()
        dns.change('apply')
        self.assertEqual(self.state.read_bytes(), backup)
        dns.change('restore')
        self.assertEqual(self.resolv.read_text(), self.original)
        self.assertEqual(self.resolv.stat().st_mode & 0o777, 0o640)
        self.assertEqual(stanza.read_text(), before)
        dns.change('restore')

    def test_failed_verification_restores_immediately(self):
        self.fetch_ok = False
        with self.assertRaises(ValueError):
            dns.change('apply')
        self.assertEqual(self.resolv.read_text(), self.original)
        self.assertFalse(self.state.exists())

    def test_existing_order_without_backup(self):
        before = 'search example.test\nnameserver 1.1.1.1\nnameserver 8.8.8.8\n'
        self.resolv.write_text(before)
        dns.change('apply')
        self.assertEqual(self.resolv.read_text(), before)
        self.assertFalse(self.state.exists())

    def test_external_changes_preserved(self):
        dns.change('apply')
        self.resolv.write_text('nameserver 10.4.0.1\n')
        with self.assertRaises(ValueError):
            dns.change('restore')
        self.assertEqual(self.resolv.read_text(), 'nameserver 10.4.0.1\n')
        self.assertTrue(self.state.exists())

    def test_dhcp_or_unknown_symlink_untouched(self):
        self.interfaces.write_text('iface eth0 inet dhcp\n')
        with self.assertRaises(ValueError):
            dns.change('apply')
        self.assertEqual(self.resolv.read_text(), self.original)
        self.resolv.unlink()
        self.resolv.symlink_to(self.interfaces)
        with self.assertRaises(ValueError):
            dns.change('apply')
        self.assertTrue(self.resolv.is_symlink())
        self.assertFalse(self.state.exists())

    def test_resolver_restart_failure_restarts_with_original_config(self):
        commands = self.command
        attempts = []
        def fail_first_restart(*args):
            if args == ('systemctl', 'restart', 'systemd-resolved'):
                attempts.append(self.dropin.exists())
                if len(attempts) == 1:
                    raise subprocess.CalledProcessError(1, args)
            return commands(*args)
        with patch.object(dns, 'backend', return_value='resolved'):
            with patch.object(dns, 'command', side_effect=fail_first_restart):
                with self.assertRaises(subprocess.CalledProcessError):
                    dns.change('apply')
        self.assertEqual(attempts, [True, False])
        self.assertFalse(self.state.exists())

    def test_resolved_rollback_and_retry(self):
        with patch.object(dns, 'backend', return_value='resolved'), patch.object(dns, 'active', return_value=True):
            self.fetch_ok = False
            with self.assertRaises(ValueError):
                dns.change('apply')
            self.assertEqual(self.restarts, 2)
            self.assertFalse(self.dropin.exists())
            self.fetch_ok = True
            dns.change('apply')
            dns.change('apply')
            self.assertEqual(self.restarts, 3)
            dns.change('restore')
            self.assertEqual(self.restarts, 4)
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.resolv.read_text(), self.original)


class Guard(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.base = self.dir / 'bundle'
        self.base.mkdir()
        self.run = self.dir / 'run'
        self.run.mkdir()
        self.job = self.dir / 'test.plist'
        self.parked = self.base / 'disabled-job.plist'
        self.disabled = self.base / 'disabled'
        self.disabled.touch()
        (self.base / self.job.name).write_text('template')
        self.enter(patch.multiple(control, BASE=self.base, JOB=self.job, DISABLED=self.disabled, PARKED=self.parked))
        self.enter(patch.multiple(keeper, BASE=self.base, RUN=self.run))
        self.loaded = False
        self.ready = True
        self.rules = ''
        self.tables = ''
        self.enabled = False
        self.fail_bootstrap = False
        self.enter(patch.object(control, 'launch', side_effect=self.launch))
        self.enter(patch.object(keeper, 'tunnel_ready', side_effect=lambda: self.ready))
        self.enter(patch.object(keeper, 'call', side_effect=self.call))

    def launch(self, cmd, *args, **kwargs):
        if cmd == 'bootstrap':
            if self.fail_bootstrap:
                raise RuntimeError('bootstrap failure')
            self.loaded = True
        if cmd == 'bootout':
            self.loaded = False
        if cmd == 'print' and not self.loaded:
            return subprocess.CompletedProcess([], 113, '', 'Could not find service')
        return subprocess.CompletedProcess([], 0, '  state = running\n' if cmd == 'print' else '', '')

    def call(self, *args, **kwargs):
        out = ''
        if args[0] == '/usr/bin/python3':
            {'sync': keeper.sync, 'release': keeper.release}[args[-1]]()
        elif args[1:] == ('-s', 'rules'):
            out = 'anchor "com.apple/*" all'
        elif args[1:] == ('-s', 'info'):
            out = 'Status: Enabled' if self.enabled else 'Status: Disabled'
        elif args[1:] == ('-E',):
            self.enabled, out = True, 'Token: 123'
        elif args[1:] == ('-X', '123'):
            self.enabled = False
        elif args[1:3] == ('-a', keeper.ANCHOR):
            op = args[3:]
            if op == ('-s', 'rules'):
                out = self.rules
            elif op == ('-s', 'Tables'):
                out = self.tables
            elif op[0] == '-t':
                out = self.tables
            elif op[0] == '-f':
                self.rules = '"cg4" "cg6" ' + str(op[1])
                self.tables = 'local addresses'
            elif op == ('-F', 'rules'):
                self.rules = ''
            elif op == ('-F', 'Tables'):
                self.tables = ''
            else:
                self.fail(args)
        else:
            self.fail(args)
        return subprocess.CompletedProcess([], 0, out, '')

    def test_on_again_repair_and_off_again(self):
        self.assertTrue(control.status())
        control.start()
        self.assertTrue(self.loaded and self.enabled and self.job.exists())
        self.assertFalse(self.disabled.exists())
        control.start()
        self.rules = ''
        self.assertFalse(control.status())
        keeper.sync()
        self.assertTrue(control.status())
        self.ready = False
        keeper.sync()
        self.assertIn('closed.pf', self.rules)
        self.assertTrue(control.status())
        control.stop()
        control.stop()
        self.assertTrue(self.disabled.exists() and self.parked.exists())
        self.assertFalse(self.loaded or self.enabled or self.job.exists())
        self.assertTrue(control.status())

    def test_decline_closed_mode(self):
        self.ready = False
        with patch.object(sys.stdin, 'isatty', return_value=True), patch('builtins.input', return_value=''):
            control.start()
        self.assertTrue(self.disabled.exists())
        self.assertFalse(self.loaded)

    def test_explicit_closed_mode(self):
        self.ready = False
        with patch.object(sys.stdin, 'isatty', return_value=True), patch('builtins.input', return_value='y'):
            control.start()
        self.assertIn('closed.pf', self.rules)
        self.assertTrue(control.status())

    def test_bootstrap_failure_keeps_previous_state(self):
        self.fail_bootstrap = True
        with self.assertRaises(RuntimeError):
            control.start()
        self.assertTrue(self.disabled.exists())
        self.assertFalse(self.loaded or self.enabled or self.job.exists())


if __name__ == '__main__':
    unittest.main()
