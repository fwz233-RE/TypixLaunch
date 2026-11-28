"""Offline deployment and shared SSH regression checks; never contacts a device."""
import base64
import io
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import deploy_apps
import remote
import stage_hybrid_host
import usb_gadget


class DeploymentTests(unittest.TestCase):
    def test_archive_contains_complete_host_and_no_removed_features(self):
        self.assertEqual(deploy_apps.DAEMON_FILES, stage_hybrid_host.FILES)
        with tarfile.open(fileobj=io.BytesIO(deploy_apps.build_archive()), mode='r:gz') as archive:
            names = set(archive.getnames())
            self.assertEqual({n for n in names if n.startswith('daemon/')},
                             {'daemon/' + n for n in stage_hybrid_host.FILES})
            self.assertIn('daemon/audio.py', names)
            self.assertIn('polkit/50-mixos-network.rules', names)
            self.assertFalse(any(n.startswith(('apps/', 'launchers/', 'units/', 'power/')) for n in names))
            self.assertFalse(any('hybrid_services' in n or 'hybrid_power' in n for n in names))

    def test_installer_keeps_data_and_does_not_reinstall_removed_features(self):
        script = deploy_apps.install_script('/tmp/host stage')
        for token in ('aiserver', 'litert', 'sudoers', 'power-cycle', 'rsync', 'rm -', '/apps/'):
            self.assertNotIn(token, script)
        self.assertIn("'/tmp/host stage'/daemon/audio.py", script)
        self.assertIn('mixosd.py --help', script)
        with self.assertRaises(ValueError):
            deploy_apps.install_script('/tmp/stage', enable=True)

    def test_no_daemon_archive_and_installer_agree(self):
        with tarfile.open(fileobj=io.BytesIO(deploy_apps.build_archive(False)), mode='r:gz') as archive:
            self.assertFalse(any(n.startswith('daemon/') for n in archive.getnames()))
        self.assertNotIn('systemctl restart mixosd', deploy_apps.install_script('/tmp/stage', daemon=False))


class RemoteTests(unittest.TestCase):
    def test_script_and_payload_use_separate_channels(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = remote.Remote('example.invalid', 'pi', 'test-secret', Path(tmp))
            done = subprocess.CompletedProcess([], 0, b' ok\n', b'')
            with mock.patch.object(remote.subprocess, 'run', return_value=done) as run:
                self.assertEqual(channel.text('cat > /tmp/test', data=b'payload'), 'ok')
            args, kwargs = run.call_args
            self.assertEqual(kwargs['input'], b'payload')
            self.assertNotIn('test-secret', repr(args))
            self.assertIn(base64.b64encode(b'cat > /tmp/test').decode(), args[0][-1])

    def test_transfer_resumes_at_remote_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source'
            source.write_bytes(b'abcdefgh')
            channel = mock.Mock()
            channel.text.side_effect = ['3', '3', '6']
            remote.send(channel, source, '/tmp/file', 8, block=3)
            self.assertEqual([c.kwargs['data'] for c in channel.run.call_args_list], [b'def', b'gh'])

    def test_transport_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = remote.Remote('example.invalid', 'pi', 'test-only', Path(tmp))
            with mock.patch.object(remote.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, b'', b'failed')):
                with self.assertRaisesRegex(RuntimeError, 'failed'):
                    channel.run('true')

    def test_usb_arrangements_remain_available(self):
        self.assertIn('Host', usb_gadget.describe({'dr_mode': 'host', 'esp32': '1'}))
        self.assertIn('Device', usb_gadget.describe({'dr_mode': 'peripheral', 'esp32': '0'}))


if __name__ == '__main__':
    unittest.main()
