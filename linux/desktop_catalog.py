"""Bounded, root-trusted Linux desktop catalog; never executes a command.

USB callers pass an ID, not a path/argv. Retain the complete CatalogEntry snapshot
in the registry and call validate_launch_entry(snapshot) immediately before launch.
It rescans trusted roots by ID and compares the source digest, metadata and argv;
a supplied desktop_path is never opened directly. No synthetic fallback entries.

roots, trust_check(path, lstat), executable_check and executable_dirs are explicit
in-process test seams, never settings accepted from USB or desktop metadata.
"""
from dataclasses import dataclass, field
import configparser
import hashlib
import os
from pathlib import Path
import re
import stat
from types import MappingProxyType
import unicodedata

APP_ROOTS = ('/usr/local/share/mixos/applications', '/usr/local/share/applications',
             '/usr/share/applications')
EXECUTABLE_DIRS = ('/usr/local/bin', '/usr/bin', '/bin', '/usr/local/sbin', '/usr/sbin', '/sbin')
SYSTEM_EXEC_ROOTS = ('/usr', '/bin', '/sbin', '/opt')
APPROVED_GRAPHICAL = MappingProxyType({
    'foot': ('/usr/bin/foot',),
    'lxterminal': ('/usr/bin/lxterminal',),
    'chromium': ('/usr/bin/chromium',),
    'pcmanfm': ('/usr/bin/pcmanfm',),
    'org.xfce.mousepad': ('/usr/bin/mousepad', '--disable-server'),
    'weston-flower': ('/usr/bin/weston-flower',),
})
_DEMO_IDS = frozenset({'weston-flower'})
_LEGACY_IDS = frozenset({'agent', 'notes', 'shell', 'translate'})
_ICON_IDS = {'utilities-terminal': 1, 'foot': 1, 'lxterminal': 1,
             'accessories-text-editor': 2, 'org.xfce.mousepad': 2, 'mousepad': 2}
_FILES = ((), ('%U',), ('%F',), ('%u',), ('%f',))
_MAIN_SUFFIXES = {
    'foot': ((),), 'lxterminal': ((),), 'chromium': ((), ('%U',), ('%u',)),
    'pcmanfm': _FILES,
    'org.xfce.mousepad': _FILES + tuple(('--disable-server',) + s for s in _FILES),
    'weston-flower': ((),),
}
_ACTION_SUFFIXES = {
    'chromium': tuple((flag,) + code for flag in ('--new-window', '--incognito')
                      for code in ((), ('%U',), ('%u',))),
    'org.xfce.mousepad': (('--preferences',),),
}
_KEY = re.compile(r'[A-Za-z0-9-]+(?:\[[A-Za-z0-9_.@-]+\])?\Z')
_ACTION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
_LOCALE = re.compile(r'[A-Za-z0-9_-]+(?:@[A-Za-z0-9_-]+)?\Z')
_ID = re.compile(r'[a-z0-9][a-z0-9._-]{0,31}\Z')
_ICON_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,254}\Z')
# Shell/privilege/environment dispatchers do not have a safe generic expansion.
# Foot server/client entries depend on an unmanaged external server and are not
# standalone windows. Installed executable scripts remain supported.
_DENIED_EXEC = frozenset({'sh', 'bash', 'dash', 'zsh', 'fish', 'csh', 'ksh',
                         'env', 'sudo', 'su', 'pkexec', 'doas', 'x-terminal-emulator',
                         'footclient'})
_INTERPRETER = re.compile(r'(?:python(?:[0-9.]+)?|perl|ruby|node(?:js)?|lua(?:[0-9.]+)?)\Z')


@dataclass(frozen=True)
class CatalogEntry:
    id: str
    title: str
    icon: int
    argv: tuple
    mode: int = field(default=1, init=False)
    cols: int = field(default=80, init=False)
    rows: int = field(default=28, init=False)
    icon_name: str = ''
    desktop_path: str = ''
    desktop_id: str = ''
    desktop_sha256: str = ''
    locale: str = ''


