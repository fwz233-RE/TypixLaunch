"""Native Linux theme icons, converted to little-endian RGB565 + alpha8.

No Material substitutions, shell, network or UI dependencies. Missing/unsafe/
unsupported icons return None. A store is a catalog-generation-sized object:
create a new store on refresh to rediscover the current theme; clear() invalidates
its bounded memory cache. Successful conversions also use a bounded persistent
cache in the service user's XDG cache directory, independent of RuntimeDirectory
and ESP NVS. Files and permissions are rechecked even on disk/memory hits, so a missing or unsafe
source cannot be replaced by stale artwork.
Pillow handles PNG/XPM; optional GI GdkPixbuf (librsvg) handles sanitized SVG.
"""
from collections import OrderedDict
import configparser
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import tempfile
import warnings
import xml.etree.ElementTree as ET

from desktop_catalog import _ICON_NAME, read_trusted_file

ICON_ROOTS = ('/usr/share/icons', '/usr/local/share/icons')
PIXMAP_ROOTS = ('/usr/share/pixmaps', '/usr/local/share/pixmaps')
# Package icons often symlink to their application data, not just icons/.
# Firefox and other packages link hicolor icons into /usr/lib or /opt.
# All lexical/target paths and ancestors still require root-protected ownership.
ICON_FILE_ROOTS = ('/usr', '/opt')
_THEME_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
_SUBDIR = re.compile(r'[A-Za-z0-9_@.+-]+(?:/[A-Za-z0-9_@.+-]+)*\Z')
_EXTENSIONS = ('.png', '.svg', '.xpm')
_DEFAULT_CACHE = object()
_CACHE_NAME = re.compile(r'[0-9a-f]{64}\.rgb565\Z')


def _cache_directory():
    # systemd's RuntimeDirectory lives in /run and disappears on reboot. Keep
    # decoded artwork under the service user's persistent cache instead.
    if os.name != 'posix':
        return None
    root = Path(os.environ.get('XDG_CACHE_HOME', ''))
    if not root.is_absolute():
        root = Path.home() / '.cache'
    return root / 'mixos' / 'icons-v1'


