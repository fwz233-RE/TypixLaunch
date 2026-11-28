#!/usr/bin/env python3
"""Fixed US-keyboard bridge for ESP's bounded key encoding, not arbitrary evdev.

MixOS QMK suppresses normal USB HID reports: graphics therefore need this
explicit input path. Only an owned graphical session may call send(). /dev/uinput
access is an operator-provisioned permission, never granted by this module.
"""
import os
import re
import struct
import sys

# Linux input-event-codes.h; only this fixed set is enabled on the virtual device.
LETTERS = dict(zip('qwertyuiopasdfghjklzxcvbnm',
                   (16, 17, 18, 19, 20, 21, 22, 23, 24, 25,
                    30, 31, 32, 33, 34, 35, 36, 37, 38, 44, 45, 46, 47, 48, 49, 50)))
BASE = {**LETTERS, **dict(zip('1234567890', range(2, 12))),
        '-': 12, '=': 13, '[': 26, ']': 27, ';': 39, "'": 40,
        '`': 41, '\\': 43, ',': 51, '.': 52, '/': 53, ' ': 57}
SHIFTED = dict(zip('!@#$%^&*()_+{}:"~|<>?', '1234567890-=[];\'`\\,./'))
SPECIAL = {'A': 103, 'B': 108, 'C': 106, 'D': 105, 'H': 102, 'F': 107}
TILDE = {3: 111, 5: 104, 6: 109, 15: 63, 17: 64, 18: 65, 19: 66,
         20: 67, 21: 68, 23: 87, 24: 88}
MODIFIERS = (42, 56, 29)  # shift, alt, control
KEYS = set(BASE.values()) | set(SPECIAL.values()) | set(TILDE.values()) | set(MODIFIERS) | {1, 14, 15, 28, 59, 60, 61, 62}
EVENT = struct.Struct('@llHHi')  # native timeval, works on 32-bit and 64-bit Linux
UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_RELBIT = 0x40045564, 0x40045565, 0x40045566
UI_DEV_SETUP, UI_DEV_CREATE, UI_DEV_DESTROY = 0x405C5503, 0x5501, 0x5502
EV_KEY, EV_REL = 1, 2
REL_X, REL_Y = 0, 1
REL_HWHEEL, REL_WHEEL = 6, 8
REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES = 11, 12
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 272, 273, 274
POINTER_BUTTONS = (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE)
POINTER_REL = (REL_X, REL_Y, REL_WHEEL, REL_HWHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES)

# Private matrix-edge protocol; never accepts a caller-supplied evdev code.
# F2,row,col,down; FF,0,0 disarms, FF,0,1 arms at firmware all-up.
GAME_PREFIX = b'\xf2'
HOST_CONTROL_KEYS = {14, 111, *range(59, 69), 87, 88}
GAME_BASE = ('', '1234567890', '\tqwertyuiop', '\0asdfghjkl', '\0zxcvbnm;')
GAME_SYMBOLS = ('', '', '\0/?`~-_=+', '\0\0,.\\|[]{}', '\0\0\0\0<>\'\":')


def _game_mapping(row, col, contacts):
    """Latch each contact's fixed mapping at DOWN; modifiers never remap UP."""
    fn, sym = (3, 0) in contacts, (5, 0) in contacts
    if (row, col) in ((3, 0), (5, 0)):
        return ()
    if row == 4 and col in (0, 10):
        return (42,)
    if row == 5 and col in (1, 2):
        return (29 if col == 1 else 56,)
    if row == 5 and 3 <= col <= 7:
        # All five Space contacts form one press, including a locally claimed
        # Fn+Space. Releasing Fn must not turn an extra contact into game Space.
        for contact, keys in contacts.items():
            if contact[0] == 5 and 3 <= contact[1] <= 7:
                return keys
        return () if fn else (57,)
    if fn and row == 1 and col < 10:
        return (59 + col,)
    if fn and row == 2 and col >= 9:
        return (87 + col - 9,)
    if row == 1 and col == 10:
        return (111 if fn or sym else 14,)
    if row == 2 and col == 0:
        return (1 if fn else 15,)
    if row == 3 and col == 10:
        return (28,)
    if row == 4 and col == 9:
        return (104 if fn else 103,)
    if row == 5 and col >= 8:
        return (((102, 109, 107) if fn else (105, 108, 106))[col - 8],)
    char = GAME_BASE[row][col] if row < 5 and col < len(GAME_BASE[row]) else ''
    if sym and not fn and row < 5 and col < len(GAME_SYMBOLS[row]) and GAME_SYMBOLS[row][col] != '\0':
        char = GAME_SYMBOLS[row][col]
    if char in SHIFTED:
        return (42, BASE[SHIFTED[char]])
    return (BASE[char],) if char in BASE else ()


