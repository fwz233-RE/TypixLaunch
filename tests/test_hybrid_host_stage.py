"""Offline staging checks; never install, SSH or manage services."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('stage_hybrid_host', ROOT / 'tools/stage_hybrid_host.py')
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)


class HybridHostStageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'linux').mkdir()
        for name in host.FILES:
            (self.root / 'linux' / name).write_bytes(b'# fixture\r\nVALUE = 1\r\n')
        self.output = self.root / 'stage'

    def test_stage_exact_modules_without_os_policy_or_application_data(self):
        result = host.stage(self.root, self.output)
        self.assertEqual(set(result['files']), set(host.FILES))
        self.assertEqual({p.name for p in self.output.iterdir()}, {*host.FILES, 'install.py', 'manifest.json'})
        data, manifest = host.checked_files(self.output)
        self.assertEqual(result, manifest)
        self.assertTrue(all(b'\r' not in body for body in data.values()))
        with self.assertRaisesRegex(ValueError, 'already exists'):
            host.stage(self.root, self.output)

    def test_real_stage_imports_without_checkout_or_site_packages(self):
        host.stage(ROOT, self.output)
        data, _ = host.checked_files(self.output)
        self.assertTrue({'desktop_icons.py', 'hybrid_icons.py', 'hybrid_controls.py'} <= data.keys())
        code = (
            'import importlib,pathlib,sys; '
            'root=pathlib.Path(sys.argv[1]).resolve(); sys.path.insert(0,str(root)); '
            'modules=[importlib.import_module(n) for n in sys.argv[2:]]; '
            'assert all(pathlib.Path(m.__file__).resolve().parent == root for m in modules); '
            'print("staged imports verified")'
        )
        result = subprocess.run(
            [sys.executable, '-I', '-B', '-S', '-c', code, str(self.output),
             *(Path(name).stem for name in host.FILES)],
            cwd=self.output, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('staged imports verified', result.stdout)

    def test_general_app_archive_contains_the_same_complete_host(self):
        spec = importlib.util.spec_from_file_location('deploy_apps_stage_test', ROOT / 'tools/deploy_apps.py')
        deploy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(deploy)
        self.assertEqual(set(deploy.DAEMON_FILES), set(host.FILES))
        with tarfile.open(fileobj=io.BytesIO(deploy.build_archive()), mode='r:gz') as archive:
            actual = {m.name for m in archive.getmembers() if m.name.startswith('daemon/')}
            self.assertEqual(actual, {'daemon/' + name for name in host.FILES})
            for name in host.FILES:
                self.assertEqual(archive.extractfile('daemon/' + name).read(),
                                 (ROOT / 'linux' / name).read_bytes().replace(b'\r\n', b'\n'))
        script = deploy.install_script('/tmp/staged-host', False)
        for name in ('desktop_icons.py', 'hybrid_icons.py', 'hybrid_controls.py'):
            self.assertIn('/tmp/staged-host/daemon/' + name, script)

    def test_modified_module_refused_before_install(self):
        host.stage(self.root, self.output)
        (self.output / 'mixosd.py').write_text('raise RuntimeError()')
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            host.checked_files(self.output)

    def test_manifest_may_not_expand_install_set(self):
        host.stage(self.root, self.output)
        path = self.output / 'manifest.json'
        manifest = json.loads(path.read_text())
        manifest['files']['../../etc/sudoers'] = '0' * 64
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, 'manifest/files'):
            host.checked_files(self.output)

    def test_nonlinux_install_refused_without_touching_services(self):
        with patch.object(host.sys, 'platform', 'win32'), patch.object(host.subprocess, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'sudo'):
                host.install(self.output, '/var/lib/mixos-hybrid-repair/host-test')
            run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
