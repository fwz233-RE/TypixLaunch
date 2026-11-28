"""Shared password SSH transport and resumable file transfer for deployment tools."""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
import shlex
import subprocess
import time

BLOCK = 4 << 20
CHUNK = 1 << 20


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(CHUNK), b''):
            h.update(block)
    return h.hexdigest()


def human_time(seconds: float) -> str:
    if seconds < 90:
        return f'{seconds:.0f}s'
    if seconds < 5400:
        return f'{seconds / 60:.0f} min'
    return f'{seconds / 3600:.1f} h'


class Remote:
    """A password-authenticated SSH channel that never puts a secret in argv."""

    def __init__(self, host: str, user: str, password: str, temporary: Path):
        helper = temporary / ('askpass.cmd' if os.name == 'nt' else 'askpass.sh')
        helper.write_text('@echo off\necho %MIXOS_SSH_PASSWORD%\n' if os.name == 'nt' else
                          '#!/bin/sh\nprintf "%s\\n" "$MIXOS_SSH_PASSWORD"\n')
        helper.chmod(0o700)
        self.env = dict(os.environ, MIXOS_SSH_PASSWORD=password, SSH_ASKPASS=str(helper),
                        SSH_ASKPASS_REQUIRE='force',
                        DISPLAY=os.environ.get('DISPLAY') or 'unused:0')
        self.target = f'{user}@{host}'
        self.options = ['-o', 'StrictHostKeyChecking=accept-new',
                        '-o', 'PreferredAuthentications=password',
                        '-o', 'PubkeyAuthentication=no',
                        '-o', 'NumberOfPasswordPrompts=1',
                        '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=8']

    def run(self, script: str, *, data: bytes | None = None, timeout: int = 120,
            check: bool = True) -> subprocess.CompletedProcess:
        """Encode the script in argv, preserving stdin for payloads and sudo."""
        encoded = base64.b64encode(script.encode()).decode()
        command = 'bash -c "$(printf %s ' + encoded + ' | base64 -d)"'
        result = subprocess.run(['ssh', '-T'] + self.options + [self.target, command],
                                env=self.env, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=timeout)
        if check and result.returncode:
            raise RuntimeError(f'Remote command failed ({result.returncode}): '
                               f'{result.stderr.decode("utf-8", "replace")[-400:]}')
        return result

    def text(self, script: str, **kwargs) -> str:
        return self.run(script, **kwargs).stdout.decode('utf-8', 'replace').strip()


def remote_size(remote: Remote, path: str) -> int:
    answer = remote.text(f'stat -c %s {shlex.quote(path)} 2>/dev/null || echo 0')
    try:
        return int(answer.split()[0])
    except (ValueError, IndexError):
        return 0


def send(remote: Remote, source: Path, destination: str, total: int,
         block: int = BLOCK) -> None:
    """Append block by block, continuing from whatever already arrived."""
    have = remote_size(remote, destination)
    if have > total:
        print('  the device has more bytes than the source; removing and starting over')
        remote.run(f'rm -f {shlex.quote(destination)}')
        have = 0
    if have:
        print(f'  resuming at {have / 1e6:,.0f} MB of {total / 1e6:,.0f} MB')
    started, sent_now = time.monotonic(), 0
    with source.open('rb') as handle:
        handle.seek(have)
        while have < total:
            chunk = handle.read(block)
            if not chunk:
                break
            actual = remote_size(remote, destination)
            if actual != have:
                print(f'  device holds {actual:,} bytes, expected {have:,}; resynchronising')
                have = actual
                if have > total:
                    remote.run(f'rm -f {shlex.quote(destination)}')
                    have = 0
                handle.seek(have)
                continue
            remote.run(f'cat >> {shlex.quote(destination)}', data=chunk,
                       timeout=max(300, len(chunk) // 20000))
            have += len(chunk)
            sent_now += len(chunk)
            elapsed = time.monotonic() - started
            rate = sent_now / max(elapsed, 1e-6)
            remaining = (total - have) / max(rate, 1.0)
            print(f'  {have / 1e6:,.0f} / {total / 1e6:,.0f} MB  '
                  f'{rate / 1e6:,.2f} MB/s  about {human_time(remaining)} left', flush=True)
