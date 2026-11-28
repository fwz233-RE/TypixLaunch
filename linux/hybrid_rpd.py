"""Contracts for the installed Raspberry Pi Desktop on Wayland (labwc).

The compositor and panel come from the Raspberry Pi Foundation's
rpd-wayland-core package. Readiness requires a real layer-shell surface to
configure, attach a non-null buffer, commit, and receive a frame callback on
DPI-1; a socket, process, or READY string is insufficient.
"""
import os
from pathlib import Path
import re
import stat

LABWC = '/usr/bin/labwc'
LAUNCHER = '/usr/bin/labwc-pi'
# labwc creates its own server socket with wl_display_add_socket_auto().
# Each graphical session gets a fresh private XDG_RUNTIME_DIR, so the first
# socket is deterministically wayland-0; WAYLAND_DISPLAY is overwritten by
# labwc for its autostart descendants.
SOCKET = 'wayland-0'
OUTPUT = 'DPI-1'
WIDTH, HEIGHT = 1024, 768
CONFIG_FILES = ('/etc/xdg/labwc/autostart', '/etc/xdg/labwc/environment',
                '/etc/xdg/labwc/rc.xml', '/usr/share/wayland-sessions/rpd-labwc.desktop')
AUTOSTART = ('/usr/bin/lwrespawn /usr/bin/pcmanfm-pi &\n'
             '/usr/bin/lwrespawn /usr/bin/wf-panel-pi &\n'
             '/usr/bin/kanshi &\n'
             '/usr/bin/lxsession-xdg-autostart\n')


def _trusted_file(path, executable=False):
    path = Path(path)
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('untrusted Raspberry Pi desktop ancestor')
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or
            executable and not info.st_mode & 0o111):
        raise ValueError('untrusted Raspberry Pi desktop file')
    return path


def validate_config():
    _trusted_file(LAUNCHER, executable=True)
    _trusted_file(LABWC, executable=True)
    autostart = _trusted_file(CONFIG_FILES[0]).read_text()
    if autostart != AUTOSTART:
        raise ValueError('reviewed Raspberry Pi labwc autostart required')
    for path in CONFIG_FILES[1:]:
        _trusted_file(path)
    for executable in ('/usr/bin/labwc', '/usr/bin/wf-panel-pi', '/usr/bin/pcmanfm-pi',
                       '/usr/bin/lxsession-xdg-autostart', '/usr/bin/lwrespawn', '/usr/bin/kanshi'):
        _trusted_file(executable, executable=True)


def process_identity(pid, executable, cgroup):
    if type(pid) is not int or pid <= 1 or not cgroup.startswith('/sys/fs/cgroup/'):
        return False
    try:
        root = Path('/proc') / str(pid)
        return (root.stat().st_uid == os.getuid() and
                os.readlink(root / 'exe') == executable and
                (root / 'cgroup').read_text().splitlines() == ['0::' + cgroup[len('/sys/fs/cgroup'):]])
    except OSError:
        return False