def _decode_key(data):
    """One complete mix_input.c logical key -> (evdev keycode, modifier bits)."""
    if not isinstance(data, bytes) or not 1 <= len(data) <= 24:
        raise ValueError('invalid graphical key length')
    mods = 0
    if data.startswith(b'\x1b['):
        text = data[2:].decode('ascii')
        match = re.fullmatch(r'(?:1;([1-8]))?([ABCDHF])', text)
        if match:
            return SPECIAL[match[2]], int(match[1] or 1) - 1
        match = re.fullmatch(r'(3|5|6|15|17|18|19|20|21|23|24)(?:;([1-8]))?~', text)
        if match:
            return TILDE[int(match[1])], int(match[2] or 1) - 1
        match = re.fullmatch(r'1;([1-8])([PQRS])', text)
        if match:
            return 59 + ord(match[2]) - ord('P'), int(match[1]) - 1
        match = re.fullmatch(r'32;([1-8])u', text)
        if match:
            return 57, int(match[1]) - 1
        raise ValueError('unsupported graphical key sequence')
    if len(data) == 3 and data[:2] == b'\x1bO' and data[2] in b'PQRS':
        return 59 + data[2] - ord('P'), 0
    if len(data) > 1 and data[0] == 27:
        mods, data = 2, data[1:]
    if len(data) != 1:
        raise ValueError('one graphical key per frame required')
    key = data[0]
    if key in (9, 10, 13, 27, 127):
        return {9: 15, 10: 28, 13: 28, 27: 1, 127: 14}[key], mods
    if key == 0:
        return 57, mods | 4
    if 1 <= key <= 26:
        return LETTERS[chr(key + 96)], mods | 4
    if 28 <= key <= 31:
        char = chr(key + 64)
        return (BASE[char], mods | 4) if char in BASE else (BASE[SHIFTED[char]], mods | 5)
    char = chr(key)
    if 'A' <= char <= 'Z':
        return LETTERS[char.lower()], mods | 1
    if char in SHIFTED:
        return BASE[SHIFTED[char]], mods | 1
    if char in BASE:
        return BASE[char], mods
    raise ValueError('unsupported graphical character')


def decode_key(data):
    key, modifiers = _decode_key(data)
    # Keep console reboot / VT switching / display-server kill chords out of
    # this application-only bridge; no power, SysRq or raw key API is exposed.
    if modifiers & 6 == 6 and key in {14, 111, *range(59, 69), 87, 88}:
        raise ValueError('reserved host-control chord')
    return key, modifiers


