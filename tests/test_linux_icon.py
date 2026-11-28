"""Offline tests of Google's official terminal glyph for the Linux entry.

Run: py -3 -B -m unittest discover -s tests -p test_linux_icon.py -v
The default local font is required and actually rasterized (no opt-in skips).
No network, device, font partition, other generator or UI changes are needed.
"""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
import urllib.request

from fontTools.ttLib import TTFont
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]


def load_tool(name: str):
    path = ROOT / "tools" / (name + ".py")
    spec = importlib.util.spec_from_file_location("linux_test_" + name, path)
    module = importlib.util.module_from_spec(spec)
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    return module


linux = load_tool("build_linux_icon")
GOLDEN_ALPHA = "93162d6353d8d687becedb711cbf5b29a8896e4ce5c9b4c2bc1db11338104650"
GOLDEN_SIZE = (60, 48)
GOLDEN_GLYPH_ID = 1684


def read_header(data: bytes) -> tuple[tuple[int, int], bytes]:
    text = data.decode("ascii")
    matches = re.findall(r"^#define MIX_LINUX_ICON_(SIZE|WIDTH|HEIGHT) (\d+)$", text, re.MULTILINE)
    dimensions = {key: int(value) for key, value in matches}
    if len(matches) != 3 or dimensions != {"SIZE": 70, "WIDTH": 60, "HEIGHT": 48}:
        raise AssertionError("unexpected public bitmap dimensions")
    body = re.search(
        r"static const uint8_t mix_linux_icon_alpha\[MIX_LINUX_ICON_WIDTH \* MIX_LINUX_ICON_HEIGHT\] = \{(.*?)\};",
        text, re.DOTALL)
    if body is None or re.sub(r"0x[0-9a-f]{2}|[\s,]", "", body[1]):
        raise AssertionError("invalid row-major A8 declaration")
    if len(re.findall(r"static const uint8_t", text)) != 1:
        raise AssertionError("expected exactly one A8 array")
    return (dimensions["WIDTH"], dimensions["HEIGHT"]), bytes(
        int(value, 16) for value in re.findall(r"0x[0-9a-f]{2}", body[1]))


def snapshot(paths):
    return {p: (linux.digest(p.read_bytes()), p.stat().st_mtime_ns) for p in paths}


def protected_paths():
    files = [linux.DEFAULT_SOURCE, linux.DEFAULT_LICENSE, ROOT / linux.GENERATOR,
             ROOT / linux.REUSED_GENERATOR, ROOT / "tools/build_material_icon.py",
             ROOT / "firmware/esp32s3/main/mix_game_icon.h",
             ROOT / "firmware/esp32s3/main/mix_nav_icons.h"]
    for directory in ("build/icons/material-game-icon", "build/icons/material-nav-icons",
                      "assets/icons/mdi-linux", "build/font"):
        files.extend(p for p in (ROOT / directory).rglob("*") if p.is_file())
    return list(dict.fromkeys(files))


class LinuxIconTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.protected = snapshot(protected_paths())
        cls.source = linux.DEFAULT_SOURCE.read_bytes()
        cls.license = linux.DEFAULT_LICENSE.read_bytes()
        cls.header = linux.DEFAULT_HEADER.read_bytes()
        # Always run the actual fontTools + FreeType pipeline using the local
        # hash-pinned official font. All cached-result tests below use this ink.
        with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("offline rasterization")):
            cls.alpha, cls.record = linux.rasterize(cls.source)
        cls.glyph = cls.record["glyphs"]["terminal"]

    def cached_rasterization(self):
        return mock.patch.object(linux, "rasterize", side_effect=lambda data: (self.alpha, copy.deepcopy(self.record)))

    def test_fixed_google_source_and_apache_license_identity(self):
        self.assertEqual(linux.DEFAULT_SOURCE, ROOT / "build/icons/MaterialSymbolsRounded.ttf")
        self.assertEqual(linux.UPSTREAM_COMMIT, "40a7a292a79d9394157e1ea24f83d52d5e17c556")
        self.assertEqual(linux.SOURCE_SHA256, "f1472f172c0fc4a922be22972e4752ccc54fe795ed82564ab6f6b097782f2dbc")
        self.assertEqual(linux.LICENSE_SHA256, "58d1e17ffe5109a7ae296caafcadfdbe6a7d176f0bc4ab01e12a689b0499d8bd")
        self.assertEqual(linux.digest(self.source), linux.SOURCE_SHA256)
        source = linux.validate_source(self.source)
        self.assertEqual(source["family"], "Material Symbols Rounded")
        self.assertEqual(source["copyright"], "Copyright 2026 Google LLC.  All Rights Reserved.")
        self.assertEqual(source["source_units_per_em"], 960)
        self.assertEqual(source["glyphs"]["terminal"], {
            "codepoint": "U+EB8E", "actual_cmap_glyph": "terminal", "source_glyph_id": GOLDEN_GLYPH_ID})
        self.assertIn(b"Apache License", self.license)
        self.assertEqual(linux.digest(self.license), linux.LICENSE_SHA256)
        linux.validate_license(self.license)
        self.assertEqual((linux.DEFAULT_ARTIFACTS / linux.LICENSE_FILE).read_bytes(), self.license)
        for url in (linux.FONT_URL, linux.LICENSE_URL):
            self.assertIn("/google/material-design-icons/" + linux.UPSTREAM_COMMIT + "/", url)

    def test_actual_cmap_and_disagreeing_or_missing_mapping(self):
        with TTFont(io.BytesIO(self.source), recalcTimestamp=False) as font:
            best = font.getBestCmap()
            self.assertEqual(best[0xEB8E], "terminal")
            self.assertEqual(font.getGlyphID(best[0xEB8E]), GOLDEN_GLYPH_ID)
            other = next(table for table in font["cmap"].tables
                         if table.isUnicode() and table.format in (4, 12) and table.cmap is not best)
            original = other.cmap
            other.cmap = dict(original)
            other.cmap[0xEB8E] = ".notdef"
            with self.assertRaisesRegex(linux.LinuxIconError, "subtables disagree"):
                linux.validate_font(font)
            other.cmap = original
            for table in font["cmap"].tables:
                if table.isUnicode() and table.format in (4, 12):
                    table.cmap.pop(0xEB8E, None)
            with self.assertRaisesRegex(linux.LinuxIconError, "actual cmap"):
                linux.validate_font(font)

    def test_font_identity_and_variable_axis_tampering(self):
        with TTFont(io.BytesIO(self.source), recalcTimestamp=False) as font:
            with mock.patch.object(font["name"], "getDebugName", return_value="Not Google Material Symbols"):
                with self.assertRaisesRegex(linux.LinuxIconError, "identify Google"):
                    linux.validate_font(font)
            font["head"].unitsPerEm = 2048
            with self.assertRaisesRegex(linux.LinuxIconError, "unitsPerEm"):
                linux.validate_font(font)
            font["head"].unitsPerEm = 960
            font["fvar"].axes[0].axisTag = "WRNG"
            with self.assertRaisesRegex(linux.LinuxIconError, "variable axes"):
                linux.validate_font(font)
            del font["fvar"]
            with self.assertRaisesRegex(linux.LinuxIconError, "four-axis"):
                linux.validate_font(font)

    def test_golden_header_matches_actual_rasterization(self):
        size, alpha = read_header(self.header)
        self.assertEqual(size, GOLDEN_SIZE)
        self.assertEqual(alpha, self.alpha)
        self.assertEqual(linux.render_header(self.alpha, self.record), self.header)
        self.assertEqual(len(alpha), 2880)
        self.assertEqual(linux.digest(alpha), GOLDEN_ALPHA)
        self.assertIn(0, alpha)
        self.assertIn(255, alpha)
        self.assertEqual(len(set(alpha)), 80)
        self.assertEqual(sum(0 < value < 255 for value in alpha), 478)
        linux.validate_alpha(alpha, *size)

    def test_original_em_scale_and_ink_crop(self):
        self.assertEqual(linux.SIZE, 70)
        self.assertEqual(self.glyph["outline_bbox_at_scaled_upem"], [83, 167, 917, 833])
        self.assertEqual(self.glyph["mask_size_px"], [70, 59])
        self.assertEqual(self.glyph["mask_offset_left_ascender_px"], [0, 18])
        self.assertEqual(self.glyph["ink_bbox_in_mask_px"], [5, 0, 65, 48])
        self.assertEqual(self.glyph["ink_origin_left_ascender_px"], [5, 18])
        self.assertEqual(self.glyph["bitmap"]["stride_bytes"], 60)
        self.assertEqual(self.glyph["bitmap"]["nonzero_pixels"], 1856)
        self.assertEqual(Image.frombytes("L", GOLDEN_SIZE, self.alpha).getbbox(), (0, 0, 60, 48))

    def test_same_source_axes_and_homepage_em_with_isolated_reuse(self):
        nav, game = load_tool("build_material_nav_icons"), load_tool("build_material_icon")
        original_nav = (dict(nav.GLYPHS), nav.SIZE)
        private = linux.load_rasterizer()
        self.assertEqual(private.GLYPHS, {"terminal": 0xEB8E})
        self.assertEqual(private.SIZE, game.SIZE)
        self.assertEqual(linux.SIZE, game.SIZE)
        for attribute in ("AXES", "SOURCE_SHA256", "SOURCE_UPEM", "MISANS_UPEM", "FAMILY",
                          "UPSTREAM_COMMIT", "FONT_URL", "LICENSE_URL", "LICENSE_SHA256"):
            with self.subTest(attribute=attribute):
                self.assertEqual(getattr(linux, attribute), getattr(nav, attribute))
                self.assertEqual(getattr(linux, attribute), getattr(game, attribute))
        self.assertEqual(linux.AXES, {"FILL": 0.0, "wght": 400.0, "GRAD": 0.0, "opsz": 24.0})
        private.GLYPHS.clear()
        private.SIZE = 1
        self.assertEqual(linux.load_rasterizer().GLYPHS, {"terminal": 0xEB8E})
        self.assertEqual((nav.GLYPHS, nav.SIZE), original_nav)
        self.assertEqual((game.GLYPH_NAME, game.CODEPOINT, game.SIZE), ("sports_esports", 0xEA28, 70))

    def test_independent_game_pipeline_produces_identical_terminal_ink(self):
        game = load_tool("build_material_icon")
        with mock.patch.multiple(game, GLYPH_NAME="terminal", CODEPOINT=0xEB8E, SIZE=70):
            alpha, record = game.rasterize(self.source)
        self.assertEqual(alpha, self.alpha)
        self.assertEqual(record["bitmap"], self.glyph["bitmap"])
        for key in ("outline_bbox_at_scaled_upem", "mask_size_px", "mask_offset_left_ascender_px",
                    "ink_bbox_in_mask_px", "ink_origin_left_ascender_px"):
            self.assertEqual(record["rasterizer"][key], self.glyph[key])

    def test_header_and_manifest_carry_both_generator_hashes(self):
        text = self.header.decode("ascii")
        for required in (
            "#ifndef MIX_LINUX_ICON_H", "#include <stdint.h>",
            "Google Material Symbols Rounded", "Copyright 2026 Google LLC.",
            "SPDX-License-Identifier: Apache-2.0", "terminal; codepoint: U+EB8E",
            "Actual cmap glyph: terminal; source glyph ID: 1684", linux.FONT_URL, linux.LICENSE_URL,
            "sourcefontSHA256: " + linux.SOURCE_SHA256,
            "licenseSHA256: " + linux.LICENSE_SHA256, "alphaSHA256: " + GOLDEN_ALPHA,
            "Generator SHA256: " + linux.digest((ROOT / linux.GENERATOR).read_bytes()),
            "Reused generator: " + linux.REUSED_GENERATOR,
            "Reused generator SHA256: " + linux.digest((ROOT / linux.REUSED_GENERATOR).read_bytes()),
            "Fixed axes: FILL0/wght400/GRAD0/opsz24", "Raster em size: 70px; UPEM: 960 -> 1000",
            "Pillow 11.2.1; FreeType 2.13.3; BASIC", "fontTools: 4.60.1",
            "Ink crop only", "py -3 -B tools/build_linux_icon.py --check",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text)
        self.assertNotIn("Pictogrammers", text)
        generator = self.record["generator"]
        self.assertEqual(generator["path"], linux.GENERATOR)
        self.assertEqual(generator["sha256"], linux.digest((ROOT / linux.GENERATOR).read_bytes()))
        self.assertEqual(generator["reused_generator"]["path"], linux.REUSED_GENERATOR)
        self.assertEqual(generator["reused_generator"]["sha256"], linux.digest((ROOT / linux.REUSED_GENERATOR).read_bytes()))
        self.assertEqual(generator["reused_generator"]["overrides"], {"GLYPHS": {"terminal": 0xEB8E}, "SIZE": 70})

    def test_real_offline_check_and_artifact_bytes_are_readonly(self):
        paths = [*protected_paths(), linux.DEFAULT_HEADER,
                 *(linux.DEFAULT_ARTIFACTS / name for name in linux.artifact_names())]
        before = snapshot(paths)
        pycache = snapshot((ROOT / "tools/__pycache__").glob("*build_material_nav_icons*.pyc"))
        with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("offline check")), \
                mock.patch.object(linux, "atomic_write", side_effect=AssertionError("read-only check")):
            checked = linux.build(check=True)
        manifest = json.loads((linux.DEFAULT_ARTIFACTS / linux.MANIFEST_FILE).read_bytes())
        self.assertEqual(checked, manifest)
        self.assertEqual(checked["glyphs"]["terminal"], self.glyph)
        self.assertEqual((linux.DEFAULT_ARTIFACTS / linux.ALPHA_FILE).read_bytes(), self.alpha)
        with Image.open(linux.DEFAULT_ARTIFACTS / linux.PNG_FILE) as png:
            self.assertEqual(png.mode, "L")
            self.assertEqual(png.size, GOLDEN_SIZE)
            self.assertEqual(png.tobytes(), self.alpha)
        for key, path in (("header", linux.DEFAULT_HEADER),
                          ("alpha", linux.DEFAULT_ARTIFACTS / linux.ALPHA_FILE),
                          ("png", linux.DEFAULT_ARTIFACTS / linux.PNG_FILE)):
            self.assertEqual(manifest["outputs"][key]["sha256"], linux.digest(path.read_bytes()))
            self.assertEqual(manifest["outputs"][key]["bytes"], path.stat().st_size)
        self.assertEqual(before, snapshot(paths))
        self.assertEqual(pycache, snapshot((ROOT / "tools/__pycache__").glob("*build_material_nav_icons*.pyc")))

    def test_repeatable_without_font_clock_dependency(self):
        with mock.patch("fontTools.ttLib.tables._h_e_a_d.timestampNow", return_value=4100000000):
            alpha, record = linux.rasterize(self.source)
        self.assertEqual(alpha, self.alpha)
        self.assertEqual(record, self.record)

    def test_offline_generate_publishes_only_requested_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            header, artifacts = root / "mix_linux_icon.h", root / "artifacts"
            with self.cached_rasterization(), \
                    mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("offline build")):
                built = linux.build(header=header, artifacts=artifacts)
                self.assertEqual(linux.build(header=header, artifacts=artifacts, check=True), built)
            self.assertEqual(header.read_bytes(), self.header)
            self.assertEqual({p.name for p in root.iterdir()}, {header.name, artifacts.name})
            self.assertEqual({p.name for p in artifacts.iterdir()}, set(linux.artifact_names()))
            self.assertEqual((artifacts / linux.LICENSE_FILE).read_bytes(), self.license)

    def test_check_rejects_every_stale_or_missing_output_without_repair(self):
        with tempfile.TemporaryDirectory() as temp, self.cached_rasterization():
            root = Path(temp)
            header, artifacts = root / "mix_linux_icon.h", root / "artifacts"
            linux.build(header=header, artifacts=artifacts)
            for path in [header, *(artifacts / name for name in linux.artifact_names())]:
                original = path.read_bytes()
                path.write_bytes(original + b"stale")
                before = snapshot([p for p in root.rglob("*") if p.is_file()])
                with self.subTest(stale=path.name), self.assertRaisesRegex(linux.LinuxIconError, "differ or are missing"):
                    linux.build(header=header, artifacts=artifacts, check=True)
                self.assertEqual(before, snapshot(before))
                path.unlink()
                with self.subTest(missing=path.name), self.assertRaisesRegex(linux.LinuxIconError, "differ or are missing"):
                    linux.build(header=header, artifacts=artifacts, check=True)
                self.assertFalse(path.exists())
                path.write_bytes(original)

    def test_tampered_source_rejected_before_rasterization_or_publication(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, header, artifacts = root / "font.ttf", root / "out.h", root / "artifacts"
            source.write_bytes(self.source + b"\n")
            header.write_bytes(b"previous header")
            with mock.patch.object(linux, "rasterize") as rasterize:
                with self.assertRaisesRegex(linux.LinuxIconError, "sourcefontSHA256"):
                    linux.build(source=source, header=header, artifacts=artifacts)
                rasterize.assert_not_called()
            self.assertEqual(header.read_bytes(), b"previous header")
            self.assertFalse(artifacts.exists())
            with self.assertRaisesRegex(linux.LinuxIconError, "sourcefontSHA256"):
                linux.validate_source(source.read_bytes())

    def test_tampered_license_rejected_before_rasterization_or_publication(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            license_file, header, artifacts = root / "LICENSE", root / "out.h", root / "artifacts"
            license_file.write_bytes(self.license + b"\n")
            with mock.patch.object(linux, "rasterize") as rasterize:
                with self.assertRaisesRegex(linux.LinuxIconError, "license SHA256 mismatch"):
                    linux.build(header=header, license_source=license_file, artifacts=artifacts)
                rasterize.assert_not_called()
            self.assertFalse(header.exists())
            self.assertFalse(artifacts.exists())

    def test_input_change_during_generation_rejected_before_publication(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, license_file = root / "font.ttf", root / "LICENSE"
            for which in (source, license_file):
                source.write_bytes(self.source)
                license_file.write_bytes(self.license)

                def mutate(data):
                    which.write_bytes(which.read_bytes() + b"changed")
                    return self.alpha, copy.deepcopy(self.record)

                with mock.patch.object(linux, "rasterize", side_effect=mutate), \
                        mock.patch.object(linux, "atomic_write", side_effect=AssertionError("must not publish")), \
                        self.subTest(input=which.name), \
                        self.assertRaisesRegex(linux.LinuxIconError, "inputs changed"):
                    linux.build(source, root / "out.h", license_file, artifacts=root / "artifacts")
                self.assertFalse((root / "out.h").exists())

    def test_aliasing_inputs_generators_and_existing_resources_is_rejected(self):
        protected = [linux.DEFAULT_SOURCE, linux.DEFAULT_LICENSE, ROOT / linux.GENERATOR,
                     ROOT / linux.REUSED_GENERATOR, ROOT / "tools/build_material_icon.py",
                     ROOT / "firmware/esp32s3/main/mix_game_icon.h",
                     ROOT / "firmware/esp32s3/main/mix_nav_icons.h",
                     ROOT / "assets/icons/mdi-linux/linux.svg"]
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(linux, "rasterize") as rasterize:
            for header in [*protected, linux.DEFAULT_SOURCE.parent, linux.DEFAULT_ARTIFACTS / linux.ALPHA_FILE]:
                with self.subTest(header=header), self.assertRaisesRegex(linux.LinuxIconError, "alias"):
                    linux.build(header=header)
            for artifacts in (linux.DEFAULT_SOURCE, ROOT / "build/icons/material-game-icon",
                              ROOT / "build/icons/material-nav-icons", ROOT / "assets/icons/mdi-linux",
                              ROOT / "build/font"):
                with self.subTest(artifacts=artifacts), self.assertRaisesRegex(linux.LinuxIconError, "alias"):
                    linux.build(artifacts=artifacts)
            root = Path(temp)
            for header, artifacts in ((root / linux.ALPHA_FILE, root), (root / "artifacts", root / "artifacts")):
                with self.subTest(header=header), self.assertRaisesRegex(linux.LinuxIconError, "alias"):
                    linux.build(header=header, artifacts=artifacts)
            with self.assertRaisesRegex(linux.LinuxIconError, "alias"):
                linux.build(license_source=linux.DEFAULT_SOURCE)
            rasterize.assert_not_called()

    def test_hardlink_alias_is_rejected_without_modification(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, alias = root / "source.ttf", root / "alias.h"
            source.write_bytes(b"read-only sentinel")
            alias.hardlink_to(source)
            before = snapshot([source, alias])
            with self.assertRaisesRegex(linux.LinuxIconError, "alias"):
                linux.build(source=source, header=alias, artifacts=root / "artifacts")
            self.assertEqual(before, snapshot(before))

    def test_invalid_alpha_is_rejected(self):
        for alpha, width, height, message in (
            (b"", 0, 0, "dimensions"), (b"\x80" * 71, 71, 1, "dimensions"),
            (b"\x80", 2, 1, "length"), (b"\0", 1, 1, "empty"),
            (b"\0\xff", 2, 1, "antialiasing"), (b"\0\x80\0", 3, 1, "cropped"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(linux.LinuxIconError, message):
                linux.validate_alpha(alpha, width, height)

    def test_header_rejects_changed_alpha_digest_or_cmap(self):
        for field, value, message in (("alphaSHA256", "wrong hash", "alphaSHA256"),
                                      ("actual_cmap_glyph", "linux", "actual cmap")):
            record = copy.deepcopy(self.record)
            target = record["glyphs"]["terminal"]["bitmap"] if field == "alphaSHA256" else record["glyphs"]["terminal"]
            target[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(linux.LinuxIconError, message):
                linux.render_header(self.alpha, record)

    def test_cli_reports_check_failure_without_creating_directories(self):
        with tempfile.TemporaryDirectory() as temp, self.cached_rasterization():
            root = Path(temp)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = linux.main(["--check", "--header", str(root / "missing.h"),
                                     "--artifacts", str(root / "missing-artifacts")])
            self.assertEqual(result, 1)
            self.assertIn("differ or are missing", stderr.getvalue())
            self.assertEqual(list(root.iterdir()), [])

    def test_zz_source_game_nav_old_assets_and_font_partition_remain_unchanged(self):
        self.assertEqual(self.protected, snapshot(self.protected))
        self.assertEqual(set(self.protected), set(protected_paths()))


if __name__ == "__main__":
    unittest.main()
