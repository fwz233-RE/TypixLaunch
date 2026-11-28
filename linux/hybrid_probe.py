#!/usr/bin/env python3
"""Bounded native Wayland probe. No shell, user text or device-node operations.

Verifies the Unix socket peer is the supervised compositor PID, receives registry
and sync events, binds output objects up to version four and seat version one,
and requires a CURRENT output mode. An optional connector and dimensions bind
readiness to the reviewed LCD. Post-handoff probes can require keyboard, pointer
and touch. No socket-exists/spawn-only READY is ever accepted.
"""
import argparse
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import time

HEADER = struct.Struct('<II')
LIMIT = 65536


def message(obj, opcode, data=b''):
    return HEADER.pack(obj, ((8 + len(data)) << 16) | opcode) + data


def wire_string(text):
    raw = text.encode('ascii') + b'\0'
    return struct.pack('<I', len(raw)) + raw + b'\0' * (-len(raw) % 4)


def probe(path, pid, need_input=False, expected_output=None, width=None, height=None,
          need_touch=False, need_pointer=False):
    path = Path(path)
    info = path.lstat()
    if path.is_symlink() or not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        return False
    deadline = time.monotonic() + 1.0
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        sock.connect(str(path))
        peer, uid, _gid = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if peer != pid or uid != os.getuid():
            return False
        sock.sendall(message(1, 1, struct.pack('<I', 2)) + message(1, 0, struct.pack('<I', 3)))
        pending, received, globals_ = bytearray(), 0, {}
        outputs, seats, objects = {}, {}, {}
        second_round = False
        roundtrip_id = None
        while time.monotonic() < deadline:
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            data = sock.recv(4096)
            if not data:
                return False
            received += len(data)
            if received > LIMIT:
                return False
            pending.extend(data)
            while len(pending) >= 8:
                obj, code = HEADER.unpack_from(pending)
                size, opcode = code >> 16, code & 0xffff
                if size < 8 or size > 8192 or size % 4:
                    return False
                if len(pending) < size:
                    break
                body = bytes(pending[8:size])
                del pending[:size]
                if obj == 1 and opcode == 0:  # wl_display.error
                    return False
                if obj == 2 and opcode == 0:
                    if len(body) < 12:
                        return False
                    name, length = struct.unpack_from('<II', body)
                    end = 8 + ((length + 3) & ~3)
                    if not 1 <= length <= 128 or end + 4 != len(body) or body[8 + length - 1] != 0:
                        return False
                    interface = body[8:8 + length - 1].decode('ascii')
                    if interface in ('wl_output', 'wl_seat'):
                        if len(globals_) >= 32:
                            return False
                        version = struct.unpack_from('<I', body, end)[0]
                        if version < 1:
                            return False
                        globals_[name] = (interface, version)
                if obj == 2 and opcode == 1 and len(body) == 4:  # global_remove
                    name = struct.unpack('<I', body)[0]
                    globals_.pop(name, None)
                    removed = objects.pop(name, None)
                    outputs.pop(removed, None)
                    seats.pop(removed, None)
                if obj == 3 and opcode == 0 and not second_round:
                    second_round = True
                    # Wayland new IDs must be allocated contiguously. Reserving
                    # 4 for a later sync while first binding 5 is a protocol error.
                    next_id = 4
                    for name, (interface, advertised) in globals_.items():
                        obj_id = next_id
                        next_id += 1
                        objects[name] = obj_id
                        if interface == 'wl_output':
                            outputs[obj_id] = {'name': None, 'mode': None}
                            version = min(advertised, 4)
                        else:
                            seats[obj_id] = 0
                            version = 1
                        payload = struct.pack('<I', name) + wire_string(interface) + struct.pack('<II', version, obj_id)
                        sock.sendall(message(2, 0, payload))
                    roundtrip_id = next_id
                    sock.sendall(message(1, 0, struct.pack('<I', roundtrip_id)))
                if obj in outputs and opcode == 1 and len(body) == 16:
                    flags, mode_width, mode_height, refresh = struct.unpack('<Iiii', body)
                    if flags & 1:
                        outputs[obj]['mode'] = (mode_width, mode_height, refresh)
                if obj in outputs and opcode == 4:  # wl_output.name, version 4
                    if len(body) < 8:
                        return False
                    length = struct.unpack_from('<I', body)[0]
                    if not 1 <= length <= 128 or len(body) != 4 + ((length + 3) & ~3) or body[3 + length] != 0:
                        return False
                    outputs[obj]['name'] = body[4:3 + length].decode('utf-8')
                if obj in seats and opcode == 0 and len(body) == 4:
                    seats[obj] = struct.unpack('<I', body)[0]
                if obj == roundtrip_id and opcode == 0:
                    current = any(value['mode'] is not None and
                                  all(n > 0 for n in value['mode']) and
                                  (expected_output is None or value['name'] == expected_output) and
                                  (width is None or value['mode'][0] == width) and
                                  (height is None or value['mode'][1] == height)
                                  for value in outputs.values())
                    keyboard = any(capabilities & 2 for capabilities in seats.values())
                    pointer = any(capabilities & 1 for capabilities in seats.values())
                    touch = any(capabilities & 4 for capabilities in seats.values())
                    return (current and (keyboard or not need_input) and
                            (pointer or not need_pointer) and (touch or not need_touch))
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--socket', required=True)
    parser.add_argument('--pid', required=True, type=int)
    parser.add_argument('--input', action='store_true')
    parser.add_argument('--pointer', action='store_true')
    parser.add_argument('--touch', action='store_true')
    parser.add_argument('--output')
    parser.add_argument('--width', type=int)
    parser.add_argument('--height', type=int)
    args = parser.parse_args(argv)
    try:
        return 0 if sys.platform == 'linux' and args.pid > 1 and probe(
            args.socket, args.pid, args.input, args.output, args.width, args.height,
            args.touch, args.pointer) else 1
    except (OSError, ValueError, struct.error):
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