class UInputKeyboard:
    """Bounded keyboard and relative-pointer events on one uinput device.

    Logical send() retains the old complete press/release packet. Only the
    trusted game supervisor calls send_game(), which keeps real held state
    until the matching physical release or a lifecycle reset.
    """
    def __init__(self):
        self.fd = None
        self._created = False
        self._game_armed = False
        self._game_contacts = {}
        self._game_keys = set()
        self._held_buttons = set()
        self._wheel_v_rem = 0
        self._wheel_h_rem = 0

    def open(self):
        if self.fd is not None:
            raise RuntimeError('graphical keyboard already open')
        if sys.platform != 'linux':
            raise OSError('uinput requires Linux')
        import fcntl
        fd = os.open('/dev/uinput', os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_REL)
            for key in sorted(KEYS | set(POINTER_BUTTONS)):
                fcntl.ioctl(fd, UI_SET_KEYBIT, key)
            for relative in POINTER_REL:
                fcntl.ioctl(fd, UI_SET_RELBIT, relative)
            setup = struct.pack('=HHHH80sI', 6, 1, 1, 1, b'MixOS graphical keyboard', 0)
            fcntl.ioctl(fd, UI_DEV_SETUP, setup)
            fcntl.ioctl(fd, UI_DEV_CREATE)
            self._created = True
        except BaseException:
            if self._created:
                try:
                    fcntl.ioctl(fd, UI_DEV_DESTROY)
                except OSError:
                    pass
            os.close(fd)
            raise
        self.fd = fd

    def send(self, data):
        if self.fd is None:
            raise OSError('graphical keyboard unavailable')
        if self._game_armed:
            # A mixed logical packet could release a genuinely held modifier.
            self.release_game()
            raise ValueError('logical input cannot mix with physical game edges')
        key, modifiers = decode_key(data)
        held = [code for bit, code in enumerate(MODIFIERS) if modifiers & (1 << bit)]
        events = [(EV_KEY, code, 1) for code in held] + [(EV_KEY, key, 1), (0, 0, 0),
                                                       (EV_KEY, key, 0)]
        events += [(EV_KEY, code, 0) for code in reversed(held)] + [(0, 0, 0)]
        self._write_events(events)

    def release_game(self):
        """Disarm before writing; every lifecycle boundary requires fresh ARM."""
        keys, self._game_keys = self._game_keys, set()
        self._game_contacts.clear()
        self._game_armed = False
        if keys and self.fd is not None:
            self._write_events([(EV_KEY, key, 0) for key in sorted(keys)] + [(0, 0, 0)])

    def send_game(self, data):
        if self.fd is None:
            raise OSError('graphical keyboard unavailable')
        if (not isinstance(data, bytes) or len(data) != 4 or data[:1] != GAME_PREFIX or
                data[3] not in (0, 1) or
                not (data[1:3] == b'\xff\x00' or 1 <= data[1] <= 5 and data[2] < 11)):
            self.release_game()
            raise ValueError('invalid fixed game matrix edge')
        row, col, pressed = data[1:]
        if row == 0xff:
            self.release_game()
            self._game_armed = bool(pressed)
            return
        if not self._game_armed:
            raise ValueError('game keyboard needs an all-up arm boundary')
        contact = (row, col)
        if pressed:
            if contact in self._game_contacts:
                return  # A duplicate edge is never a repeat.
            keys = _game_mapping(row, col, self._game_contacts)
            candidate = self._game_keys | set(keys)
            # Check the entire held set, including when Ctrl/Alt is pressed
            # AFTER Delete/Fn. Suppress that contact until its physical UP.
            if {29, 56} <= candidate and HOST_CONTROL_KEYS & candidate:
                keys = ()
            self._game_contacts[contact] = keys
        else:
            self._game_contacts.pop(contact, None)
        keys = {key for codes in self._game_contacts.values() for key in codes}
        released, pressed_keys = self._game_keys - keys, keys - self._game_keys
        self._game_keys = keys
        # Shared Space/Shift/Sym mappings are reference-counted by contacts.
        events = [(EV_KEY, key, 0) for key in sorted(released)]
        events += [(EV_KEY, key, 1) for key in sorted(pressed_keys, key=lambda key: (key not in MODIFIERS, key))]
        if events:
            self._write_events(events + [(0, 0, 0)])

    def move(self, dx, dy):
        if type(dx) is not int or type(dy) is not int or abs(dx) > 4096 or abs(dy) > 4096:
            raise ValueError('invalid bounded pointer motion')
        if dx or dy:
            self._write_events([(EV_REL, REL_X, dx), (EV_REL, REL_Y, dy), (0, 0, 0)])

    def click(self, *, right=False, middle=False):
        button = BTN_MIDDLE if middle else (BTN_RIGHT if right else BTN_LEFT)
        self._write_events([(EV_KEY, button, 1), (0, 0, 0),
                            (EV_KEY, button, 0), (0, 0, 0)])

    def set_button(self, button, pressed):
        if button not in POINTER_BUTTONS or type(pressed) is not bool:
            raise ValueError('invalid bounded pointer button state')
        if pressed:
            if button in self._held_buttons:
                return
            self._held_buttons.add(button)
        else:
            if button not in self._held_buttons:
                return
            self._held_buttons.discard(button)
        self._write_events([(EV_KEY, button, 1 if pressed else 0), (0, 0, 0)])

    def release_buttons(self):
        buttons, self._held_buttons = self._held_buttons, set()
        self._wheel_v_rem = 0
        self._wheel_h_rem = 0
        if buttons and self.fd is not None:
            self._write_events([(EV_KEY, btn, 0) for btn in sorted(buttons)] + [(0, 0, 0)])

    def scroll(self, v120=0, h120=0):
        if (type(v120) is not int or type(h120) is not int or
                abs(v120) > 4096 or abs(h120) > 4096):
            raise ValueError('invalid bounded pointer scroll')
        events = []
        if v120:
            events.append((EV_REL, REL_WHEEL_HI_RES, v120))
            self._wheel_v_rem += v120
            detents = int(self._wheel_v_rem / 120)
            if detents:
                self._wheel_v_rem -= detents * 120
                events.append((EV_REL, REL_WHEEL, detents))
        if h120:
            events.append((EV_REL, REL_HWHEEL_HI_RES, h120))
            self._wheel_h_rem += h120
            detents = int(self._wheel_h_rem / 120)
            if detents:
                self._wheel_h_rem -= detents * 120
                events.append((EV_REL, REL_HWHEEL, detents))
        if events:
            self._write_events(events + [(0, 0, 0)])

    def _write_events(self, events):
        if self.fd is None:
            raise OSError('graphical input unavailable')
        packet = b''.join(EVENT.pack(0, 0, *event) for event in events)
        try:
            if os.write(self.fd, packet) != len(packet):
                raise OSError('short graphical input write')
        except OSError:
            # Destroying the device prevents a short write from sticking keys
            # or buttons. Relative events have no persistent state.
            self.close()
            raise

    def close(self):
        keys, self._game_keys = self._game_keys, set()
        buttons, self._held_buttons = self._held_buttons, set()
        self._wheel_v_rem = 0
        self._wheel_h_rem = 0
        self._game_contacts.clear()
        self._game_armed = False
        if self.fd is None:
            return
        import fcntl
        fd, self.fd = self.fd, None
        created, self._created = self._created, False
        try:
            released = sorted(keys | buttons)
            if released:
                # Best effort only: device destruction is the final release
                # guarantee even after a short/nonblocking write failure.
                packet = b''.join(EVENT.pack(0, 0, EV_KEY, key, 0) for key in released)
                try:
                    os.write(fd, packet + EVENT.pack(0, 0, 0, 0, 0))
                except OSError:
                    pass
            if created:
                fcntl.ioctl(fd, UI_DEV_DESTROY)
        finally:
            os.close(fd)
