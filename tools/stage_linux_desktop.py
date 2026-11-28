#!/usr/bin/env python3
"""Explicit, backed-up target configuration for the inspected TypixDeck CM5.

No firmware/boot/partition/keyboard changes. Installs only staged daemon files,
an ordinary-user graphical profile and narrow uinput/Goodix authorizations.
Run stage locally; run install with explicit sudo on the inspected target.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

import stage_hybrid_host as host

SERIAL = '/dev/serial/by-id/usb-TypixDeck_TypixDeck_UAC+CDC_TD0720-if03'
PROFILE = {'version': 1, 'profile': 'cm5', 'serial_device': SERIAL,
           'display': {'backend': 'weston-drm', 'runtime_dir': '/run/mixos',
                       'weston_config': '/etc/mixos/weston.ini', 'cgroup': True, 'touch': True,
                       'drm_device': '/dev/dri/by-path/platform-1f00148000.dpi-card',
                       'drm_driver': 'drm-rp1-dpi', 'output': 'DPI-1', 'width': 1024, 'height': 768}}
TOUCH_COMMAND = '/usr/bin/timeout -s TERM -k 0.2s 2s /usr/bin/python3 -I /opt/mixos/linux/hybrid_touch.py '
TOUCH_NODE = '/sys/firmware/devicetree/base/i2c@0/ft6236@5d'
TOUCH_CONFIG = {'version': 2, 'touch_node': TOUCH_NODE, 'touch_address': '005d'}
CONFIGS = {
    '/etc/mixos/profile.json': (json.dumps(PROFILE, indent=2) + '\n', 0o644),
    '/etc/mixos/display-hardware.json': (json.dumps(TOUCH_CONFIG) + '\n', 0o644),
    '/etc/mixos/weston.ini': (
        '[core]\nidle-time=0\nrequire-input=false\nxwayland=false\n'
        '[keyboard]\nkeymap_layout=us\n[output]\nname=DPI-1\nmode=current\nscale=2\n'
        '[shell]\npanel-position=none\nlocking=false\nanimation=none\n'
        'startup-animation=none\nclose-animation=none\nbackground-color=0xff11151c\n', 0o644),
    '/etc/sudoers.d/mixos-touch': (
        '# Only the fixed, kernel-verified GT911 bind/unbind, with a root timeout.\n'
        'pi ALL=(root) NOPASSWD: ' + TOUCH_COMMAND + 'bind, ' + TOUCH_COMMAND + 'unbind\n', 0o440),
    '/etc/udev/rules.d/70-mixos-uinput.rules': (
        '# The existing ordinary mixosd service account only.\n'
        'SUBSYSTEM=="misc", KERNEL=="uinput", OWNER="pi", MODE="0600", OPTIONS+="static_node=uinput"\n', 0o644),
    '/etc/udev/rules.d/71-mixos-touchpad.rules': (
        '# Only the inspected i2c@0/ft6236@5d Goodix event, independent of bus number.\n'
        '# mixosd grabs it exclusively via EVIOCGRAB while in touchpad mode, and\n'
        '# releases the grab in direct-touch mode or when mixosd is not running.\n'
        'SUBSYSTEM=="input", KERNEL=="event*", '
        'DEVPATH=="/devices/platform/i2c@0/i2c-*/*-005d/input/input*/event*", '
        'ATTRS{name}=="*Goodix Capacitive TouchScreen", '
        'OWNER="pi", GROUP="input", MODE="0660"\n', 0o644),
    '/etc/systemd/system/mixosd.service.d/60-linux-desktop.conf': (
        '[Unit]\nAfter=user@1000.service\nWants=user@1000.service\n\n'
        '[Service]\nRuntimeDirectory=mixos\nRuntimeDirectoryMode=0700\nDelegate=yes\n'
        'KillMode=control-group\nTimeoutStopSec=8\nNoNewPrivileges=no\nEnvironment=LIBSEAT_BACKEND=seatd\n'
        'ExecStart=\nExecStart=/usr/bin/python3 /opt/mixos/linux/mixosd.py --device ' + SERIAL +
        ' --shell /bin/bash --profile /etc/mixos/profile.json\n', 0o644),
}


def run(argv, timeout=30):
    return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=timeout)


def safe_path(path):
    return not any(p.is_symlink() for p in (path, *path.parents))


def put(path, data, mode=0o644, owner=(0, 0)):
    path = Path(path)
    if not safe_path(path):
        raise ValueError('symlink destination refused: ' + str(path))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    fd, name = tempfile.mkstemp(prefix='.desktop-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, mode)
        os.chown(name, *owner)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def stage(root, output):
    host.stage(root, output)
    shutil.copyfile(__file__, output / 'desktop_install.py')
    shutil.copyfile(Path(__file__).with_name('stage_hybrid_host.py'), output / 'stage_hybrid_host.py')
    return {'stage': str(output), 'host_manifest': json.loads((output / 'manifest.json').read_text()),
            'configuration_paths': list(CONFIGS)}


def install(directory, backup):
    import pwd
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise ValueError('explicit root installation required on target Linux')
    if 'Compute Module 5' not in Path('/proc/device-tree/model').read_text():
        raise ValueError('this profile is only for the already inspected CM5 hardware')
    if run(['/usr/bin/systemctl', 'show', 'mixosd.service', '-p', 'User', '--value']).stdout.strip() != 'pi':
        raise ValueError('existing ordinary pi service required')
    run(['/usr/bin/systemctl', 'is-active', '--quiet', 'seatd.service'])
    if not Path(SERIAL).exists() or not Path(PROFILE['display']['drm_device']).exists():
        raise ValueError('inspected serial/DRM device identity missing')
    matches = [p for p in Path('/sys/bus/i2c/devices').glob('*-005d')
               if str((p / 'of_node').resolve()) == TOUCH_NODE]
    if (len(matches) != 1 or
            b'goodix,gt911' not in (matches[0] / 'of_node/compatible').read_bytes().split(b'\0')):
        raise ValueError('exact inspected touchscreen device-tree identity is not present')
    data, manifest = host.checked_files(directory)
    targets = {str(host.TARGET / name): (body, 0o644) for name, body in data.items()}
    targets.update({path: (text.encode(), mode) for path, (text, mode) in CONFIGS.items()})
    if (backup.parent != Path('/var/lib/mixos-hybrid-repair') or
            not backup.name.startswith('desktop-') or backup.exists() or not safe_path(backup)):
        raise ValueError('fresh desktop-* backup required under /var/lib/mixos-hybrid-repair')
    for path in map(Path, targets):
        if not safe_path(path) or (path.exists() and not path.is_file()):
            raise ValueError('unsafe existing destination: ' + str(path))
    # Validate all executable imports and sudoers syntax BEFORE changing service.
    with tempfile.TemporaryDirectory(prefix='mixos-desktop-check-') as tmp:
        os.chmod(tmp, 0o755)
        for name, body in data.items():
            p = Path(tmp) / name
            p.write_bytes(body)
            p.chmod(0o644)
        smoke = 'import sys; sys.path.insert(0,' + repr(tmp) + '); ' + host.SMOKE
        entries = json.loads(run(['/usr/sbin/runuser', '-u', 'pi', '--', '/usr/bin/python3', '-B', '-c', smoke]).stdout)
        if not {'foot', 'chromium', 'org.xfce.mousepad', 'pcmanfm'} <= set(entries):
            raise ValueError('required real GUI desktop applications are missing')
        sudoers = Path(tmp) / 'sudoers'
        sudoers.write_text(CONFIGS['/etc/sudoers.d/mixos-touch'][0])
        sudoers.chmod(0o440)
        run(['/usr/sbin/visudo', '-c', '-f', str(sudoers)])
    backup.mkdir(parents=True, mode=0o700)
    backup.parent.chmod(0o700)
    originals = {}
    for index, path in enumerate(map(Path, targets)):
        if path.exists():
            info = path.stat()
            body = path.read_bytes()
            name = 'original-%02d' % index
            (backup / name).write_bytes(body)
            originals[str(path)] = {'file': name, 'uid': info.st_uid, 'gid': info.st_gid,
                                    'mode': stat.S_IMODE(info.st_mode), 'sha256': hashlib.sha256(body).hexdigest()}
        else:
            originals[str(path)] = None
    device = Path('/dev/uinput')
    info = device.stat()
    old_device = (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
    active = subprocess.run(['/usr/bin/systemctl', 'is-active', '--quiet', 'mixosd.service']).returncode == 0
    receipt = {'schema': 'mixos-real-desktop-install/v1', 'state': 'prepared', 'manifest': manifest,
               'original_active': active, 'originals': originals, 'uinput_original': old_device,
               'staged_apps': entries, 'physical_click_verified': False}
    def save():
        (backup / 'result.json').write_text(json.dumps(receipt, indent=2) + '\n')
    save()
    changed = []
    try:
        run(['/usr/bin/systemctl', 'stop', 'mixosd.service'])
        for path, (body, mode) in targets.items():
            put(path, body, mode)
            changed.append(path)
        run(['/usr/sbin/visudo', '-c', '-f', '/etc/sudoers.d/mixos-touch'])
        run(['/usr/bin/udevadm', 'control', '--reload-rules'])
        # This kernel provides uinput as an unloaded module; /dev/uinput may
        # already be a static node without any sysfs/udev device behind it.
        receipt['uinput_module_was_loaded'] = Path('/sys/module/uinput').exists()
        run(['/usr/sbin/modprobe', 'uinput'])
        run(['/usr/bin/udevadm', 'trigger', '--action=change', '/sys/class/misc/uinput'])
        run(['/usr/bin/udevadm', 'settle', '--timeout=5'])
        if device.stat().st_uid != pwd.getpwnam('pi').pw_uid or stat.S_IMODE(device.stat().st_mode) != 0o600:
            raise ValueError('private uinput permission was not applied')
        run(['/usr/bin/systemctl', 'daemon-reload'])
        if active:
            run(['/usr/bin/systemctl', 'start', 'mixosd.service'])
            run(['/usr/bin/systemctl', 'is-active', '--quiet', 'mixosd.service'])
        code = 'import sys; sys.path.insert(0,"/opt/mixos/linux"); ' + host.SMOKE
        receipt['installed_apps'] = json.loads(run(['/usr/sbin/runuser', '-u', 'pi', '--', '/usr/bin/python3', '-B', '-c', code]).stdout)
        receipt['installed_hashes'] = {path: hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in targets}
        receipt['service'] = run(['/usr/bin/systemctl', 'show', 'mixosd.service', '-p', 'ActiveState',
                                  '-p', 'SubState', '-p', 'Delegate', '-p', 'ExecMainStatus', '-p', 'NRestarts']).stdout
        receipt['state'] = 'installed'
        save()
        return receipt
    except BaseException as exc:
        subprocess.run(['/usr/bin/systemctl', 'stop', 'mixosd.service'], timeout=15)
        for path in reversed(changed):
            previous = originals[path]
            if previous is None:
                Path(path).unlink(missing_ok=True)
            else:
                put(path, (backup / previous['file']).read_bytes(), previous['mode'],
                    (previous['uid'], previous['gid']))
        run(['/usr/bin/udevadm', 'control', '--reload-rules'])
        os.chown(device, old_device[0], old_device[1])
        os.chmod(device, old_device[2])
        run(['/usr/bin/systemctl', 'daemon-reload'])
        if active:
            run(['/usr/bin/systemctl', 'start', 'mixosd.service'])
        receipt.update(state='rolled-back', error=str(exc))
        save()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    make = sub.add_parser('stage')
    make.add_argument('--output', type=Path, required=True)
    apply = sub.add_parser('install')
    apply.add_argument('--backup', type=Path, required=True)
    args = parser.parse_args()
    result = (stage(Path(__file__).resolve().parents[1], args.output) if args.command == 'stage'
              else install(Path(__file__).resolve().parent, args.backup))
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
