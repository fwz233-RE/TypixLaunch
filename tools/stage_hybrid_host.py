#!/usr/bin/env python3
"""Stage a narrow, backed-up Linux protocol-host repair, never change OS policy.

Local stage construction does not contact devices. On Linux, install is an
explicit root operation: only the named daemon modules are replaced. The
existing service, launchers, app data, profiles, boot target and permissions are
left alone. An ordinary-user import/registry smoke test must pass before stop.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

FILES = ('mixosd.py', 'protocol.py', 'netctl.py', 'serial_transport.py',
         'hybrid_probe.py', 'audio.py', 'hybrid_input.py',
         'desktop_catalog.py', 'desktop_icons.py', 'hybrid_icons.py', 'hybrid_controls.py',
         'hybrid_fan.py', 'hybrid_session.py', 'hybrid_child.py', 'hybrid_touch.py',
         'hybrid_display.py', 'hybrid_window.py', 'hybrid_touchpad.py', 'hybrid_rpd.py')
SERVICE = 'mixosd.service'
TARGET = Path('/opt/mixos/linux')
# Keep the receipt's JSON list shape; an unconfigured GUI catalog may be empty.
# Resolve the built-in shell without starting a session.
SMOKE = (
    "import json,mixosd; r=mixosd.DesktopRegistry(); r.refresh(); "
    "assert all(e.mode == 1 for e in r.entries); "
    "assert not ({e.id for e in r.entries} & {'notes','translate','weston-flower'}); "
    "assert mixosd.resolve_app('shell', '/bin/bash', '/usr/local/lib/mixos/apps') "
    "== ['/bin/bash','-i']; "
    "print(json.dumps([e.id for e in r.entries]))"
)


def stage(root, output):
    root, output = Path(root), Path(output)
    if output.exists():
        raise ValueError('stage already exists; keep prior evidence')
    output.mkdir(parents=True)
    records = {}
    for name in FILES:
        data = (root / 'linux' / name).read_bytes().replace(b'\r\n', b'\n')
        (output / name).write_bytes(data)
        records[name] = hashlib.sha256(data).hexdigest()
    shutil.copyfile(__file__, output / 'install.py')
    manifest = {'schema': 'mixos-hybrid-host-repair/v1', 'files': records}
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return manifest


def checked_files(directory):
    directory = Path(directory)
    manifest = json.loads((directory / 'manifest.json').read_text())
    if manifest.get('schema') != 'mixos-hybrid-host-repair/v1' or set(manifest.get('files', {})) != set(FILES):
        raise ValueError('unexpected repair manifest/files')
    result = {}
    for name in FILES:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError('expected regular staged module: ' + name)
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != manifest['files'][name]:
            raise ValueError('staged hash mismatch: ' + name)
        compile(data, name, 'exec')
        result[name] = data
    return result, manifest


def install(directory, backup):
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise ValueError('install requires explicit sudo on the target Linux host')
    # Hold immutable byte snapshots before changing the daemon, not paths that
    # the uploading user could later swap while root copies them.
    data, manifest = checked_files(directory)
    for path in (TARGET, *TARGET.parents):
        if path.is_symlink():
            raise ValueError('target path may not contain symlinks')
    backup = Path(backup)
    if backup.parent != Path('/var/lib/mixos-hybrid-repair') or not backup.name.startswith('host-'):
        raise ValueError('backup must be a new host-* directory in /var/lib/mixos-hybrid-repair')
    if backup.exists() or any(p.is_symlink() for p in (backup, *backup.parents)):
        raise ValueError('backup exists or has unsafe path')
    run = lambda args: subprocess.run(args, check=True, capture_output=True, text=True, timeout=30)
    user = run(['/usr/bin/systemctl', 'show', SERVICE, '--property=User', '--value']).stdout.strip()
    if not user or user == 'root' or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in user):
        raise ValueError('ordinary existing service user required')
    original_active = subprocess.run(['/usr/bin/systemctl', 'is-active', '--quiet', SERVICE]).returncode == 0
    backup.mkdir(parents=True, mode=0o700)
    os.chmod(backup.parent, 0o700)
    originals = {}
    for name in FILES:
        path = TARGET / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError('unsafe existing target: ' + name)
        if path.exists():
            shutil.copy2(path, backup / name)
            st = path.stat()
            originals[name] = {'uid': st.st_uid, 'gid': st.st_gid, 'mode': st.st_mode & 0o777}
        else:
            originals[name] = None
    receipt = {'schema': 'mixos-hybrid-host-install/v1', 'manifest': manifest,
               'service_user': user, 'original_active': original_active,
               'originals': originals, 'state': 'prepared'}
    def save():
        (backup / 'result.json').write_text(json.dumps(receipt, indent=2) + '\n')
    save()
    with tempfile.TemporaryDirectory(prefix='mixos-host-smoke-') as smoke:
        os.chmod(smoke, 0o755)
        for name, body in data.items():
            p = Path(smoke) / name
            p.write_bytes(body)
            os.chmod(p, 0o644)
        run(['/usr/sbin/runuser', '-u', user, '--', '/usr/bin/python3', '-B', str(Path(smoke) / 'mixosd.py'), '--help'])
        code = 'import sys; sys.path.insert(0,' + repr(smoke) + '); ' + SMOKE
        receipt['staged_registry'] = json.loads(run(['/usr/sbin/runuser', '-u', user, '--', '/usr/bin/python3', '-B', '-c', code]).stdout)
    def put(path, body, owner=(0, 0), mode=0o644):
        fd, tmp = tempfile.mkstemp(prefix='.hybrid-repair-', dir=TARGET)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.chown(tmp, *owner)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    changed = []
    try:
        run(['/usr/bin/systemctl', 'stop', SERVICE])
        for name, body in data.items():
            put(TARGET / name, body)
            changed.append(name)
        code = 'import sys; sys.path.insert(0,' + repr(str(TARGET)) + '); ' + SMOKE
        receipt['installed_registry'] = json.loads(run(['/usr/sbin/runuser', '-u', user, '--', '/usr/bin/python3', '-B', '-c', code]).stdout)
        if original_active:
            run(['/usr/bin/systemctl', 'start', SERVICE])
            run(['/usr/bin/systemctl', 'is-active', '--quiet', SERVICE])
        receipt['state'] = 'installed'
        save()
    except BaseException as exc:
        for name in reversed(changed):
            meta = originals[name]
            if meta is None:
                (TARGET / name).unlink()
            else:
                put(TARGET / name, (backup / name).read_bytes(), (meta['uid'], meta['gid']), meta['mode'])
        if original_active:
            run(['/usr/bin/systemctl', 'start', SERVICE])
        receipt.update(state='rolled-back', error=str(exc))
        save()
        raise
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    make = commands.add_parser('stage')
    make.add_argument('--output', required=True, type=Path)
    apply = commands.add_parser('install')
    apply.add_argument('--backup', required=True, type=Path)
    args = parser.parse_args()
    result = stage(Path(__file__).resolve().parents[1], args.output) if args.command == 'stage' else install(Path(__file__).resolve().parent, args.backup)
    print(json.dumps(result, indent=2))
