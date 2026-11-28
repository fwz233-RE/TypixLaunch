"""Portable catalog/security tests. Fixtures explicitly opt into local trust.

py -3 -m unittest discover -s tests -p test_desktop_catalog.py -v
py -3 tests/test_desktop_catalog.py --probe-target  # SSH, read-only, no deployment
"""
from dataclasses import FrozenInstanceError, replace
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import _support
import desktop_catalog as catalog


CHROMIUM = '''[Desktop Entry]
Type=Application
Name=Chromium Web Browser
Name[zh]=Chromium 浏览器
Name[zh_CN]=Chromium 网页浏览器
Exec=/usr/bin/chromium %U
TryExec=/usr/bin/chromium
Icon=chromium
Terminal=false
Actions=new-window;new-private-window;
[Desktop Action new-window]
Name=New Window
Exec=/usr/bin/chromium
[Desktop Action new-private-window]
Name=New Incognito Window
Exec=/usr/bin/chromium --incognito
'''
MOUSEPAD = '''[Desktop Entry]
Type=Application
Name=Mousepad
Exec=mousepad %U
Icon=org.xfce.mousepad
DBusActivatable=true
Actions=preferences;
[Desktop Action preferences]
Name=Mousepad Preferences
Exec=mousepad --preferences
'''