def root_trusted(path, info):
    """Production trust policy, including every ancestor and symlink owner."""
    return (os.name == 'posix' and info.st_uid == 0 and
            (stat.S_ISLNK(info.st_mode) or not info.st_mode & 0o022))


def _within(path, roots):
    return roots is None or any(path.is_relative_to(Path(root)) for root in roots)


def trusted_path(path, *, roots=None, allow_symlinks=False, trust_check=None):
    """Resolve at most 32 symlinks, validating each traversed path component.

    Both the original and final paths must be in roots. Intermediate symlink
    chains (e.g. /etc/alternatives/vim) must also have trusted owners/ancestors.
    Symlinks through writable directories are rejected even if their target is
    safe. Windows reparse points are rejected; Windows is a test platform only.
    """
    check = root_trusted if trust_check is None else trust_check
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts or not _within(path, roots):
        raise ValueError('path outside trusted roots')
    pending = list(path.parts[1:])
    current = Path(path.anchor)
    links = 0
    while True:
        info = current.lstat()
        if ((getattr(info, 'st_file_attributes', 0) or 0) & 0x400 and
                not stat.S_ISLNK(info.st_mode)):
            raise ValueError('unsupported reparse point')
        if not check(current, info):
            raise ValueError('untrusted owner or permissions')
        if stat.S_ISLNK(info.st_mode):
            links += 1
            if not allow_symlinks or links > 32:
                raise ValueError('symlink not permitted or chain too long')
            target = Path(os.readlink(current))
            if os.name == 'nt' and str(target).startswith('\\\\?\\'):
                target = Path(str(target)[4:])
            if not target.is_absolute():
                target = current.parent / target
            # Keep '..' until traversal: normalizing early could skip a writable
            # component or change meaning when an intermediate directory is a link.
            pending = list(target.parts[1:]) + pending
            current = Path(target.anchor)
            continue
        if not pending:
            if not _within(current, roots):
                raise ValueError('symlink target outside trusted roots')
            return current, info
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('non-directory ancestor')
        part = pending.pop(0)
        current = current.parent if part == '..' else current / part


def _identity(info):
    times = (info.st_mtime_ns, info.st_ctime_ns) if os.name == 'posix' else ()
    # Windows CRT fstat and Win32 lstat disagree on timestamp representations.
    # Deployment requires POSIX trust; portable fixtures retain dev/inode checks.
    return (info.st_dev, info.st_ino, info.st_size, info.st_mode, info.st_uid, info.st_gid) + times


def read_trusted_file(path, limit, *, roots=None, allow_symlinks=False, trust_check=None):
    """Read bounded regular file bytes, without following a final open-time link."""
    resolved, before = trusted_path(path, roots=roots, allow_symlinks=allow_symlinks,
                                    trust_check=trust_check)
    if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
        raise ValueError('not a bounded regular file')
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) |
             getattr(os, 'O_BINARY', 0) | getattr(os, 'O_CLOEXEC', 0))
    with os.fdopen(os.open(resolved, flags), 'rb') as stream:
        if _identity(before) != _identity(os.fstat(stream.fileno())):
            raise ValueError('file changed before open')
        data = stream.read(limit + 1)
        if _identity(before) != _identity(os.fstat(stream.fileno())):
            raise ValueError('file changed during read')
    if len(data) > limit:
        raise ValueError('file size limit exceeded')
    return data


def is_safe_executable(path, *, trust_check=None, roots=SYSTEM_EXEC_ROOTS):
    """Accept root-installed executables, including safe /bin and alternatives links."""
    try:
        resolved, info = trusted_path(path, roots=roots, allow_symlinks=True,
                                      trust_check=trust_check)
        return bool(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o6000 and
                    (os.name == 'nt' or info.st_mode & 0o111) and os.access(resolved, os.X_OK))
    except (OSError, ValueError, RuntimeError):
        return False


