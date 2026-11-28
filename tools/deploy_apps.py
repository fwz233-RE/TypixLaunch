#!/usr/bin/env python3
"""Deploy the Linux control host, graphical helpers and network authorization.

Archive construction and --print-script are offline. Installation updates the
host modules and profile examples, then checks imports before restarting mixosd.
Existing application data and device cleanup are handled separately.
"""
from __future__ import annotations

import argparse
import getpass
import io
import os
from pathlib import Path
import shlex
import sys
import tarfile
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from remote import Remote
from stage_hybrid_host import FILES as DAEMON_FILES

ROOT = Path(__file__).resolve().parents[1]
POLKIT = 'linux/50-mixos-network.rules'
FAN_UDEV = 'linux/72-mixos-fan.rules'
PROFILES = ('cm4.json', 'cm5.json', 'weston.ini.example', 'hybrid.conf.example', 'uinput.rules.example')
PROFILE_DIR = ROOT / 'linux/profiles'
DAEMON_SERVICE = 'mixosd.service'
DAEMON_DIR = '/opt/mixos/linux'
SKIP_DIRECTORIES = {'__pycache__', '.pytest_cache'}
SKIP_SUFFIXES = {'.pyc', '.pyo', '.orig', '.rej'}
TEXT_SUFFIXES = {'.py', '.sh', '.service', '.rules', '.txt', '.json', '.md',
                 '.desktop', '.example', '.ini', '.conf'}


def interesting(path: Path) -> bool:
    return not any(part in SKIP_DIRECTORIES for part in path.parts) and path.suffix not in SKIP_SUFFIXES


def payload(name: str, data: bytes) -> bytes:
    if Path(name).suffix in TEXT_SUFFIXES or not Path(name).suffix:
        return data.replace(b'\r\n', b'\n')
    return data


def build_archive(daemon: bool = True) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        def add(source: Path, name: str, mode: int = 0o644) -> None:
            data = payload(name, source.read_bytes())
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), mode, int(time.time())
            archive.addfile(info, io.BytesIO(data))
        if daemon:
            for name in DAEMON_FILES:
                add(ROOT / 'linux' / name, f'daemon/{name}')
        for profile in PROFILES:
            add(PROFILE_DIR / profile, f'profiles/{profile}')
        add(ROOT / POLKIT, 'polkit/' + Path(POLKIT).name)
        add(ROOT / FAN_UDEV, 'udev/' + Path(FAN_UDEV).name)
    return buffer.getvalue()


def install_script(stage: str, enable: bool = False, daemon: bool = True, profile: str = 'cm4') -> str:
    if profile not in ('cm4', 'cm5'):
        raise ValueError('unknown hardware profile')
    if enable:
        raise ValueError('AI service deployment has been removed')
    stage = shlex.quote(stage)
    lines = [
        'set -eu',
        "backup=/var/backups/mixos-host-$(date -u +%Y%m%dT%H%M%SZ)",
        'install -d -m 0755 /var/backups',
        'install -d -m 0755 "$backup"',
        f'if test -d {DAEMON_DIR}; then cp -a {DAEMON_DIR} "$backup/linux"; fi',
        'if test -d /etc/mixos; then cp -a /etc/mixos "$backup/mixos-config"; fi',
        f'install -d -m 0755 {DAEMON_DIR}/profiles /etc/polkit-1/rules.d /etc/udev/rules.d',
        f'install -m 0644 {stage}/profiles/* {DAEMON_DIR}/profiles/',
        f'install -m 0644 {stage}/polkit/50-mixos-network.rules /etc/polkit-1/rules.d/50-mixos-network.rules',
        f'install -m 0644 {stage}/udev/72-mixos-fan.rules /etc/udev/rules.d/72-mixos-fan.rules',
    ]
    if daemon:
        for name in DAEMON_FILES:
            lines.append(f'install -m 0644 {stage}/daemon/{name} {DAEMON_DIR}/{name}')
    lines += [
        'udevadm control --reload-rules && udevadm trigger --subsystem-match=hwmon --subsystem-match=thermal || true',
        'systemctl daemon-reload',
        'systemctl reload polkit || systemctl restart polkit || true',
    ]
    if daemon:
        lines += [f'( cd {DAEMON_DIR} && python3 -B mixosd.py --help >/dev/null )',
                  f'systemctl restart {DAEMON_SERVICE}']
    return '\n'.join(lines) + '\n'


def report(remote: Remote) -> None:
    checks = {
        'daemon': f'systemctl is-active {DAEMON_SERVICE}',
        'network policy': 'test -f /etc/polkit-1/rules.d/50-mixos-network.rules && echo installed || echo missing',
        'audio capture': 'arecord -l 2>/dev/null',
    }
    for label, command in checks.items():
        answer = remote.text(command + ' || true', check=False).strip() or '-'
        print(f'  {label:18} {answer[:120]}')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='192.168.1.22')
    parser.add_argument('--user', default='pi')
    parser.add_argument('--profile', choices=('cm4', 'cm5'), default='cm4', help='hardware profile for validation')
    parser.add_argument('--check-only', action='store_true')
    parser.add_argument('--no-daemon', action='store_true', help='skip host module updates and restart')
    parser.add_argument('--print-script', action='store_true', help='print installer without connecting')
    args = parser.parse_args()
    daemon = not args.no_daemon
    script = install_script('/home/pi/mixos-install', daemon=daemon, profile=args.profile)
    if args.print_script:
        print(script)
        return 0
    archive = None if args.check_only else build_archive(daemon)
    password = os.environ.get('MIXOS_SSH_PASSWORD') or getpass.getpass(f'{args.user}@{args.host} password: ')
    if not password:
        raise SystemExit('No password supplied; set MIXOS_SSH_PASSWORD or type one.')
    with tempfile.TemporaryDirectory(prefix='mixos-host-') as temporary:
        remote = Remote(args.host, args.user, password, Path(temporary))
        if args.check_only:
            report(remote)
            return 0
        home = remote.text('printf "%s" "$HOME"')
        stage = f'{home}/mixos-install'
        remote.run(f'mkdir -p {shlex.quote(stage)} && tar -xzf - -C {shlex.quote(stage)}',
                   data=archive, timeout=300)
        script = install_script(stage, daemon=daemon, profile=args.profile)
        remote.run(f'cat > {shlex.quote(stage)}/install.sh', data=script.encode('utf-8'))
        result = remote.run(f'sudo -S -p "" bash {shlex.quote(stage)}/install.sh',
                            data=(password + '\n').encode('utf-8'), timeout=600, check=False)
        if result.returncode:
            raise SystemExit('Installation failed:\n' + result.stderr.decode('utf-8', 'replace')[-1500:])
        report(remote)
    return 0


if __name__ == '__main__':
    sys.exit(main())