class DesktopCatalogTests(unittest.TestCase):
    def setUp(self):
        # POSIX mode/FIFO tests need a native filesystem, not a Windows mount.
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.apps = self.root / 'applications'
        self.apps.mkdir()
        self.other = self.root / 'other'
        self.other.mkdir()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.executables = {}
        self.denied = set()
        self.checked = []
        for name in ('foot', 'lxterminal', 'chromium', 'pcmanfm', 'mousepad', 'weston-flower',
                     'firefox', 'editor', 'python3', 'htop', 'sh', 'env', 'pkexec', 'footclient'):
            binary = self.bin / name
            binary.write_bytes(b'test fixture, never launched')
            binary.chmod(0o755)
            self.executables['/usr/bin/' + name] = binary
        self.reader = self.make_catalog()

    def trust(self, path, info):
        # Explicit test-only policy. Production still requires root-owned, protected
        # ancestors; local temp directories on Windows/POSIX do not satisfy that.
        return path not in self.denied

    def check_executable(self, path):
        self.checked.append(path)
        actual = self.executables.get(path)
        return actual is not None and catalog.is_safe_executable(
            actual, trust_check=self.trust, roots=(self.bin,))

    def make_catalog(self, roots=None, **kwargs):
        return catalog.DesktopCatalog(roots=(self.apps,) if roots is None else roots,
                                      executable_check=self.check_executable,
                                      trust_check=self.trust, locale=kwargs.pop('locale', 'zh_CN.UTF-8'),
                                      **kwargs)

    def simple(self, **changes):
        fields = {'Type': 'Application', 'Name': 'Installed application',
                  'Exec': 'editor', 'Icon': 'native-editor', 'Terminal': 'false'}
        fields.update(changes)
        return '[Desktop Entry]\n' + ''.join(k + '=' + v + '\n' for k, v in fields.items())

    def write(self, identifier='editor', text=None, root=None):
        path = (self.apps if root is None else root) / (identifier + '.desktop')
        path.write_text(self.simple() if text is None else text, encoding='utf-8')
        return path

    def test_real_general_apps_and_reviewed_overrides(self):
        self.write('chromium', CHROMIUM)
        self.write('org.xfce.mousepad', MOUSEPAD)
        self.write('foot', self.simple(Name='Foot', Exec='foot', Icon='foot'))
        self.write('firefox', self.simple(Name='Firefox', Exec='/usr/bin/firefox %u', Icon='firefox'))
        self.write('Org.Example.Editor', self.simple())
        entries = {e.id: e for e in self.reader.refresh()}
        self.assertEqual(len(entries), 5)
        self.assertEqual(entries['org.xfce.mousepad'].argv, ('/usr/bin/mousepad', '--disable-server'))
        self.assertEqual(entries['chromium'].title, 'Chromium 网页浏览器')
        self.assertEqual(entries['firefox'].argv, ('/usr/bin/firefox',))
        self.assertEqual(entries['org.example.editor'].desktop_id, 'Org.Example.Editor.desktop')
        for entry in entries.values():
            self.assertEqual((entry.mode, entry.cols, entry.rows), (1, 80, 28))
            self.assertTrue(entry.icon_name)
            self.assertEqual(len(entry.desktop_sha256), 64)

    def test_retroarch_vendor_tile_is_hidden_only_with_exact_valid_managed_entry(self):
        # Both entries used to look identical, but the vendor one omits the
        # Wayland software-rendering config and cannot start on this output.
        self.executables['/usr/bin/retroarch'] = self.executables['/usr/bin/editor']
        vendor = self.write('com.libretro.RetroArch', self.simple(Name='RetroArch', Exec='/usr/bin/retroarch %F'))
        self.assertEqual([e.id for e in self.reader.refresh()], ['com.libretro.retroarch'])
        managed = self.write('retroarch', self.simple(Name='RetroArch',
                            Exec='/usr/bin/retroarch --config=/etc/mixos/retroarch.cfg'))
        entries = self.reader.refresh()
        self.assertEqual([e.id for e in entries], ['retroarch'])
        self.assertTrue(self.reader.validate_launch_entry(entries[0]))
        self.denied.add(managed)
        self.assertEqual([e.id for e in self.reader.refresh()], ['com.libretro.retroarch'])
        self.denied.clear()
        self.write('retroarch', self.simple(Exec='/usr/bin/retroarch --other-config'))
        self.assertEqual(len(self.reader.refresh()), 2)
        self.write('retroarch', self.simple(Exec='/usr/bin/retroarch --config=/etc/mixos/retroarch.cfg'))
        self.write('retroarch', self.simple(Exec='/usr/bin/retroarch --config=/etc/mixos/retroarch.cfg'), root=self.other)
        duplicated = self.make_catalog(roots=(self.apps, self.other))
        self.assertEqual([e.id for e in duplicated.refresh()], ['com.libretro.retroarch'])

    def test_no_synthetic_entries_and_missing_executable(self):
        self.assertEqual(self.reader.refresh(), ())
        self.write(text=self.simple(Exec='not-installed'))
        self.assertEqual(self.reader.refresh(), ())
        self.write()
        self.assertEqual(len(self.reader.refresh()), 1)
        self.executables['/usr/bin/editor'].unlink()
        self.assertEqual(self.reader.refresh(), ())
        with patch.object(self.reader, 'executable_check', side_effect=OSError('denied')):
            self.assertEqual(self.reader.refresh(), ())

    def test_immutable_legacy_contract_and_defaults(self):
        self.write()
        entry = self.reader.refresh()[0]
        with self.assertRaises(FrozenInstanceError):
            entry.argv = ('/bin/sh',)
        with self.assertRaises(TypeError):
            catalog.CatalogEntry('x', 'x', 0, (), mode=0)
        legacy = catalog.CatalogEntry('x', 'x', 0, ())
        self.assertEqual(legacy.icon_name, '')
        self.assertFalse(catalog.validate_launch_entry(legacy))
        self.assertFalse(catalog.validate_launch_entry(None))
        with self.assertRaises(TypeError):
            catalog.APPROVED_GRAPHICAL['x'] = ()
        self.assertIn('/usr/local/share/applications', catalog.APP_ROOTS)
        self.assertNotIn('mixosd', catalog.__dict__)
        self.assertNotIn('protocol', catalog.__dict__)

    def test_wire_compatible_ids_and_original_identity(self):
        from protocol import app_list, unpack_app_list
        self.write('Org.Vendor.' + 'LongAppName' * 6)
        entry = self.reader.refresh()[0]
        self.assertRegex(entry.id, r'^[a-z0-9][a-z0-9._-]{0,31}$')
        self.assertTrue(entry.desktop_id.startswith('Org.Vendor.'))
        self.assertEqual(self.reader.refresh()[0].id, entry.id)
        packet = tuple(app_list(123, (entry,)))[0]
        self.assertEqual(unpack_app_list(packet)[3].id, entry.id)

    def test_quotes_escapes_field_codes_without_shell(self):
        self.write(text=self.simple(Name='Native Editor', Exec='"editor" "two words" %% %c %k %i %U'))
        entry = self.reader.refresh()[0]
        self.assertEqual(entry.argv, ('/usr/bin/editor', 'two words', '%', 'Native Editor',
                                     str(self.apps / 'editor.desktop'), '--icon', 'native-editor'))
        self.write(text=self.simple(Exec=r'editor "a\\"b" "back\\\\slash"'))
        self.assertEqual(self.reader.refresh()[0].argv, ('/usr/bin/editor', 'a"b', 'back\\slash'))
        self.write(text=self.simple(Name=r'Native\sEditor', Exec='editor %c'))
        self.assertEqual(self.reader.refresh()[0].argv[-1], 'Native Editor')

    def test_field_code_errors_and_shell_syntax_rejected(self):
        for value in ('editor %Z', 'editor %', 'editor --file=%f', 'editor %F %U',
                      'editor "%c"', "editor 'two words'", 'editor foo;bar', 'editor $(id)',
                      'editor `id`', 'editor && id', 'editor > output', 'A=B editor',
                      'editor "unterminated', 'editor --flag="two words"', r'editor \q'):
            with self.subTest(value=value):
                self.write(text=self.simple(Exec=value))
                self.assertEqual(self.reader.refresh(), ())

    def test_field_codes_are_not_recursively_expanded(self):
        self.write(text=self.simple(Name='Percent %k', Exec='editor %c %%k %d %D %n %N %v %m'))
        self.assertEqual(self.reader.refresh()[0].argv, ('/usr/bin/editor', 'Percent %k', '%k'))

    def test_tryexec_fixed_search_not_environment_path(self):
        self.write(text=self.simple(TryExec='editor'))
        with patch.dict(os.environ, {'PATH': str(self.root)}):
            self.assertEqual(self.reader.refresh()[0].argv, ('/usr/bin/editor',))
        for value in ('missing', 'editor --flag', '../editor', '', '/tmp/editor'):
            self.write(text=self.simple(TryExec=value))
            self.assertEqual(self.reader.refresh(), ())

    def test_approved_overrides_remain_strict(self):
        for value in ('chromium --no-sandbox', 'chromium --user-data-dir=/tmp/pwn',
                      'chromium https://example.com', 'chromium %i %k', 'chromium %U %F'):
            self.write('chromium', self.simple(Exec=value))
            self.assertEqual(self.reader.refresh(), ())
        self.write('chromium', CHROMIUM.replace('chromium --incognito', 'chromium --no-sandbox'))
        self.assertEqual(self.reader.refresh(), ())

    def test_terminal_apps_use_managed_foot(self):
        self.write('htop', self.simple(Exec='htop', Terminal='true', Icon='htop'))
        entry = self.reader.refresh()[0]
        self.assertEqual(entry.argv, ('/usr/bin/foot', '--', '/usr/bin/htop'))
        self.assertEqual(entry.mode, 1)
        self.assertTrue(self.reader.validate_launch_entry(entry))
        self.executables['/usr/bin/htop'].unlink()
        self.assertFalse(self.reader.validate_launch_entry(entry))
        self.assertEqual(self.reader.refresh(), ())

    def test_missing_terminal_wrapper_rejects_terminal_app(self):
        self.write('htop', self.simple(Exec='htop', Terminal='true'))
        self.executables['/usr/bin/foot'].unlink()
        self.assertEqual(self.reader.refresh(), ())

    def test_dispatchers_and_unmanaged_servers_rejected(self):
        for value in ('sh -c "evil"', 'env editor', 'pkexec editor', 'foot --server',
                      'footclient', 'python3 -c "evil"', 'python3 /tmp/user-script.py'):
            self.write(text=self.simple(Exec=value))
            self.assertEqual(self.reader.refresh(), ())

    def test_visibility_desktop_conditions_and_unsafe_overrides(self):
        for fields in ({'Hidden': 'true'}, {'NoDisplay': 'true'}, {'Hidden': 'TRUE'},
                       {'Type': 'Link'}, {'DBusActivatable': 'maybe'}, {'StartupNotify': 'yes'},
                       {'OnlyShowIn': 'GNOME;'}, {'NotShowIn': 'Weston;'}, {'Path': '/tmp'},
                       {'X-KDE-SubstituteUID': 'true'}, {'X-MixOS-Cols': '0'},
                       {'X-MixOS-Command': '/bin/sh'}, {'X-MixOS-Mode': 'terminal'}):
            with self.subTest(fields=fields):
                self.write(text=self.simple(**fields))
                self.assertEqual(self.reader.refresh(), ())
        self.write(text=self.simple(OnlyShowIn='Weston;', NotShowIn='GNOME;'))
        self.assertEqual(len(self.reader.refresh()), 1)

    def test_actions_never_add_launchers(self):
        self.write(text=self.simple(Actions='prefs;') +
                   '[Desktop Action prefs]\nName=Preferences\nExec=editor --preferences\n')
        self.assertEqual(len(self.reader.refresh()), 1)
        self.assertEqual(self.reader.refresh()[0].argv, ('/usr/bin/editor',))

    def test_invalid_sections_keys_and_actions(self):
        good = self.simple()
        for text in (good + '[DEFAULT]\n', good + '[Untrusted]\n', good + 'Exec=editor\n',
                     good.replace('[Desktop Entry]', '[Desktop Entry]garbage'),
                     good + 'Actions=missing;\n', good + 'Actions=a;a;\n',
                     good + '[Desktop Action missing]\nName=X\nExec=editor\n',
                     good + 'Actions=../../sh;\n'):
            self.write(text=text)
            self.assertEqual(self.reader.refresh(), ())

    def test_locale_fallback_and_title_limits(self):
        self.write('chromium', CHROMIUM)
        for locale, title in (('zh_CN.UTF-8', 'Chromium 网页浏览器'),
                              ('zh_TW.UTF-8', 'Chromium 浏览器'), ('C.UTF-8', 'Chromium Web Browser')):
            self.assertEqual(self.make_catalog(locale=locale).refresh()[0].title, title)
        (self.apps / 'chromium.desktop').unlink()
        for title in ('', ' ', 'x' * 65, 'bad\x1bname', 'bad\u202ename'):
            self.write(text=self.simple(Name=title))
            self.assertEqual(self.reader.refresh(), ())
        self.write(text=self.simple(Name='x' * 64))
        self.assertEqual(len(self.reader.refresh()), 1)

    def test_icon_metadata_preserved_and_absent_not_substituted(self):
        for icon in ('vendor-native', '/usr/share/pixmaps/vendor.png', ''):
            self.write(text=self.simple(Icon=icon))
            self.assertEqual(self.reader.refresh()[0].icon_name, icon)
        self.write(text=self.simple().replace('Icon=native-editor\n', ''))
        self.assertEqual(self.reader.refresh()[0].icon_name, '')
        for icon in ('../icon', 'file:///tmp/icon', 'bad icon', 'bad\x1bicon'):
            self.write(text=self.simple(Icon=icon))
            self.assertEqual(self.reader.refresh(), ())

    def test_nested_desktop_basename_and_collision(self):
        nested = self.apps / 'vendor'
        nested.mkdir()
        self.write('Editor', root=nested)
        entry = self.reader.refresh()[0]
        self.assertEqual(entry.id, 'vendor-editor')
        self.assertEqual(entry.desktop_id, 'vendor-Editor.desktop')
        self.write('vendor-Editor')
        self.assertEqual(self.reader.refresh(), ())

    def test_duplicate_normalized_ids_fail_closed(self):
        self.write('Editor')
        self.write('editor', root=self.other, text='[broken')
        self.assertEqual(self.make_catalog(roots=(self.apps, self.other)).refresh(), ())
        self.assertEqual(self.make_catalog(roots=(self.other, self.apps)).refresh(), ())
        self.assertEqual(self.make_catalog(roots=(self.apps, self.apps)).refresh(), ())

    def test_default_requires_real_root_trust_even_with_executable_fixture(self):
        self.write()
        strict = catalog.DesktopCatalog(roots=(self.apps,), executable_check=self.check_executable)
        self.assertEqual(strict.refresh(), ())  # temp ancestor is writable / Windows is untrusted
        for path in (self.apps, self.apps / 'editor.desktop', self.root):
            self.denied.add(path)
            self.assertEqual(self.reader.refresh(), ())
            self.denied.clear()

    def test_production_owner_and_mode_policy(self):
        for uid, mode, expected in ((0, stat.S_IFREG | 0o644, True),
                                    (1000, stat.S_IFREG | 0o644, False),
                                    (0, stat.S_IFREG | 0o664, False),
                                    (0, stat.S_IFDIR | 0o777, False),
                                    (0, stat.S_IFLNK | 0o777, True),
                                    (1000, stat.S_IFLNK | 0o777, False)):
            info = os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))
            with patch.object(catalog.os, 'name', 'posix'):
                self.assertEqual(catalog.root_trusted('/fixture', info), expected)

    def test_revalidate_snapshot_and_source_not_supplied_path(self):
        path = self.write()
        entry = self.reader.refresh()[0]
        self.assertTrue(self.reader.validate_launch_entry(entry))
        for forged in (replace(entry, argv=('/usr/bin/sh',)), replace(entry, title='Forged'),
                       replace(entry, desktop_path=str(self.other / 'editor.desktop')),
                       replace(entry, desktop_sha256='0' * 64), replace(entry, icon_name='changed'),
                       replace(entry, desktop_id='other.desktop'), replace(entry, id='missing')):
            self.assertFalse(self.reader.validate_launch_entry(forged))
        path.write_text(self.simple() + '# harmless package update\n', encoding='utf-8')
        self.assertFalse(self.reader.validate_launch_entry(entry))
        path.unlink()
        self.assertFalse(self.reader.validate_launch_entry(entry))

    def test_global_validator_uses_fixed_default_roots(self):
        self.write()
        entry = self.reader.refresh()[0]
        self.assertFalse(catalog.validate_launch_entry(entry))
        with patch.object(catalog, 'DesktopCatalog') as factory:
            factory.return_value.validate_launch_entry.return_value = True
            self.assertTrue(catalog.validate_launch_entry(entry))
            factory.assert_called_once_with(locale=entry.locale, include_demo=False)
            factory.return_value.validate_launch_entry.assert_called_once_with(entry)

    def test_revalidate_executable_permissions_and_duplicates(self):
        self.write()
        reader = self.make_catalog(roots=(self.apps, self.other))
        entry = reader.refresh()[0]
        self.denied.add(self.executables['/usr/bin/editor'])
        self.assertFalse(reader.validate_launch_entry(entry))
        self.denied.clear()
        self.write(root=self.other)
        self.assertFalse(reader.validate_launch_entry(entry))

    def test_symlink_executable_follows_trusted_target_and_checks_chain(self):
        link = self.bin / 'python-link'
        target = self.executables['/usr/bin/python3']
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(str(exc))
        check = lambda p: catalog.is_safe_executable(p, roots=(self.bin,), trust_check=self.trust)
        self.assertTrue(check(link))
        for denied in (link, target, target.parent):
            self.denied.add(denied)
            self.assertFalse(check(link))
            self.denied.clear()
        link.unlink()
        link.symlink_to(self.apps)
        self.assertFalse(check(link))
        link.unlink()
        link.symlink_to(link)
        self.assertFalse(check(link))

    def test_symlink_desktop_and_symlink_root_rejected(self):
        real = self.write(root=self.other)
        link = self.apps / 'editor.desktop'
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(str(exc))
        self.assertEqual(self.reader.refresh(), ())
        directory = self.root / 'linked'
        directory.symlink_to(self.other, target_is_directory=True)
        self.assertEqual(self.make_catalog(roots=(directory,)).refresh(), ())

    def test_file_swapped_before_open_rejected(self):
        path = self.write()
        replacement = self.root / 'replacement.desktop'
        replacement.write_text(self.simple(), encoding='utf-8')
        real_open = os.open
        swapped = []
        def opening(target, flags, *args, **kwargs):
            if Path(target) == path and not swapped:
                replacement.replace(path)
                swapped.append(True)
            return real_open(target, flags, *args, **kwargs)
        with patch.object(catalog.os, 'open', opening):
            self.assertEqual(self.reader.refresh(), ())
        self.assertEqual(swapped, [True])

    def test_size_scan_depth_and_content_bounds(self):
        path = self.write()
        for data in (b'x' * (self.reader.MAX_FILE + 1), b'\xff', b'\0', b'',
                     b'[Desktop Entry]\nName=bad\n continuation\n'):
            path.write_bytes(data)
            self.assertEqual(self.reader.refresh(), ())
        self.write()
        (self.apps / 'unrelated').touch()
        self.reader.MAX_SCANNED = 1
        self.assertEqual(self.reader.refresh(), ())
        self.reader.MAX_SCANNED = 4096
        self.reader.MAX_DEPTH = 0
        (self.apps / 'child').mkdir()
        self.assertEqual(self.reader.refresh(), ())

    def test_no_execution_apis(self):
        self.write()
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('no execution')), \
                patch.object(subprocess, 'run', side_effect=AssertionError('no execution')), \
                patch.object(os, 'system', side_effect=AssertionError('no execution')):
            self.assertEqual(len(self.reader.refresh()), 1)

    def test_homepage_ids_stay_reserved_even_with_valid_desktop_commands(self):
        for identifier in ('notes', 'translate', 'shell', 'agent'):
            self.write(identifier, self.simple(Exec='editor'))
        self.assertEqual(self.reader.refresh(), ())
        self.assertEqual(self.make_catalog(include_demo=True).refresh(), ())
        self.write('another-editor', self.simple(Exec='editor'))
        self.assertEqual([e.id for e in self.reader.refresh()], ['another-editor'])

    def test_demo_needs_real_record_and_explicit_opt_in(self):
        self.write('weston-flower', self.simple(Exec='weston-flower'))
        self.assertEqual(self.reader.refresh(), ())
        self.assertEqual(len(self.make_catalog(include_demo=True).refresh()), 1)

    @unittest.skipIf(os.name == 'nt', 'POSIX mode bits/FIFO')
    def test_fifo_and_nonexecutable_and_setuid(self):
        os.mkfifo(self.apps / 'editor.desktop')
        self.assertEqual(self.reader.refresh(), ())
        binary = self.executables['/usr/bin/editor']
        for mode in (0o644, 0o4755, 0o2755):
            binary.chmod(mode)
            self.assertFalse(self.check_executable('/usr/bin/editor'))