class _DiskIconCache:
    """Best-effort, private, atomic cache; source trust is checked by the caller.

    One decoder is the writer. Both size and source digest bind the filename;
    the checksum catches truncated/corrupt pixel data. No negative hits persist.
    Cache failures must not prevent rendering from installed package resources.
    """
    HEADER = b'MXI1'

    def __init__(self, directory, limit):
        self.directory = Path(directory) if directory is not None else None
        self.limit = limit

    @staticmethod
    def _private(info, directory=False):
        kind = stat.S_ISDIR if directory else stat.S_ISREG
        return (kind(info.st_mode) and (os.name != 'posix' or
                (info.st_uid == os.geteuid() and not info.st_mode & 0o077)))

    def _ready(self):
        if self.directory is None or not self.directory.is_absolute():
            return False
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # lstat rejects a final symlink, including one to a private directory.
        return self._private(self.directory.lstat(), directory=True)

    def load(self, key, size):
        try:
            if not self._ready():
                return None
            path = self.directory / (key + '.rgb565')
            if not self._private(path.lstat()):
                return None
            flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) |
                     getattr(os, 'O_BINARY', 0))
            with os.fdopen(os.open(path, flags), 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not self._private(info) or info.st_size != size + 36:
                    return None
                data = stream.read(size + 37)
            pixels = data[36:]
            if (len(data) == size + 36 and data[:4] == self.HEADER and
                    data[4:36] == hashlib.sha256(pixels).digest()):
                return pixels
        except (OSError, ValueError, RuntimeError):
            pass
        return None

    def save(self, key, pixels):
        temporary = None
        try:
            if not self._ready():
                return
            candidates = []
            with os.scandir(self.directory) as entries:
                for index, entry in enumerate(entries):
                    # A hostile/unrelated directory cannot cause an unbounded
                    # scan. Only our own regular cache/temp files are removed.
                    if index >= self.limit * 4:
                        return
                    info = entry.stat(follow_symlinks=False)
                    if not self._private(info):
                        continue
                    if _CACHE_NAME.fullmatch(entry.name):
                        candidates.append((info.st_mtime_ns, entry.name))
                    elif entry.name.startswith('.mixicon-') and entry.name.endswith('.tmp'):
                        Path(entry.path).unlink()  # Left by an interrupted write.
            name = key + '.rgb565'
            candidates = sorted(item for item in candidates if item[1] != name)
            for _, old in candidates[:max(0, len(candidates) - self.limit + 1)]:
                (self.directory / old).unlink()
            with tempfile.NamedTemporaryFile(prefix='.mixicon-', suffix='.tmp',
                                             dir=self.directory, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(self.HEADER + hashlib.sha256(pixels).digest() + pixels)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.directory / name)
            if os.name == 'posix':
                descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(descriptor)  # Persist the rename, not just image bytes.
                finally:
                    os.close(descriptor)
        except (OSError, ValueError, RuntimeError):
            pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


def _config(data):
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str
    parser.read_string(data.decode('utf-8'))
    return parser


def _current_theme():
    """Query the real GTK/GSettings preference without starting a display/session."""
    for path in ('/etc/gtk-3.0/settings.ini', '/etc/xdg/gtk-3.0/settings.ini',
                 '/etc/gtk-4.0/settings.ini', '/etc/xdg/gtk-4.0/settings.ini'):
        try:
            fields = _config(read_trusted_file(path, 65536))['Settings']
            theme = fields.get('gtk-icon-theme-name', '')
            if _THEME_NAME.fullmatch(theme):
                return theme
        except (OSError, ValueError, KeyError, configparser.Error):
            pass
    try:
        from gi.repository import Gio
        source = Gio.SettingsSchemaSource.get_default()
        schema = source.lookup('org.gnome.desktop.interface', True) if source else None
        if schema and schema.has_key('icon-theme'):
            theme = Gio.Settings.new_full(schema, None, None).get_string('icon-theme')
            if _THEME_NAME.fullmatch(theme):
                return theme
    except (ImportError, ValueError, RuntimeError):
        pass
    return ''


class DesktopIconStore:
    MAX_FILE = 2 * 1024 * 1024
    MAX_THEME_FILE = 128 * 1024
    MAX_PIXELS = 4 * 1024 * 1024
    MAX_DIMENSION = 4096
    MAX_CACHE = 128
    MAX_THEMES = 16
    MAX_THEME_DIRS = 1024
    MAX_CANDIDATES = 8192

    def __init__(self, size=64, *, icon_roots=ICON_ROOTS, pixmap_roots=PIXMAP_ROOTS,
                 file_roots=ICON_FILE_ROOTS, themes=None, trust_check=None,
                 cache_dir=_DEFAULT_CACHE):
        if not isinstance(size, int) or not 1 <= size <= 256:
            raise ValueError('icon size must be between 1 and 256')
        self.size = size
        self.icon_roots = tuple(Path(p) for p in icon_roots)
        self.pixmap_roots = tuple(Path(p) for p in pixmap_roots)
        self.file_roots = tuple(Path(p) for p in file_roots)
        self.trust_check = trust_check
        self._cache = OrderedDict()
        self._disk = _DiskIconCache(_cache_directory() if cache_dir is _DEFAULT_CACHE else cache_dir,
                                   self.MAX_CACHE)
        selected = tuple(themes) if themes is not None else (_current_theme(),)
        if not any(selected):
            selected = ('PiXtrix', 'Adwaita')
        self.themes = self._themes(selected + ('hicolor', 'Adwaita', 'AdwaitaLegacy', 'default'))

    def clear(self):
        self._cache.clear()

    def _read(self, path, limit):
        return read_trusted_file(path, limit, roots=self.file_roots,
                                 allow_symlinks=True, trust_check=self.trust_check)

    def _themes(self, names):
        """Bound inheritance/cycles and use only directories listed by index.theme."""
        result, seen = [], set()
        def visit(name, depth=0):
            if (not _THEME_NAME.fullmatch(name) or name in seen or depth > 8 or
                    len(seen) >= self.MAX_THEMES):
                return
            seen.add(name)
            inherited = []
            locations = []
            for root in self.icon_roots:
                try:
                    theme = _config(self._read(root / name / 'index.theme', self.MAX_THEME_FILE))
                    header = theme['Icon Theme']
                    directories = (header.get('Directories', '') + ',' + header.get('ScaledDirectories', '')).split(',')
                    if len(directories) > self.MAX_THEME_DIRS:
                        continue
                    ranked = []
                    for subdir in dict.fromkeys(directories):
                        if not _SUBDIR.fullmatch(subdir) or any(p in ('.', '..') for p in subdir.split('/')):
                            continue
                        if subdir not in theme:
                            continue
                        fields = theme[subdir]
                        scale = int(fields.get('Scale', '1'))
                        size = int(fields.get('Size', '0')) * scale
                        kind = fields.get('Type', 'Threshold')
                        low = high = size
                        if kind == 'Scalable':
                            low = int(fields.get('MinSize', str(size // max(scale, 1)))) * scale
                            high = int(fields.get('MaxSize', str(size // max(scale, 1)))) * scale
                        elif kind == 'Threshold':
                            threshold = int(fields.get('Threshold', '2')) * scale
                            low, high = size - threshold, size + threshold
                        if scale < 1 or size < 1 or not 0 <= high <= 32768 or low > high:
                            continue
                        distance = max(low - self.size, self.size - high, 0)
                        ranked.append((distance, abs(size - self.size), subdir))
                    locations.extend(root / name / subdir for _, _, subdir in sorted(ranked))
                    inherited.extend(header.get('Inherits', '').split(','))
                except (OSError, ValueError, KeyError, configparser.Error, RuntimeError):
                    continue
            if locations:
                result.append((name, tuple(locations)))
            for child in inherited:
                visit(child.strip(), depth + 1)
        for name in names:
            visit(name)
        return tuple(result)

    def _candidates(self, name):
        if not isinstance(name, str) or not name or len(name.encode('utf-8')) > 1024:
            return
        if Path(name).is_absolute():
            yield Path(name)
            return
        if not _ICON_NAME.fullmatch(name) or name in ('.', '..'):
            return
        filenames = (name,) if Path(name).suffix.lower() in _EXTENSIONS else tuple(name + e for e in _EXTENSIONS)
        count = 0
        for _, directories in self.themes:
            for directory in directories:
                for filename in filenames:
                    count += 1
                    if count > self.MAX_CANDIDATES:
                        return
                    yield directory / filename
        # Unthemed named icons, then traditional X11 application pixmaps.
        for root in self.icon_roots + self.pixmap_roots:
            for filename in filenames:
                yield root / filename

    def _svg_safe(self, data):
        # Decode without a filename/base URI, forbid external resources and XML
        # entities before passing trusted package SVG to native librsvg.
        data.decode('utf-8-sig')  # Reject alternate encodings that hide XML declarations.
        if (b'\0' in data or b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper() or
                b'<?xml-stylesheet' in data.lower()):
            raise ValueError('external XML declarations')
        root = ET.fromstring(data)
        if root.tag.rsplit('}', 1)[-1] != 'svg':
            raise ValueError('not SVG')
        for index, node in enumerate(root.iter()):
            if index > 50000 or node.tag.rsplit('}', 1)[-1].lower() in ('script', 'foreignobject'):
                raise ValueError('unsupported SVG content')
            for key, value in node.attrib.items():
                local = key.rsplit('}', 1)[-1].lower()
                if local == 'base' or local.startswith('on'):
                    raise ValueError('SVG dynamic content')
                if local in ('href', 'src') and not value.startswith('#'):
                    raise ValueError('SVG external resource')
            styles = ' '.join(node.attrib.values()) + ' ' + (node.text or '')
            if '@import' in styles.lower() or '\\' in styles:
                raise ValueError('SVG stylesheet import or escaped URL syntax')
            for value in re.findall(r'url\s*\((.*?)\)', styles, re.I | re.S):
                if not value.strip().strip('\"\'').startswith('#'):
                    raise ValueError('SVG external URL')
        return data

    def _decode(self, data, extension):
        from PIL import Image
        if extension in ('.png', '.xpm'):
            with warnings.catch_warnings():
                warnings.simplefilter('error', Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data), formats=('PNG', 'XPM')) as image:
                    w, h = image.size
                    if min(w, h) < 1 or max(w, h) > self.MAX_DIMENSION or w * h > self.MAX_PIXELS:
                        raise ValueError('decoded icon exceeds pixel limit')
                    return image.convert('RGBA')
        if extension != '.svg':
            raise ValueError('unsupported icon format')
        self._svg_safe(data)
        import gi
        gi.require_version('GdkPixbuf', '2.0')
        from gi.repository import GdkPixbuf
        loader = GdkPixbuf.PixbufLoader.new_with_type('svg')
        invalid = []
        def prepared(current, w, h):
            if min(w, h) < 1 or max(w, h) > self.MAX_DIMENSION or w * h > self.MAX_PIXELS:
                invalid.append(True)
                current.set_size(1, 1)
            else:
                ratio = self.size / max(w, h)
                current.set_size(max(1, round(w * ratio)), max(1, round(h * ratio)))
        loader.connect('size-prepared', prepared)
        try:
            loader.write(data)
            loader.close()
            if invalid:
                raise ValueError('SVG dimensions exceed limit')
            pixbuf = loader.get_pixbuf()
            if pixbuf is None or pixbuf.get_width() * pixbuf.get_height() > self.MAX_PIXELS:
                raise ValueError('SVG decode failed')
            mode = 'RGBA' if pixbuf.get_has_alpha() else 'RGB'
            return Image.frombytes(mode, (pixbuf.get_width(), pixbuf.get_height()),
                                   bytes(pixbuf.get_pixels()), 'raw', mode,
                                   pixbuf.get_rowstride()).convert('RGBA')
        finally:
            # close() after a write/decode error releases incremental loader state.
            try:
                loader.close()
            except Exception:
                pass

    def _pack(self, image):
        from PIL import Image
        w, h = image.size
        ratio = self.size / max(w, h)
        width, height = max(1, round(w * ratio)), max(1, round(h * ratio))
        # Raspberry Pi/Linux distributions may ship Pillow 9.0, before the
        # Resampling enum. Both APIs select the same LANCZOS filter.
        resampling = getattr(Image, 'Resampling', Image)
        scaled = image.resize((width, height), resampling.LANCZOS)
        canvas = Image.new('RGBA', (self.size, self.size), (0, 0, 0, 0))
        canvas.paste(scaled, ((self.size - width) // 2, (self.size - height) // 2))
        output = bytearray(self.size * self.size * 3)
        for i, (r, g, b, a) in enumerate(canvas.getdata()):
            rgb565 = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
            output[i * 3:i * 3 + 3] = bytes((rgb565 & 255, rgb565 >> 8, a))
        return bytes(output)

    def render(self, entry):
        """Return size*size*3 bytes (default 12288) or None; never a substitute icon."""
        for path in self._candidates(getattr(entry, 'icon_name', '')):
            try:
                extension = path.suffix.lower()
                if extension not in _EXTENSIONS:
                    continue
                # Re-read safely before consulting cache: chmod, symlink replacement,
                # uninstall and package upgrades cannot reuse a stale unsafe image.
                data = self._read(path, self.MAX_FILE)
                key = (extension, hashlib.sha256(data).digest())
                if key in self._cache:
                    self._cache.move_to_end(key)
                    return self._cache[key]
                disk_key = hashlib.sha256(b'MXI1\0' + str(self.size).encode('ascii') +
                                          extension.encode('ascii') + key[1]).hexdigest()
                pixels = self._disk.load(disk_key, self.size * self.size * 3)
                if pixels is None:
                    pixels = self._pack(self._decode(data, extension))
                    self._disk.save(disk_key, pixels)
                self._cache[key] = pixels
                while len(self._cache) > self.MAX_CACHE:
                    self._cache.popitem(last=False)
                return pixels
            except Exception:
                # Optional native decoders expose platform-specific exception types.
                # Bad/unsupported individual resources must not break the app list.
                continue
        return None