def _locale_keys(locale):
    language, separator, modifier = locale.partition('@')
    language = language.split('.', 1)[0]
    locale = language + (separator + modifier if separator else '')
    if language in ('', 'C', 'POSIX') or not _LOCALE.fullmatch(locale):
        return ()
    base = language.split('_', 1)[0]
    candidates = [locale]
    if modifier:
        candidates.extend((language, base + '@' + modifier))
    candidates.append(base)
    return tuple(dict.fromkeys('Name[' + c + ']' for c in candidates))


def _text(value, limit=64):
    if (not value or not value.strip() or len(value.encode('utf-8')) > limit or
            any(unicodedata.category(c).startswith('C') for c in value)):
        raise ValueError('invalid desktop display text')
    return value


def _unescape(value):
    escapes = {'s': ' ', 'n': '\n', 't': '\t', 'r': '\r', '\\': '\\'}
    def replace(match):
        if match[1] not in escapes:
            raise ValueError('invalid desktop string escape')
        return escapes[match[1]]
    if re.search(r'(?<!\\)(?:\\\\)*\\$', value):
        raise ValueError('trailing desktop escape')
    return re.sub(r'\\(.)', replace, value)


def _boolean(fields, key, default='false'):
    value = fields.get(key, default)
    if value not in ('false', 'true'):
        raise ValueError('invalid desktop boolean')
    return value == 'true'


def _exec_tokens(value):
    """Desktop Entry double-quote rules, NOT shell/shlex single-quote semantics."""
    value = _unescape(value)
    if not value or len(value.encode('utf-8')) > 8192 or any(c in value for c in '\r\n\0'):
        raise ValueError('invalid Exec size or control characters')
    result, i = [], 0
    while i < len(value):
        if value[i] in ' \t':
            i += 1
            continue
        quoted = value[i] == '"'
        token = ''
        if quoted:
            i += 1
            while i < len(value) and value[i] != '"':
                c = value[i]
                if c == '\\':
                    i += 1
                    if i == len(value) or value[i] not in '"`$\\':
                        raise ValueError('invalid Exec quoted escape')
                    c = value[i]
                elif c in '`$':
                    raise ValueError('unescaped reserved character in quoted Exec')
                token += c
                i += 1
            if i == len(value):
                raise ValueError('unterminated Exec quote')
            i += 1
            if i < len(value) and value[i] not in ' \t':
                raise ValueError('quoted Exec argument must be quoted in full')
        else:
            while i < len(value) and value[i] not in ' \t':
                if value[i] in '"\'\\><~|&;$*?#()`':
                    raise ValueError('unquoted reserved Exec character')
                token += value[i]
                i += 1
        result.append((token, quoted))
        if len(result) > 128:
            raise ValueError('too many Exec arguments')
    if not result or not result[0][0] or '%' in result[0][0] or '=' in result[0][0]:
        raise ValueError('invalid executable token')
    return result


def _expand_exec(tokens, title, icon_name, desktop_path):
    result, file_codes = [], 0
    for token, quoted in tokens:
        if quoted and re.search(r'%(?!%)', token.replace('%%', '')):
            raise ValueError('field code in quoted Exec argument')
        if token in ('%f', '%F', '%u', '%U'):
            file_codes += 1
            if file_codes > 1:
                raise ValueError('multiple file field codes')
            continue  # This launcher never receives external files or URLs.
        if token in ('%d', '%D', '%n', '%N', '%v', '%m'):
            continue  # Deprecated Desktop Entry field codes.
        if token == '%i':
            if icon_name:
                result.extend(('--icon', icon_name))
            continue
        def replace(match):
            code = match[1]
            if code == '%':
                return '%'
            if code == 'c':
                return title
            if code == 'k':
                return desktop_path
            raise ValueError('unsupported or embedded Exec field code')
        if (len(token) - len(token.rstrip('%'))) % 2:
            raise ValueError('incomplete Exec field code')
        result.append(re.sub(r'%(.)', replace, token))
    if len(result) > 128 or sum(len(a.encode('utf-8')) + 1 for a in result) > 16384:
        raise ValueError('expanded Exec limit exceeded')
    return tuple(result)


