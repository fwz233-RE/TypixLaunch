"""Bounded startup evidence from a supervised native Wayland client's debug pipe.

This observes a configured xdg toplevel attaching and committing a real buffer,
then requires its frame callback from the compositor before accepting readiness.
It does not claim that a human saw the physical display. No client log is kept
once mapped; key events and subsequent user content must never be logged here.
Both libwayland '#' and older '@' object notation are supported.
"""
import re


class WindowEvidence:
    def __init__(self):
        self.pending = b''
        self.surfaces = {}
        self.toplevels = set()
        self.server_configures = {}
        self.configured = set()
        self.attached = set()
        self.committed = set()
        self.frames = {}
        self.mapped = False

    def feed(self, data):
        if self.mapped:
            return True
        self.pending = (self.pending + data)[-16384:]
        lines = self.pending.split(b'\n')
        self.pending = lines.pop()
        for raw in lines:
            line = raw.decode('utf-8', 'replace')
            match = re.search(r'get_xdg_surface\(new id xdg_surface[#@](\d+), wl_surface[#@](\d+)\)', line)
            if match and len(self.surfaces) < 64:
                self.surfaces[match[1]] = match[2]
            match = re.search(r'xdg_surface[#@](\d+)\.get_toplevel\(new id xdg_toplevel[#@]\d+\)', line)
            if match and match[1] in self.surfaces:
                self.toplevels.add(match[1])
            match = re.search(r'xdg_surface[#@](\d+)\.configure\((\d+)\)', line)
            if match and match[1] in self.toplevels:
                self.server_configures[match[1]] = match[2]
            match = re.search(r'xdg_surface[#@](\d+)\.ack_configure\((\d+)\)', line)
            if match and self.server_configures.get(match[1]) == match[2]:
                self.configured.add(self.surfaces[match[1]])
            match = re.search(r'wl_surface[#@](\d+)\.attach\(([^,]+),', line)
            if match and match[1] in self.configured:
                if re.fullmatch(r'wl_buffer[#@]\d+', match[2]):
                    self.attached.add(match[1])
                else:
                    self.attached.discard(match[1])
                    self.committed.discard(match[1])
            match = re.search(r'wl_surface[#@](\d+)\.frame\(new id wl_callback[#@](\d+)\)', line)
            if match and match[1] in self.configured and len(self.frames) < 128:
                self.frames[match[2]] = match[1]
            match = re.search(r'wl_surface[#@](\d+)\.commit\(\)', line)
            if match and match[1] in self.attached:
                self.committed.add(match[1])
            match = re.search(r'(wl_surface|xdg_surface)[#@](\d+)\.destroy\(\)', line)
            if match:
                surface = match[2] if match[1] == 'wl_surface' else self.surfaces.pop(match[2], None)
                self.attached.discard(surface)
                self.committed.discard(surface)
                self.configured.discard(surface)
                self.frames = {key: value for key, value in self.frames.items() if value != surface}
                if match[1] == 'xdg_surface':
                    self.toplevels.discard(match[2])
                    self.server_configures.pop(match[2], None)
            match = re.search(r'wl_callback[#@](\d+)\.done\(\d+\)', line)
            if match and self.frames.pop(match[1], None) in self.committed:
                # The server has processed and presented this surface's frame;
                # a client's queued commit alone does not prove that.
                self.mapped = True
                self.pending = b''
                return True
        return False
