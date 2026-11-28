"""Native icon tests, with explicitly injected local filesystem trust."""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'linux'))
from desktop_catalog import CatalogEntry
import desktop_icons as icons

try:
    from PIL import Image
except ImportError:
    Image = None


@unittest.skipIf(Image is None, 'Pillow is optional off the deployed Linux host')
class DesktopIconTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.icons = self.root / 'icons'
        self.pixmaps = self.root / 'pixmaps'
        self.icons.mkdir()
        self.pixmaps.mkdir()
        self.denied = set()
        self.entry = CatalogEntry('editor', 'Editor', 0, ('/usr/bin/editor',), icon_name='native-editor')

    def trust(self, path, info):
        return path not in self.denied

    def store(self, **kwargs):
        return icons.DesktopIconStore(icon_roots=(self.icons,), pixmap_roots=(self.pixmaps,),
                                      file_roots=(self.root,), trust_check=self.trust,
                                      themes=kwargs.pop('themes', ('Native',)),
                                      cache_dir=kwargs.pop('cache_dir', None), **kwargs)

    def theme(self, name='Native', size=64, inherits='', subdir=None):
        directory = self.icons / name
        directory.mkdir(exist_ok=True)
        subdir = subdir or str(size) + 'x' + str(size) + '/apps'
        target = directory / subdir
        target.mkdir(parents=True, exist_ok=True)
        (directory / 'index.theme').write_text(
            '[Icon Theme]\nName=' + name + '\nDirectories=' + subdir + '\nInherits=' + inherits + '\n'
            '[' + subdir + ']\nSize=' + str(size) + '\nType=Fixed\n', encoding='utf-8')
        return target

    def png(self, path, size=(64, 64), color=(255, 0, 0, 255)):
        Image.new('RGBA', size, color).save(path, format='PNG')
        return path

    def pixel(self, data, x, y, size=64):
        offset = (y * size + x) * 3
        return data[offset:offset + 3]

    def test_native_png_rgb565_little_endian_alpha(self):
        directory = self.theme()
        self.png(directory / 'native-editor.png', color=(255, 0, 0, 127))
        result = self.store().render(self.entry)
        self.assertEqual(len(result), 64 * 64 * 3)
        self.assertEqual(self.pixel(result, 32, 32), b'\x00\xf8\x7f')
        self.png(directory / 'native-editor.png', color=(0, 255, 0, 255))
        self.assertEqual(self.pixel(self.store().render(self.entry), 0, 0), b'\xe0\x07\xff')
        self.png(directory / 'native-editor.png', color=(0, 0, 255, 255))
        self.assertEqual(self.pixel(self.store().render(self.entry), 0, 0), b'\x1f\x00\xff')

    def test_legacy_pillow_lanczos_produces_identical_pixels(self):
        import PIL
        from types import SimpleNamespace
        image = Image.new('RGBA', (20, 10), (230, 70, 20, 127))
        image.putpixel((10, 5), (0, 255, 0, 255))
        store = self.store()
        expected = store._pack(image)
        legacy = SimpleNamespace(new=Image.new, LANCZOS=getattr(Image, 'Resampling', Image).LANCZOS)
        with patch.object(PIL, 'Image', legacy):
            self.assertEqual(store._pack(image), expected)

    def test_aspect_ratio_centering_transparent_padding_and_upscale(self):
        directory = self.theme()
        self.png(directory / 'native-editor.png', size=(20, 10))
        result = self.store().render(self.entry)
        self.assertEqual(self.pixel(result, 32, 0), b'\0\0\0')
        self.assertEqual(self.pixel(result, 32, 15), b'\0\0\0')
        self.assertEqual(self.pixel(result, 32, 16), b'\x00\xf8\xff')
        self.assertEqual(self.pixel(result, 32, 47), b'\x00\xf8\xff')
        self.assertEqual(self.pixel(result, 32, 48), b'\0\0\0')

    def test_theme_preference_inheritance_and_hicolor_fallback(self):
        parent = self.theme('Native', inherits='Inherited')
        inherited = self.theme('Inherited')
        fallback = self.theme('hicolor')
        self.png(inherited / 'native-editor.png', color=(0, 255, 0, 255))
        self.png(fallback / 'native-editor.png', color=(0, 0, 255, 255))
        store = self.store()
        self.assertEqual(self.pixel(store.render(self.entry), 32, 32), b'\xe0\x07\xff')
        self.png(parent / 'native-editor.png')
        self.assertEqual(self.pixel(store.render(self.entry), 32, 32), b'\x00\xf8\xff')
        (parent / 'native-editor.png').unlink()
        (inherited / 'native-editor.png').unlink()
        self.assertEqual(self.pixel(store.render(self.entry), 32, 32), b'\x1f\x00\xff')

    def test_theme_directory_size_selection(self):
        directory = self.theme(size=16)
        self.png(directory / 'native-editor.png', color=(0, 0, 255, 255))
        native = self.icons / 'Native'
        large = native / '64x64/apps'
        large.mkdir(parents=True)
        self.png(large / 'native-editor.png')
        (native / 'index.theme').write_text(
            '[Icon Theme]\nDirectories=16x16/apps,64x64/apps\n'
            '[16x16/apps]\nSize=16\nType=Fixed\n[64x64/apps]\nSize=64\nType=Fixed\n', encoding='utf-8')
        self.assertEqual(self.pixel(self.store().render(self.entry), 0, 0), b'\x00\xf8\xff')

    def test_missing_icon_is_none_not_material_or_generic(self):
        directory = self.theme()
        self.png(directory / 'application-x-executable.png')
        store = self.store()
        self.assertIsNone(store.render(self.entry))
        self.assertIsNone(store.render(replace(self.entry, icon_name='')))
        self.assertIsNone(store.render(CatalogEntry('foot', 'Foot', 1, ('/usr/bin/foot',))))

    def test_xpm_from_pixmaps(self):
        (self.pixmaps / 'native-editor.xpm').write_text(
            '/* XPM */\nstatic char * icon[] = {\n"2 1 2 1",\n'
            '"r c #ff0000",\n". c None",\n"r."};\n', encoding='ascii')
        result = self.store().render(self.entry)
        self.assertIsNotNone(result)
        self.assertEqual(len(result), 12288)
        self.assertEqual(self.pixel(result, 0, 32), b'\x00\xf8\xff')
        self.assertEqual(self.pixel(result, 63, 32)[2], 0)

    def test_absolute_path_and_explicit_extension(self):
        path = self.png(self.pixmaps / 'native-editor.png')
        result = self.store().render(replace(self.entry, icon_name=str(path)))
        self.assertEqual(len(result), 12288)
        self.assertEqual(self.store().render(replace(self.entry, icon_name='native-editor.png')), result)

    def test_path_and_permission_boundaries(self):
        path = self.png(self.pixmaps / 'native-editor.png')
        store = self.store()
        self.assertIsNotNone(store.render(self.entry))
        for denied in (path, path.parent, self.root):
            self.denied.add(denied)
            self.assertIsNone(store.render(self.entry))
            self.denied.clear()
        for name in ('../native-editor', 'bad name', 'file:///etc/passwd', '/etc/passwd', 'x\0y'):
            self.assertIsNone(store.render(replace(self.entry, icon_name=name)))
        default = icons.DesktopIconStore(icon_roots=(self.icons,), pixmap_roots=(self.pixmaps,),
                                         file_roots=(self.root,), themes=('Native',))
        self.assertIsNone(default.render(self.entry))

    def test_safe_symlink_icon_and_unsafe_chain(self):
        actual = self.png(self.root / 'actual.png')
        link = self.pixmaps / 'native-editor.png'
        try:
            link.symlink_to(actual)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(str(exc))
        store = self.store()
        self.assertIsNotNone(store.render(self.entry))
        self.denied.add(actual)
        self.assertIsNone(store.render(self.entry))
        self.denied.clear()
        self.denied.add(link)
        self.assertIsNone(store.render(self.entry))
        self.denied.clear()
        actual.unlink()
        self.assertIsNone(store.render(self.entry))
        link.unlink()
        link.symlink_to(link)
        self.assertIsNone(store.render(self.entry))

    def test_cache_bounded_refresh_content_and_removal(self):
        path = self.png(self.pixmaps / 'native-editor.png')
        store = self.store()
        store.MAX_CACHE = 2
        with patch.object(store, '_decode', wraps=store._decode) as decode:
            first = store.render(self.entry)
            self.assertEqual(store.render(self.entry), first)
            self.assertEqual(decode.call_count, 1)
            for color in ((0, 255, 0, 255), (0, 0, 255, 255)):
                self.png(path, color=color)
                self.assertNotEqual(store.render(self.entry), first)
            self.assertEqual(len(store._cache), 2)
            path.unlink()
            self.assertIsNone(store.render(self.entry))
            store.clear()
            self.assertEqual(len(store._cache), 0)

    def test_oversize_corrupt_and_pixel_decode_bounds(self):
        path = self.pixmaps / 'native-editor.png'
        store = self.store()
        for data in (b'x' * (store.MAX_FILE + 1), b'not an image', b''):
            path.write_bytes(data)
            self.assertIsNone(store.render(self.entry))
        self.png(path, size=(10, 10))
        store.MAX_PIXELS = 99
        self.assertIsNone(store.render(self.entry))
        store.MAX_PIXELS = 10000
        store.MAX_DIMENSION = 9
        self.assertIsNone(store.render(self.entry))

    def test_unsupported_format_and_missing_decoder(self):
        path = self.pixmaps / 'native-editor.png'
        self.png(path)
        store = self.store()
        with patch.object(store, '_decode', side_effect=ImportError('decoder absent')):
            self.assertIsNone(store.render(self.entry))
        path.rename(self.pixmaps / 'native-editor.gif')
        self.assertIsNone(store.render(replace(self.entry, icon_name='native-editor.gif')))

    def test_svg_external_resources_and_entities_rejected_before_native_decode(self):
        store = self.store()
        bodies = ('<image href="file:///etc/passwd"/>', '<image href="https://evil.test/a.png"/>',
                  '<image href="data:image/png;base64,AA=="/>', '<script>evil</script>',
                  '<foreignObject/>', '<path style="fill:url(https://evil.test/a)"/>',
                  '<style>@import "https://evil.test/x";</style>', '<g xml:base="/tmp/"/>')
        for body in bodies:
            with self.subTest(body=body), self.assertRaises(ValueError):
                store._svg_safe(('<svg xmlns="http://www.w3.org/2000/svg">' + body + '</svg>').encode())
        for data in (b'<!DOCTYPE svg SYSTEM "file:///etc/passwd"><svg/>',
                     b'<!ENTITY x SYSTEM "file:///etc/passwd"><svg/>'):
            with self.assertRaises(ValueError):
                store._svg_safe(data)
        safe = b'<svg xmlns="http://www.w3.org/2000/svg"><path style="fill:url(#gradient)"/></svg>'
        self.assertEqual(store._svg_safe(safe), safe)

    def test_svg_render_if_native_decoder_installed(self):
        try:
            import gi
            gi.require_version('GdkPixbuf', '2.0')
            from gi.repository import GdkPixbuf
        except (ImportError, ValueError):
            self.skipTest('GI GdkPixbuf not installed on this test platform')
        if not any(f.get_name() == 'svg' for f in GdkPixbuf.Pixbuf.get_formats()):
            self.skipTest('librsvg loader absent')
        (self.pixmaps / 'native-editor.svg').write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="10">'
            '<rect width="20" height="10" fill="#ff0000"/></svg>', encoding='ascii')
        result = self.store().render(self.entry)
        self.assertEqual(len(result), 12288)
        self.assertEqual(self.pixel(result, 32, 32), b'\x00\xf8\xff')
        self.assertEqual(self.pixel(result, 32, 0), b'\0\0\0')

    def test_theme_cycles_malformed_indexes_and_limits(self):
        self.theme('Native', inherits='Parent')
        self.theme('Parent', inherits='Native')
        self.assertEqual([n for n, _ in self.store().themes], ['Native', 'Parent'])
        (self.icons / 'Native' / 'index.theme').write_text(
            '[Icon Theme]\nDirectories=../../escape\n[../../escape]\nSize=64\n', encoding='ascii')
        self.assertEqual(self.store().themes, ())
        with patch.object(icons.DesktopIconStore, 'MAX_THEMES', 1):
            self.assertLessEqual(len(self.store().themes), 1)

    def test_scan_candidates_and_size_bounds(self):
        self.theme()
        store = self.store()
        store.MAX_CANDIDATES = 1
        self.assertEqual(len(list(store._candidates('native-editor'))), 1)
        for size in (0, -1, 257, '64'):
            with self.assertRaises(ValueError):
                self.store(size=size)
        self.png(self.pixmaps / 'native-editor.png')
        self.assertEqual(len(self.store(size=32).render(self.entry)), 32 * 32 * 3)

    def test_persistent_cache_recovers_after_new_store_without_decoder(self):
        self.png(self.pixmaps / 'native-editor.png')
        cache = self.root / 'persistent'
        first = self.store(cache_dir=cache).render(self.entry)
        restarted = self.store(cache_dir=cache)
        with patch.object(restarted, '_decode', side_effect=AssertionError('must reuse disk')) as decode:
            self.assertEqual(restarted.render(self.entry), first)
            decode.assert_not_called()
        self.assertEqual(len(list(cache.glob('*.rgb565'))), 1)
        self.assertEqual(next(cache.glob('*.rgb565')).stat().st_size, 12288 + 36)

    def test_persistent_cache_survives_a_fresh_python_process(self):
        self.png(self.pixmaps / 'native-editor.png')
        cache = self.root / 'persistent'
        expected = self.store(cache_dir=cache).render(self.entry)
        # A second interpreter has no in-memory store, worker result or module
        # state. Fail its decoder so success can only come from persisted bytes.
        script = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from desktop_catalog import CatalogEntry
