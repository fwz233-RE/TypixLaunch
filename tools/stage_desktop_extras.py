#!/usr/bin/env python3
"""Stage/install fixed game entries and managed Weston desktop/IME settings.

Package installation is explicit and separate. This installer never changes the
operator profile, service, boot files, partitions or physical display ownership.
All overwritten files are backed up; a failed apply restores those exact files.
"""
import argparse
import configparser
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
# The official Raspberry Pi labwc session is installed and selected by
# deploy_rpd_desktop.py; this installer only owns app entries and Weston
# configuration used by non-desktop application sessions.
FILES = {
    'mixos-doom.desktop': ('/usr/local/share/mixos/applications/mixos-doom.desktop', 0o644),
    'retroarch.desktop': ('/usr/local/share/mixos/applications/retroarch.desktop', 0o644),
    'mixos-desktop.desktop': ('/usr/local/share/mixos/applications/mixos-desktop.desktop', 0o644),
    'retroarch.cfg': ('/etc/mixos/retroarch.cfg', 0o644),
}

# Weston 14 (inspected target: 14.0.2; also checked 10/12)
# clients/desktop-shell.c: panel_configure() fixes a horizontal
# panel at 32 logical pixels; panel_resize_handler() advances each launcher by
# 32 pixels; panel_launcher_redraw_handler() paints the PNG at its native size,
# without scaling or clipping to the launcher's allocation. A 48px (or larger)
# package icon therefore overlaps its neighbours regardless of output scale.
# https://raw.githubusercontent.com/wayland-mirror/weston/14.0/clients/desktop-shell.c
# Read-only target inspection: terminal 24x24; files/browser/editor 48x48;
# RetroArch 256x256. Only private panel copies are resized, never package files.
PANEL_ICON_SIZE = 24
PANEL_ICON_ROOT = '/usr/local/share/mixos/weston-icons'
LAUNCHERS = (
    ('terminal', '/usr/share/weston/terminal.png',
     '/usr/bin/lxterminal --no-remote --command=/bin/sh'),
    ('files', '/usr/share/icons/hicolor/48x48/actions/fm-new.png',
     '/usr/bin/pcmanfm --profile=mixos-desktop-v3'),
    ('chromium', '/usr/share/icons/hicolor/48x48/apps/chromium.png',
     '/usr/bin/chromium --ozone-platform=wayland --enable-wayland-ime --start-maximized --no-first-run'),
    ('mousepad', '/usr/share/icons/hicolor/48x48/apps/org.xfce.mousepad.png',
     '/usr/bin/mousepad --disable-server'),
    ('retroarch', '/usr/share/libretro/assets/xmb/monochrome/png/retroarch.png',
     '/usr/bin/retroarch --config=/etc/mixos/retroarch.cfg'),
)


def panel_icon_path(name):
    return PANEL_ICON_ROOT + '/' + name + '-24.png'