class LayerEvidence:
    """Evidence for the official Raspberry Pi panel layer, not a fake READY line."""
    LINE = re.compile(r'^\s*(?:\[\s*[0-9.]+\]\s*)?'
                      r'(?:\{[A-Za-z0-9 _.-]{1,64}\}\s*)?(?P<send>->\s*)?'
                      r'(?P<iface>[a-z][a-z0-9_]*)[#@](?P<id>\d+)\.'
                      r'(?P<method>[a-z_]+)\((?P<args>.*)\)\s*$')
    REQUIRED = frozenset(('panel', '$unfocus panel'))

    def __init__(self, output=OUTPUT, width=WIDTH, height=HEIGHT):
        self.expected = output, width, height
        self.pending = b''
        self.outputs, self.output_globals, self.xdg_outputs = {}, {}, {}
        self.layers, self.surfaces, self.frames = {}, {}, {}
        self.mapped = False
        self.failed = False

    def _forget(self, surface):
        self.surfaces.pop(surface, None)
        self.layers = {key: value for key, value in self.layers.items() if value != surface}
        self.frames = {key: value for key, value in self.frames.items() if value[0] != surface}

    def feed(self, data):
        if self.mapped or self.failed:
            return self.mapped
        self.pending += data
        if len(self.pending) > 65536:
            self.failed, self.pending = True, b''
            return False
        lines = self.pending.split(b'\n')
        self.pending = lines.pop()
        if len(self.pending) > 16384:
            self.failed = True
        for raw in lines:
            match = self.LINE.fullmatch(raw.decode('utf-8', 'replace'))
            if not match:
                continue
            iface, obj, method, args = match['iface'], match['id'], match['method'], match['args']
            send = bool(match['send'])
            if iface == 'wl_display' and method == 'error' and not send:
                self.failed = True
            if send and iface == 'wl_registry' and method == 'bind':
                output = re.fullmatch(r'\d+, "wl_output", \d+, new id (?:wl_output|\[unknown\])[#@](\d+)', args)
                if output:
                    self.output_globals[output[1]] = True
            if send and iface == 'zxdg_output_manager_v1' and method == 'get_xdg_output':
                xdg = re.fullmatch(r'new id zxdg_output_v1[#@](\d+), wl_output[#@](\d+)', args)
                if xdg:
                    self.xdg_outputs[xdg[1]] = xdg[2]
            if not send and iface == 'zxdg_output_v1' and method == 'name':
                if obj in self.xdg_outputs and re.fullmatch(r'"[A-Za-z0-9-]+"', args):
                    output_id = self.xdg_outputs[obj]
                    self.outputs.setdefault(output_id, {})['name'] = args[1:-1]
            if not send and iface == 'wl_output' and method == 'name':
                if obj in self.output_globals and re.fullmatch(r'"[A-Za-z0-9-]+"', args):
                    self.outputs.setdefault(obj, {})['name'] = args[1:-1]
            if not send and iface == 'wl_output' and method == 'mode':
                mode = re.fullmatch(r'(\d+), (\d+), (\d+), (\d+)', args)
                if mode and obj in self.output_globals and int(mode[1]) & 1:
                    self.outputs.setdefault(obj, {})['mode'] = int(mode[2]), int(mode[3])
            if not send and iface == 'wl_registry' and method == 'global_remove':
                removed = re.fullmatch(r'(\d+)', args)
                if removed:
                    output_id = removed[1]
                    self.output_globals.pop(output_id, None)
                    self.outputs.pop(output_id, None)
                    self.xdg_outputs = {key: value for key, value in self.xdg_outputs.items()
                                        if value != output_id}
                    for state in self.surfaces.values():
                        if state['output'] == output_id:
                            state['entered'] = False
            if send and iface == 'wl_output' and method == 'release':
                self.output_globals.pop(obj, None)
                self.outputs.pop(obj, None)
                self.xdg_outputs = {key: value for key, value in self.xdg_outputs.items()
                                    if value != obj}
                for state in self.surfaces.values():
                    if state['output'] == obj:
                        state['entered'] = False

            if send and iface == 'zwlr_layer_shell_v1' and method == 'get_layer_surface':
                layer = re.fullmatch(r'new id zwlr_layer_surface_v1[#@](\d+), wl_surface[#@](\d+), '
                                     r'wl_output[#@](\d+), (\d+), "([^"]*)"', args)
                if layer and layer[5] in self.REQUIRED:
                    self._forget(layer[2])
                    self.layers[layer[1]] = layer[2]
                    self.surfaces[layer[2]] = dict(namespace=layer[5], output=layer[3], serial=None,
                                                   ack=False, attached=False, entered=False,
                                                   generation=0, presented=False)
            surface = self.surfaces.get(self.layers.get(obj)) if iface == 'zwlr_layer_surface_v1' else None
            if surface is not None:
                if not send and method == 'configure':
                    cfg = re.fullmatch(r'(\d+), (\d+), (\d+)', args)
                    surface.update(serial=cfg[1] if cfg else None, ack=False, presented=False)
                    sid = self.layers[obj]
                    self.frames = {k: v for k, v in self.frames.items() if v[0] != sid}
                elif send and method == 'ack_configure':
                    surface['ack'] = surface['serial'] is not None and args == surface['serial']
                elif method in ('destroy', 'closed'):
                    self._forget(self.layers.get(obj))
            surface = self.surfaces.get(obj) if iface == 'wl_surface' else None
            if surface is not None:
                if not send and method in ('enter', 'leave') and args in (
                        'wl_output#' + surface['output'], 'wl_output@' + surface['output']):
                    surface['entered'] = method == 'enter'
                elif send and method == 'attach':
                    surface['attached'] = bool(re.fullmatch(r'wl_buffer[#@]\d+, -?\d+, -?\d+', args))
                    if not surface['attached']:
                        surface['presented'] = False
                        self.frames = {k: v for k, v in self.frames.items() if v[0] != obj}
                elif send and method == 'frame':
                    frame = re.fullmatch(r'new id wl_callback[#@](\d+)', args)
                    if frame:
                        self.frames[frame[1]] = (obj, surface['generation'] + 1, False)
                elif send and method == 'commit':
                    surface['generation'] += 1
                    valid = surface['ack'] and surface['attached']
                    self.frames = {k: (v[0], v[1], valid) if v[:2] == (obj, surface['generation']) else v
                                   for k, v in self.frames.items()}
                elif send and method == 'destroy':
                    self._forget(obj)
            if not send and iface == 'wl_callback' and method == 'done':
                frame = self.frames.pop(obj, None)
                if frame and frame[2] and frame[0] in self.surfaces:
                    self.surfaces[frame[0]]['presented'] = True
            if (max(map(len, (self.outputs, self.output_globals, self.xdg_outputs,
                              self.layers, self.surfaces))) > 64 or len(self.frames) > 256):
                self.failed = True
                break
        names = {surface['namespace'] for surface in self.surfaces.values()
                 if surface['presented'] and surface['entered'] and surface['attached'] and surface['ack'] and
                 surface['output'] in self.outputs}
        output_ok = any(value.get('name') == self.expected[0] and value.get('mode') == self.expected[1:]
                        for value in self.outputs.values())
        self.mapped = not self.failed and output_ok and bool(names & self.REQUIRED)
        if self.mapped or self.failed:
            self.pending = b''
        return self.mapped