from desktop_icons import DesktopIconStore
root = Path(sys.argv[2])
store = DesktopIconStore(icon_roots=(root/'icons',), pixmap_roots=(root/'pixmaps',),
                         file_roots=(root,), trust_check=lambda p, i: True,
                         themes=('Native',), cache_dir=root/'persistent')
def fail_decode(*args):
    raise AssertionError('fresh process must reuse persisted pixels')
store._decode = fail_decode
pixels = store.render(CatalogEntry('editor', 'Editor', 0, ('/usr/bin/editor',),
                                   icon_name='native-editor'))
assert pixels is not None
import hashlib
print(hashlib.sha256(pixels).hexdigest())
'''
        result = subprocess.run([sys.executable, '-c', script,
                                 str(Path(__file__).resolve().parents[1] / 'linux'), str(self.root)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), icons.hashlib.sha256(expected).hexdigest())

    @unittest.skipUnless(os.name == 'posix', 'Linux cache directory defaults')
    def test_cache_default_uses_persistent_user_directory_not_runtime(self):
        with patch.dict(os.environ, {'XDG_CACHE_HOME': str(self.root / 'xdg'),
                                     'XDG_RUNTIME_DIR': str(self.root / 'runtime')}):
            self.assertEqual(icons._cache_directory(), self.root / 'xdg/mixos/icons-v1')
        for invalid in ('', 'relative/cache'):
            with patch.dict(os.environ, {'XDG_CACHE_HOME': invalid}), patch.object(Path, 'home', return_value=self.root):
                self.assertEqual(icons._cache_directory(), self.root / '.cache/mixos/icons-v1')

    def test_persistent_cache_still_checks_source_permissions_removal_and_content(self):
        path = self.png(self.pixmaps / 'native-editor.png')
        cache = self.root / 'persistent'
        red = self.store(cache_dir=cache).render(self.entry)
        self.denied.add(path)
        self.assertIsNone(self.store(cache_dir=cache).render(self.entry))
        self.denied.clear()
        self.png(path, color=(0, 255, 0, 255))
        green = self.store(cache_dir=cache).render(self.entry)
        self.assertNotEqual(red, green)
        self.assertEqual(self.pixel(green, 0, 0), b'\xe0\x07\xff')
        path.unlink()
        self.assertIsNone(self.store(cache_dir=cache).render(self.entry))

    def test_corrupt_and_truncated_disk_cache_regenerates_atomically(self):
        self.png(self.pixmaps / 'native-editor.png')
        cache = self.root / 'persistent'
        expected = self.store(cache_dir=cache).render(self.entry)
        target = next(cache.glob('*.rgb565'))
        for damage in (b'', b'MXI1' + b'x' * (12288 + 32), b'x' * 20000):
            target.write_bytes(damage)
            self.assertEqual(self.store(cache_dir=cache).render(self.entry), expected)
            self.assertEqual(target.stat().st_size, 12288 + 36)
            self.assertEqual(list(cache.glob('.mixicon-*.tmp')), [])

    def test_persistent_cache_bounds_sizes_and_abandoned_write_cleanup(self):
        path = self.png(self.pixmaps / 'native-editor.png')
        cache = self.root / 'persistent'
        store = self.store(cache_dir=cache)
        store._disk.limit = store.MAX_CACHE = 2
        first = store.render(self.entry)
        abandoned = cache / '.mixicon-interrupted.tmp'
        abandoned.write_bytes(b'incomplete')
        abandoned.chmod(0o600)
        for color in ((0, 255, 0, 255), (0, 0, 255, 255)):
            self.png(path, color=color)
            self.assertNotEqual(store.render(self.entry), first)
            self.assertLessEqual(len(list(cache.glob('*.rgb565'))), 2)
        self.assertFalse(abandoned.exists())
        # Conversion size is part of the key, so a 32px image cannot serve 64px.
        small = self.store(size=32, cache_dir=cache).render(self.entry)
        self.assertEqual(len(small), 32 * 32 * 3)
        self.assertEqual(len(self.store(cache_dir=cache).render(self.entry)), 64 * 64 * 3)

    def test_unwritable_cache_is_optional_and_misses_are_not_persisted(self):
        cache = self.root / 'persistent'
        self.assertIsNone(self.store(cache_dir=cache).render(self.entry))
        self.assertFalse(cache.exists())
        self.png(self.pixmaps / 'native-editor.png')
        cache.write_bytes(b'not a directory')
        self.assertIsNotNone(self.store(cache_dir=cache).render(self.entry))
        self.assertEqual(cache.read_bytes(), b'not a directory')

    def test_disk_cache_rejects_symlink_directory_or_pixel_file(self):
        self.png(self.pixmaps / 'native-editor.png')
        cache = self.root / 'persistent'
        expected = self.store(cache_dir=cache).render(self.entry)
        target = next(cache.glob('*.rgb565'))
        original = target.read_bytes()
        actual = self.root / 'elsewhere'
        actual.write_bytes(original)
        target.unlink()
        try:
            target.symlink_to(actual)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(str(exc))
        # Ignore the link and atomically replace it; never overwrite its target.
        self.assertEqual(self.store(cache_dir=cache).render(self.entry), expected)
        self.assertFalse(target.is_symlink())
        self.assertEqual(actual.read_bytes(), original)
        linked = self.root / 'linked-cache'
        linked.symlink_to(cache, target_is_directory=True)
        with patch.object(icons._DiskIconCache, 'save') as save:
            self.assertIsNone(icons._DiskIconCache(linked, 128).load(target.stem, 12288))
            save.assert_not_called()

    @unittest.skipUnless(os.name == 'posix', 'POSIX private cache permissions')
    def test_public_disk_cache_does_not_override_source(self):
        self.png(self.pixmaps / 'native-editor.png')
        cache = self.root / 'persistent'
        expected = self.store(cache_dir=cache).render(self.entry)
        target = next(cache.glob('*.rgb565'))
        for public in (cache, target):
            mode = public.stat().st_mode
            public.chmod(0o777)
            store = self.store(cache_dir=cache)
            with patch.object(store, '_decode', wraps=store._decode) as decode:
                self.assertEqual(store.render(self.entry), expected)
                decode.assert_called_once()
            public.chmod(mode)

    def test_never_launches_external_conversion_tools(self):
        self.png(self.pixmaps / 'native-editor.png')
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('no shell')), \
                patch.object(os, 'system', side_effect=AssertionError('no shell')):
            self.assertIsNotNone(self.store().render(self.entry))


if __name__ == '__main__':
    unittest.main()