def normalize_panel_icon(data):
    """Fit package artwork in a transparent 24px PNG, never changing the source."""
    # Pillow is already used by the Linux application catalog. Keep the import
    # lazy so staging remains stdlib-only; a missing decoder fails before apply.
    try:
        from PIL import Image
    except ImportError as exc:
        raise ValueError('installed python3-pil required for panel icons') from exc
    if len(data) > 8 * 1024 * 1024:
        raise ValueError('oversized panel icon file')
    with Image.open(io.BytesIO(data), formats=('PNG',)) as source:
        width, height = source.size
        if width < 1 or height < 1 or width * height > 4 * 1024 * 1024:
            raise ValueError('oversized panel icon dimensions')
        if getattr(source, 'is_animated', False):
            raise ValueError('static panel icon required')
        icon = source.convert('RGBA')
    # Pillow 9.0 on some Linux targets predates the Resampling enum.
    resampling = getattr(Image, 'Resampling', Image)
    icon.thumbnail((PANEL_ICON_SIZE, PANEL_ICON_SIZE), resampling.LANCZOS)
    canvas = Image.new('RGBA', (PANEL_ICON_SIZE, PANEL_ICON_SIZE), (0, 0, 0, 0))
    # Do not pass the image as its own mask: that would apply alpha twice.
    canvas.paste(icon, ((PANEL_ICON_SIZE - icon.width) // 2,
                       (PANEL_ICON_SIZE - icon.height) // 2))
    output = io.BytesIO()
    canvas.save(output, format='PNG')
    return output.getvalue(), (width, height)


def panel_icon_targets():
    """Prepare every icon before writes; include outputs in backup/rollback."""
    targets, details = {}, {}
    for name, source_name, _ in LAUNCHERS:
        source = Path(source_name)
        if not source.is_file() or source.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('missing or oversized package panel icon: ' + source_name)
        data = source.read_bytes()
        try:
            normalized, size = normalize_panel_icon(data)
        except (OSError, ValueError) as exc:
            raise ValueError('invalid package panel icon: ' + source_name) from exc
        target = panel_icon_path(name)
        targets[Path(target)] = (normalized, 0o644)
        details[target] = dict(source=source_name, source_size=list(size),
                               source_sha256=hashlib.sha256(data).hexdigest(),
                               size=[PANEL_ICON_SIZE, PANEL_ICON_SIZE],
                               sha256=hashlib.sha256(normalized).hexdigest())
    return targets, details


def weston_configs(original):
    config = configparser.ConfigParser(interpolation=None, strict=False)
    config.read_string(original)
    if config.get('output', 'name') != 'DPI-1' or config.get('output', 'scale') != '2':
        raise ValueError('inspected DPI-1 two-times-scaled output required')
    if not config.has_section('input-method'):
        config.add_section('input-method')
    config.set('input-method', 'path', '/usr/bin/fcitx5')
    normal = io.StringIO()
    config.write(normal, space_around_delimiters=False)
    if not config.has_section('shell'):
        config.add_section('shell')
    # Keep application/chrome sizing on the 3.2-inch display unchanged.
    # Launcher overlap is fixed with bounded PNGs, not a global scale change.
    config.set('output', 'scale', '2')
    config.set('shell', 'panel-position', 'top')
    config.set('shell', 'locking', 'false')
    # No wallpaper is needed; Weston paints the explicit opaque background.
    config.remove_option('shell', 'background-image')
    config.remove_option('shell', 'background-type')
    config.set('shell', 'background-color', '0xffe8edf3')
    config.set('shell', 'panel-color', '0xff334155')
    config.set('shell', 'clock-format', 'minutes-24h')
    desktop = io.StringIO()
    config.write(desktop, space_around_delimiters=False)
    for name, _, command in LAUNCHERS:
        desktop.write('\n[launcher]\nicon=' + panel_icon_path(name) + '\npath=' + command + '\n')
    return normal.getvalue(), desktop.getvalue()


def browser_config(normal):
    """Full-output browser without fractional client/compositor scale conflict."""
    config = configparser.ConfigParser(interpolation=None, strict=False)
    config.read_string(normal)
    if config.get('output', 'name') != 'DPI-1' or config.get('output', 'scale') != '2':
        raise ValueError('inspected DPI-1 two-times-scaled base required')
    config.set('output', 'scale', '1')
    config.set('core', 'shell', 'kiosk-shell.so')
    config.set('shell', 'panel-position', 'none')
    output = io.StringIO()
    config.write(output, space_around_delimiters=False)
    return output.getvalue()


def stage(output):
    output.mkdir(parents=True, exist_ok=False)
    hashes = {}
    for name in FILES:
        source = ROOT / 'linux' / ('applications/' + name if name.endswith('.desktop') else name)
        # Every fixed payload is text. Linux shebang arguments must never
        # retain Windows CRLF (python receives "-I\\r" and exits with status 2).
        data = source.read_bytes().replace(b'\r\n', b'\n')
        (output / name).write_bytes(data)
        hashes[name] = hashlib.sha256(data).hexdigest()
    shutil.copyfile(__file__, output / 'stage_desktop_extras.py')
    (output / 'manifest.json').write_text(json.dumps(hashes, indent=2) + '\n')
    return {'stage': str(output), 'hashes': hashes}


def safe_path(path):
    return not any(p.is_symlink() for p in (path, *path.parents))


def put(path, data, mode, owner=(0, 0)):
    if not safe_path(path):
        raise ValueError('symlink destination refused')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.mixos-extra-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(name, mode)
        os.chown(name, *owner)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def install(source, backup):
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise ValueError('explicit root install on inspected Linux target required')
    if 'Compute Module 5' not in Path('/proc/device-tree/model').read_text():
        raise ValueError('inspected CM5 required')
    for executable in ('/usr/bin/fcitx5', '/usr/bin/retroarch', '/usr/games/chocolate-doom',
                       '/usr/bin/pcmanfm', '/usr/bin/lxterminal'):
        if not os.access(executable, os.X_OK):
            raise ValueError('required package not installed: ' + executable)
    if not Path('/usr/share/games/doom/freedoom1.wad').is_file():
        raise ValueError('freely distributable Freedoom data is missing')
    manifest = json.loads((source / 'manifest.json').read_text())
    if set(manifest) != set(FILES):
        raise ValueError('fixed payload required')
    targets = {}
    for name, (target, mode) in FILES.items():
        data = (source / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != manifest[name]:
            raise ValueError('payload digest mismatch: ' + name)
        targets[Path(target)] = (data, mode)
    icons, icon_details = panel_icon_targets()
    targets.update(icons)
    normal, desktop = weston_configs(Path('/etc/mixos/weston.ini').read_text())
    targets[Path('/etc/mixos/weston.ini')] = (normal.encode(), 0o644)
    targets[Path('/etc/mixos/weston-desktop.ini')] = (desktop.encode(), 0o644)
    targets[Path('/etc/mixos/weston-browser.ini')] = (browser_config(normal).encode(), 0o644)
    if (backup.parent != Path('/var/lib/mixos-hybrid-repair') or
            not backup.name.startswith('extras-') or backup.exists() or not safe_path(backup)):
        raise ValueError('fresh fixed-root backup directory required')
    for path in targets:
        if not safe_path(path) or (path.exists() and not path.is_file()):
            raise ValueError('unsafe target: ' + str(path))
    backup.mkdir(parents=True, mode=0o700)
    previous = {}
    for index, path in enumerate(targets):
        if path.exists():
            info = path.stat()
            name = 'original-%02d' % index
            data = path.read_bytes()
            (backup / name).write_bytes(data)
            previous[str(path)] = dict(file=name, mode=stat.S_IMODE(info.st_mode),
                                       uid=info.st_uid, gid=info.st_gid,
                                       sha256=hashlib.sha256(data).hexdigest())
        else:
            previous[str(path)] = None
    receipt = dict(state='prepared', originals=previous, launcher_icons=icon_details,
                   physical_screen_verified=False)
    record = backup / 'result.json'
    record.write_text(json.dumps(receipt, indent=2) + '\n')
    changed = []
    try:
        for path, (data, mode) in targets.items():
            put(path, data, mode)
            changed.append(path)
        receipt.update(state='installed', hashes={str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in targets})
        record.write_text(json.dumps(receipt, indent=2) + '\n')
        return receipt
    except BaseException as exc:
        for path in reversed(changed):
            old = previous[str(path)]
            if old is None:
                path.unlink(missing_ok=True)
            else:
                put(path, (backup / old['file']).read_bytes(), old['mode'], (old['uid'], old['gid']))
        receipt.update(state='rolled-back', error=str(exc))
        record.write_text(json.dumps(receipt, indent=2) + '\n')
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    make = sub.add_parser('stage')
    make.add_argument('--output', type=Path, required=True)
    apply = sub.add_parser('install')
    apply.add_argument('--backup', type=Path, required=True)
    args = parser.parse_args()
    result = stage(args.output) if args.command == 'stage' else install(Path(__file__).resolve().parent, args.backup)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