def _check_exec(identifier, tokens, action=False):
    vector = APPROVED_GRAPHICAL[identifier]
    aliases = (vector[0], vector[0].rsplit('/', 1)[1])
    suffixes = _MAIN_SUFFIXES[identifier]
    if action:
        suffixes += _ACTION_SUFFIXES.get(identifier, ())
    words = tuple(t[0] for t in tokens)
    if words[0] not in aliases or words[1:] not in suffixes:
        raise ValueError('desktop Exec differs from reviewed override')


def _app_id(desktop_id):
    source = desktop_id.removesuffix('.desktop').lower()
    if _ID.fullmatch(source):
        return source
    prefix = re.sub(r'[^a-z0-9._-]', '-', source).lstrip('._-')[:19] or 'app'
    return prefix + '-' + hashlib.sha256(desktop_id.encode('utf-8')).hexdigest()[:12]


class DesktopCatalog:
    """Installed visible applications, in stable ID order; no protocol dependency."""
    MAX_FILE = 64 * 1024
    MAX_SCANNED = 4096
    MAX_DEPTH = 4

    def __init__(self, roots=APP_ROOTS, executable_check=None, locale=None, *,
                 include_demo=False, trust_check=None, executable_dirs=EXECUTABLE_DIRS,
                 desktops=('MixOS', 'Weston')):
        self.roots = tuple(Path(root) for root in roots)
        self.trust_check = trust_check
        self.executable_check = is_safe_executable if executable_check is None else executable_check
        self.executable_dirs = tuple(Path(p) for p in executable_dirs)
        self.locale = (locale if locale is not None else
                       os.environ.get('LC_ALL') or os.environ.get('LC_MESSAGES') or
                       os.environ.get('LANG') or 'C')
        self.locale_keys = _locale_keys(self.locale)
        self.include_demo = include_demo
        self.desktops = frozenset(desktops)

    def _executable(self, value):
        if not value or any(c in value for c in '\0\n\r'):
            raise ValueError('invalid executable')
        candidates = [value] if value.startswith('/') or Path(value).is_absolute() else []
        if not candidates:
            if '/' in value or '\\' in value:
                raise ValueError('relative executable path')
            candidates = [(p / value).as_posix() for p in self.executable_dirs]
        for path in candidates:
            if self.executable_check(path):
                return path
        raise ValueError('executable not safely installed')

    def _safe_vector(self, vector):
        executable = self._executable(vector[0])
        basename = Path(executable).name
        canonical = basename
        if self.executable_check is is_safe_executable:
            resolved, _ = trusted_path(executable, roots=SYSTEM_EXEC_ROOTS, allow_symlinks=True)
            canonical = resolved.name
        if ({basename, canonical}.intersection(_DENIED_EXEC) or
                'foot' in (basename, canonical) and
                any(a == '-s' or a.startswith('--server') for a in vector[1:])):
            raise ValueError('unsupported command dispatcher/server')
        if _INTERPRETER.fullmatch(basename) or _INTERPRETER.fullmatch(canonical):
            if len(vector) < 2 or not Path(vector[1]).is_absolute():
                raise ValueError('interpreter requires a trusted installed script')
            script, info = trusted_path(vector[1], allow_symlinks=True,
                                         trust_check=self.trust_check)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('interpreter script not regular')
        return (executable,) + tuple(vector[1:])

    def _entry(self, identifier, data, path, desktop_id):
        text = data.decode('utf-8')
        if '\0' in text:
            raise ValueError('NUL in desktop record')
        for line in text.splitlines():
            header = line.strip()
            if header.startswith('[') and not re.fullmatch(
                    r'\[(?:Desktop Entry|Desktop Action [A-Za-z0-9][A-Za-z0-9_-]{0,63})\]', header):
                raise ValueError('unsupported desktop section')
        config = configparser.ConfigParser(interpolation=None, strict=True,
                                            delimiters=('=',), comment_prefixes=('#',),
                                            empty_lines_in_values=False)
        config.optionxform = str
        config.read_string(text)
        if config.defaults() or not config.sections() or config.sections()[0] != 'Desktop Entry':
            raise ValueError('invalid desktop sections')
        for section in config.values():
            for key, value in section.items():
                if not _KEY.fullmatch(key) or any(c in value for c in '\n\r\0'):
                    raise ValueError('invalid desktop field')
        fields = config['Desktop Entry']
        if (fields.get('Type') != 'Application' or _boolean(fields, 'Hidden') or
                _boolean(fields, 'NoDisplay')):
            raise ValueError('not a visible application')
        if ('OnlyShowIn' in fields and not self.desktops.intersection(fields['OnlyShowIn'].split(';')) or
                self.desktops.intersection(fields.get('NotShowIn', '').split(';'))):
            raise ValueError('application not visible in managed desktop')
        if any(key in fields for key in ('Path', 'X-KDE-SubstituteUID', 'X-KDE-Username',
                                         'X-GNOME-NeedsRoot', 'X-MixOS-Command')):
            raise ValueError('unsupported launch override')
        if (fields.get('X-MixOS-Mode', 'linux_display') != 'linux_display' or
                fields.get('X-MixOS-Cols', '80') != '80' or fields.get('X-MixOS-Rows', '28') != '28'):
            raise ValueError('unsupported mode or dimensions')
        terminal = _boolean(fields, 'Terminal')
        _boolean(fields, 'DBusActivatable')
        _boolean(fields, 'StartupNotify')
        _text(_unescape(fields.get('Name', '')))
        title = _text(_unescape(next((fields[k] for k in self.locale_keys if k in fields), fields['Name'])))
        icon_name = _unescape(fields.get('Icon', ''))
        if icon_name and not (_ICON_NAME.fullmatch(icon_name) or
                              (icon_name.startswith('/') or Path(icon_name).is_absolute())
                              and len(icon_name.encode('utf-8')) <= 1024
                              and not any(unicodedata.category(c).startswith('C') for c in icon_name)):
            raise ValueError('invalid icon reference')
        tokens = _exec_tokens(fields.get('Exec', ''))
        # Original desktop identity, not a normalized/hash alias, selects overrides.
        override = desktop_id.removesuffix('.desktop')
        if override in APPROVED_GRAPHICAL:
            if terminal:
                raise ValueError('reviewed GUI cannot become terminal application')
            _check_exec(override, tokens)
            vector = APPROVED_GRAPHICAL[override]
            self._executable(vector[0])
        else:
            vector = self._safe_vector(_expand_exec(tokens, title, icon_name, str(path)))
        if 'TryExec' in fields:
            candidate = _unescape(fields['TryExec'])
            tried = self._executable(candidate)
            if override in APPROVED_GRAPHICAL and tried != vector[0]:
                raise ValueError('TryExec differs from reviewed executable')
        actions = fields.get('Actions', '')
        action_ids = actions.removesuffix(';').split(';') if actions else []
        if len(set(action_ids)) != len(action_ids) or any(not _ACTION_ID.fullmatch(a) for a in action_ids):
            raise ValueError('invalid actions')
        if set(config.sections()) != {'Desktop Entry', *('Desktop Action ' + a for a in action_ids)}:
            raise ValueError('missing or undeclared actions')
        for action in action_ids:
            metadata = config['Desktop Action ' + action]
            _text(_unescape(metadata.get('Name', '')), 1024)
            action_tokens = _exec_tokens(metadata.get('Exec', ''))
            if override in APPROVED_GRAPHICAL:
                _check_exec(override, action_tokens, action=True)
            else:
                # Never launch actions; validate quoting and field-code syntax only.
                _expand_exec(action_tokens, title, icon_name, str(path))
        if terminal:
            self._executable('/usr/bin/foot')
            vector = ('/usr/bin/foot', '--') + vector
        return CatalogEntry(identifier, title, _ICON_IDS.get(icon_name, 0), vector,
                            icon_name=icon_name, desktop_path=str(path), desktop_id=desktop_id,
                            desktop_sha256=hashlib.sha256(data).hexdigest(), locale=self.locale)

    def refresh(self):
        found, seen, duplicate = {}, set(), set()
        scanned = 0
        for root in self.roots:
            pending = [(root, 0)]
            while pending:
                directory, depth = pending.pop()
                try:
                    trusted_path(directory, roots=self.roots, trust_check=self.trust_check)
                    with os.scandir(directory) as items:
                        for item in items:
                            scanned += 1
                            if scanned > self.MAX_SCANNED:
                                return ()  # No directory-order-dependent truncation.
                            if item.name.startswith('.'):
                                continue
                            path = directory / item.name
                            if item.is_dir(follow_symlinks=False) and not item.name.endswith('.desktop'):
                                if depth >= self.MAX_DEPTH:
                                    return ()
                                pending.append((path, depth + 1))
                                continue
                            if not item.name.endswith('.desktop'):
                                continue
                            desktop_id = '-'.join(path.relative_to(root).parts)
                            identifier = _app_id(desktop_id)
                            if identifier in _DEMO_IDS and not self.include_demo:
                                continue
                            if identifier in _LEGACY_IDS:
                                continue
                            # Duplicate normalized IDs fail closed, including corrupt,
                            # hidden or symlink versions and nested basename collisions.
                            if identifier in seen:
                                duplicate.add(identifier)
                                continue
                            seen.add(identifier)
                            try:
                                data = read_trusted_file(path, self.MAX_FILE, roots=self.roots,
                                                         trust_check=self.trust_check)
                                found[identifier] = self._entry(identifier, data, path, desktop_id)
                            except (OSError, ValueError, configparser.Error, RuntimeError):
                                continue
                except (OSError, ValueError, RuntimeError):
                    continue
        available = {key: entry for key, entry in found.items() if key not in duplicate}
        # The Debian RetroArch tile starts the default OpenGL backend, which
        # cannot run in our reviewed software-rendered Wayland session. Only
        # suppress that exact redundant tile when the root-trusted managed
        # entry with its complete reviewed argv is actually installed. Never
        # synthesize a replacement or resolve an ambiguous normalized ID.
        managed = available.get('retroarch')
        vendor = available.get('com.libretro.retroarch')
        if (managed is not None and
                managed.desktop_id == 'retroarch.desktop' and
                managed.argv == ('/usr/bin/retroarch', '--config=/etc/mixos/retroarch.cfg') and
                vendor is not None and vendor.desktop_id == 'com.libretro.RetroArch.desktop' and
                vendor.argv == ('/usr/bin/retroarch',)):
            del available['com.libretro.retroarch']
        return tuple(available[key] for key in sorted(available))

    def validate_launch_entry(self, entry):
        """Local catalog variant for explicitly injected fixtures/configurations."""
        if (not isinstance(entry, CatalogEntry) or not isinstance(entry.id, str) or
                not _ID.fullmatch(entry.id)):
            return False
        return any(current == entry for current in self.refresh() if current.id == entry.id)


def validate_launch_entry(entry):
    """Fail closed unless the complete snapshot still matches a trusted system record.

    Never use this to validate wire-deserialized paths/commands; the host registry
    resolves USB IDs to its original CatalogEntry. The function also rejects legacy
    synthetic demo entries: an installed desktop record is now required.
    """
    if (not isinstance(entry, CatalogEntry) or not isinstance(entry.id, str) or
            not isinstance(entry.locale, str) or len(entry.locale) > 128):
        return False
    return DesktopCatalog(locale=entry.locale, include_demo=entry.id in _DEMO_IDS).validate_launch_entry(entry)