def probe_target():
    """Load current modules into remote memory only; no installed files are changed."""
    import json
    sources = {name: (_support.ROOT / 'linux' / (name + '.py')).read_text(encoding='utf-8')
               for name in ('desktop_catalog', 'desktop_icons')}
    program = '''import sys,types,json,time,configparser
sys.dont_write_bytecode=True
sources=json.loads(%r)
for name,source in sources.items():
    module=types.ModuleType(name); sys.modules[name]=module
    exec(compile(source,name+'.py','exec'),module.__dict__)
from desktop_catalog import DesktopCatalog,validate_launch_entry,is_safe_executable
from desktop_icons import DesktopIconStore
start=time.monotonic(); c=DesktopCatalog(locale='C'); entries=c.refresh(); store=DesktopIconStore()
print('THEMES', [name for name,_ in store.themes])
hits=0
for entry in entries:
    image=store.render(entry); hits+=image is not None
    print(json.dumps({'id':entry.id,'title':entry.title,'argv':entry.argv,'icon':entry.icon_name,'bytes':len(image) if image else 0,'valid':validate_launch_entry(entry)},ensure_ascii=True))
print('TOTAL',len(entries),'ICONS',hits,'SECONDS',round(time.monotonic()-start,3))
print('PYTHON_SYMLINK_SAFE',is_safe_executable('/usr/bin/python3'))
from pathlib import Path
for p in sorted(Path('/usr/share/applications').glob('*.desktop')):
    if any(e.desktop_path==str(p) for e in entries): continue
    f=configparser.ConfigParser(interpolation=None,strict=False); f.read(p)
    if f['Desktop Entry'].get('NoDisplay')=='true' or f['Desktop Entry'].get('Hidden')=='true': continue
    try: c._entry(p.stem.lower(),p.read_bytes(),p,p.name)
    except Exception as exc: print('EXCLUDED',p.name,type(exc).__name__,str(exc))
''' % json.dumps(sources)
    result = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                             'pi@192.168.1.22', 'python3', '-B', '-'], input=program,
                            text=True, encoding='utf-8', capture_output=True, timeout=180)
    print(result.stdout)
    print(result.stderr, file=sys.stderr)
    raise SystemExit(result.returncode)


if __name__ == '__main__':
    if '--probe-target' in sys.argv:
        probe_target()
    unittest.main()
