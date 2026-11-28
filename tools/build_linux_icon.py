#!/usr/bin/env python3
"""Build the Linux entry from Google's official Material Symbols Rounded terminal.

The pinned local font is read-only. Reuse a private navigation rasterizer
instance with terminal U+EB8E and a 70px em, keeping the homepage game icon's
FILL0/wght400/GRAD0/opsz24 and em-preserving 960 -> 1000 UPEM conversion.
Only FreeType grayscale coverage and tight ink cropping are published.
No SVG conversion, hand drawing, stretching, font partition or device is used.

    py -3 -B tools/build_linux_icon.py
    py -3 -B tools/build_linux_icon.py --check

Both modes are offline. The existing game icon's pinned Apache-2.0 license
is copied to the new artifact directory; old MDI assets are left untouched.
--check rebuilds in memory and compares every output without writing files.
Recorded tools: fonttools==4.60.1, Pillow==11.2.1, FreeType 2.13.3.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile

from fontTools.ttLib import TTFont, TTLibError
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = "tools/build_linux_icon.py"
GENERATOR_VERSION = "2.0.0"
REUSED_GENERATOR = "tools/build_material_nav_icons.py"
DEFAULT_SOURCE = ROOT / "build/icons/MaterialSymbolsRounded.ttf"
DEFAULT_LICENSE = ROOT / "build/icons/material-game-icon/LICENSE.apache-2.0.txt"
DEFAULT_HEADER = ROOT / "firmware/esp32s3/main/mix_linux_icon.h"
DEFAULT_ARTIFACTS = ROOT / "build/icons/material-linux-icon"
UPSTREAM_COMMIT = "40a7a292a79d9394157e1ea24f83d52d5e17c556"
UPSTREAM_BASE = "https://raw.githubusercontent.com/google/material-design-icons/" + UPSTREAM_COMMIT + "/"
FONT_URL = UPSTREAM_BASE + "variablefont/MaterialSymbolsRounded%5BFILL,GRAD,opsz,wght%5D.ttf"
SOURCE_URL = FONT_URL
LICENSE_URL = UPSTREAM_BASE + "LICENSE"
SOURCE_SHA256 = "f1472f172c0fc4a922be22972e4752ccc54fe795ed82564ab6f6b097782f2dbc"
LICENSE_SHA256 = "58d1e17ffe5109a7ae296caafcadfdbe6a7d176f0bc4ab01e12a689b0499d8bd"
FAMILY = "Material Symbols Rounded"
GLYPH_NAME = "terminal"
CODEPOINT = 0xEB8E
SIZE = 70
AXES = {"FILL": 0.0, "wght": 400.0, "GRAD": 0.0, "opsz": 24.0}
SOURCE_UPEM = 960
MISANS_UPEM = 1000
LICENSE_FILE = "LICENSE.apache-2.0.txt"
ALPHA_FILE = "terminal-70.a8"
PNG_FILE = "terminal-70.png"
MANIFEST_FILE = "manifest.json"


class LinuxIconError(ValueError):
    """A pinned input or derived A8 resource violates the icon contract."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode("ascii")


def artifact_names() -> list[str]:
    return [ALPHA_FILE, PNG_FILE, LICENSE_FILE, MANIFEST_FILE]


def load_rasterizer():
    """Load an isolated module, without touching sys.modules or writing .pyc."""
    path = ROOT / REUSED_GENERATOR
    spec = importlib.util.spec_from_file_location("_linux_terminal_rasterizer", path)
    module = importlib.util.module_from_spec(spec)
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    # These are the only overrides; no shared navigation/game module is mutated.
    module.GLYPHS = {GLYPH_NAME: CODEPOINT}
    module.SIZE = SIZE
    for name in ("AXES", "SOURCE_SHA256", "LICENSE_SHA256", "SOURCE_UPEM",
                 "MISANS_UPEM", "FAMILY", "UPSTREAM_COMMIT", "FONT_URL", "LICENSE_URL"):
        if getattr(module, name) != globals()[name]:
            raise LinuxIconError("reused rasterizer policy differs: " + name)
    return module


def validate_source_hash(data: bytes) -> None:
    if digest(data) != SOURCE_SHA256:
        raise LinuxIconError("sourcefontSHA256 differs from the pinned Google upstream font")


def validate_font(font: TTFont) -> dict[str, object]:
    """Check actual Unicode cmap tables, glyph ID, Google identity and axes."""
    module = load_rasterizer()
    try:
        return module.validate_font(font)
    except module.MaterialNavIconError as exc:
        raise LinuxIconError(str(exc)) from exc


def validate_source(data: bytes) -> dict[str, object]:
    validate_source_hash(data)
    with TTFont(io.BytesIO(data), lazy=False, recalcTimestamp=False) as font:
        return validate_font(font)


def validate_license(data: bytes) -> None:
    if digest(data) != LICENSE_SHA256:
        raise LinuxIconError("upstream Apache-2.0 license SHA256 mismatch")


def validate_alpha(alpha: bytes, width: int, height: int) -> None:
    if not (0 < width <= SIZE and 0 < height <= SIZE):
        raise LinuxIconError("ink dimensions must fit the 70px em without resizing")
    if len(alpha) != width * height:
        raise LinuxIconError("A8 length must equal width * height")
    if not any(alpha):
        raise LinuxIconError("empty ink")
    if not any(0 < value < 255 for value in alpha):
        raise LinuxIconError("A8 must retain grayscale antialiasing")
    if Image.frombytes("L", (width, height), alpha).getbbox() != (0, 0, width, height):
        raise LinuxIconError("A8 must be tightly cropped to nonzero ink")


def rasterize(source_data: bytes) -> tuple[bytes, dict[str, object]]:
    validate_source_hash(source_data)
    module = load_rasterizer()
    try:
        alphas, record = module.rasterize(source_data)
    except module.MaterialNavIconError as exc:
        raise LinuxIconError(str(exc)) from exc
    alpha = alphas[GLYPH_NAME]
    # Retain actual cmap, glyph ID, copyright and outline/mask metadata returned
    # by the validated real font; never fabricate source identity from a label.
    reused = record["generator"]
    record["generator"] = {
        "path": GENERATOR, "version": GENERATOR_VERSION,
        "sha256": digest(Path(__file__).read_bytes()),
        "fonttools_version": reused["fonttools_version"],
        "reused_generator": {**reused, "overrides": {"GLYPHS": {GLYPH_NAME: CODEPOINT}, "SIZE": SIZE}},
    }
    record["usage"] = "Linux homepage entry, represented by the official terminal symbol (not a Linux brand logo)."
    validate_alpha(alpha, record["glyphs"][GLYPH_NAME]["bitmap"]["width"],
                   record["glyphs"][GLYPH_NAME]["bitmap"]["height"])
    return alpha, record


def render_header(alpha: bytes, record: dict[str, object]) -> bytes:
    if set(record["glyphs"]) != {GLYPH_NAME}:
        raise LinuxIconError("expected only the official terminal glyph")
    glyph = record["glyphs"][GLYPH_NAME]
    if glyph["actual_cmap_glyph"] != GLYPH_NAME or glyph["codepoint"] != f"U+{CODEPOINT:04X}":
        raise LinuxIconError("actual cmap must identify terminal U+EB8E")
    bitmap, source = glyph["bitmap"], record["source"]
    generator, rasterizer = record["generator"], record["rasterizer"]
    width, height = bitmap["width"], bitmap["height"]
    validate_alpha(alpha, width, height)
    if digest(alpha) != bitmap["alphaSHA256"]:
        raise LinuxIconError("alphaSHA256 mismatch")
    text = f"""/* Generated by {GENERATOR} v{GENERATOR_VERSION}; do not edit.
 * Linux entry: official terminal symbol, not a Linux brand logo.
 * Official glyphname: {GLYPH_NAME}; codepoint: U+{CODEPOINT:04X}.
 * Actual cmap glyph: {glyph['actual_cmap_glyph']}; source glyph ID: {glyph['source_glyph_id']}.
 * Source: Google {FAMILY}, {source['version']}.
 * {source['copyright']}
 * SPDX-License-Identifier: Apache-2.0
 * Upstream commit: {UPSTREAM_COMMIT}
 * Upstream font: {FONT_URL}
 * License: {LICENSE_URL}
 * Local license/manifest: build/icons/material-linux-icon/
 * sourcefontSHA256: {source['sourcefontSHA256']}
 * licenseSHA256: {LICENSE_SHA256}
 * Generator SHA256: {generator['sha256']}
 * Reused generator: {REUSED_GENERATOR}
 * Reused generator SHA256: {generator['reused_generator']['sha256']}
 * Fixed axes: FILL0/wght400/GRAD0/opsz24 (identical to sports_esports).
 * fontTools: {generator['fonttools_version']}
 * Rasterizer: Pillow {rasterizer['pillow_version']}; FreeType {rasterizer['freetype_version']}; BASIC
 * Raster em size: {SIZE}px; UPEM: {SOURCE_UPEM} -> {MISANS_UPEM} (same as homepage game icon).
 * Derivation: fixed-axis instancing, em-preserving UPEM conversion, FreeType A8.
 * Ink crop only; no hand drawing, retracing, resize, threshold or filtering.
 * WIDTH/HEIGHT describe ink, not a stretched {SIZE}px square.
 * Outline bbox at scaled UPEM: {glyph['outline_bbox_at_scaled_upem']}
 * Mask size/offset/ink bbox: {glyph['mask_size_px']} / {glyph['mask_offset_left_ascender_px']} / {glyph['ink_bbox_in_mask_px']}
 * Ink origin relative to left ascender: {glyph['ink_origin_left_ascender_px']}.
 * A8: row-major top-to-bottom; stride WIDTH; {len(alpha)} bytes; no padding.
 * alphaSHA256: {bitmap['alphaSHA256']}
 * Regenerate: py -3 -B tools/build_linux_icon.py
 * Verify offline: py -3 -B tools/build_linux_icon.py --check
 */
#ifndef MIX_LINUX_ICON_H
#define MIX_LINUX_ICON_H

#include <stdint.h>

#define MIX_LINUX_ICON_SIZE {SIZE}
#define MIX_LINUX_ICON_WIDTH {width}
#define MIX_LINUX_ICON_HEIGHT {height}

static const uint8_t mix_linux_icon_alpha[MIX_LINUX_ICON_WIDTH * MIX_LINUX_ICON_HEIGHT] = {{
"""
    text += "\n".join("    " + ", ".join(f"0x{value:02x}" for value in alpha[start:start + 16]) + ","
                      for start in range(0, len(alpha), 16))
    return (text + "\n};\n\n#endif /* MIX_LINUX_ICON_H */\n").encode("ascii")


def paths_overlap(first: Path, second: Path) -> bool:
    a, b = first.resolve(), second.resolve()
    return (os.path.normcase(str(a)) == os.path.normcase(str(b))
            or a in b.parents or b in a.parents
            or (a.exists() and b.exists() and a.samefile(b)))


def validate_paths(source: Path, license_source: Path, header: Path, artifacts: Path) -> None:
    outputs = [header, *(artifacts / name for name in artifact_names())]
    protected = [source, license_source, DEFAULT_SOURCE, DEFAULT_LICENSE,
                 ROOT / GENERATOR, ROOT / REUSED_GENERATOR, ROOT / "tools/build_material_icon.py",
                 ROOT / "firmware/esp32s3/main/mix_game_icon.h",
                 ROOT / "firmware/esp32s3/main/mix_nav_icons.h",
                 ROOT / "build/icons/material-game-icon", ROOT / "build/icons/material-nav-icons",
                 ROOT / "assets/icons/mdi-linux", ROOT / "build/font"]
    for i, first in enumerate(outputs):
        for second in [*outputs[i + 1:], *protected]:
            if paths_overlap(first, second):
                raise LinuxIconError(f"input/output paths must not alias: {first} / {second}")
    if paths_overlap(source, license_source):
        raise LinuxIconError("source and license paths must not alias")


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def build(source: Path = DEFAULT_SOURCE, header: Path = DEFAULT_HEADER,
          license_source: Path = DEFAULT_LICENSE, *, artifacts: Path = DEFAULT_ARTIFACTS,
          check: bool = False) -> dict[str, object]:
    validate_paths(source, license_source, header, artifacts)
    source_data, license_data = source.read_bytes(), license_source.read_bytes()
    validate_source_hash(source_data)
    validate_license(license_data)
    script_hashes = {ROOT / name: digest((ROOT / name).read_bytes())
                     for name in (GENERATOR, REUSED_GENERATOR)}
    alpha, record = rasterize(source_data)
    header_data = render_header(alpha, record)
    bitmap = record["glyphs"][GLYPH_NAME]["bitmap"]
    png_stream = io.BytesIO()
    Image.frombytes("L", (bitmap["width"], bitmap["height"]), alpha).save(
        png_stream, format="PNG", compress_level=9)
    png_data = png_stream.getvalue()
    record["outputs"] = {
        "header": {"file": "firmware/esp32s3/main/mix_linux_icon.h",
                   "sha256": digest(header_data), "bytes": len(header_data)},
        "alpha": {"file": ALPHA_FILE, "sha256": digest(alpha), "bytes": len(alpha)},
        "png": {"file": PNG_FILE, "sha256": digest(png_data), "bytes": len(png_data)},
    }
    payloads = [(header, header_data), (artifacts / ALPHA_FILE, alpha),
                (artifacts / PNG_FILE, png_data), (artifacts / LICENSE_FILE, license_data),
                (artifacts / MANIFEST_FILE, json_bytes(record))]
    if source.read_bytes() != source_data or license_source.read_bytes() != license_data:
        raise LinuxIconError("pinned inputs changed during generation")
    if any(digest(path.read_bytes()) != sha for path, sha in script_hashes.items()):
        raise LinuxIconError("generator changed during generation")
    if check:
        different = [str(path) for path, data in payloads if not path.is_file() or path.read_bytes() != data]
        if different:
            raise LinuxIconError("derived outputs differ or are missing; check never repairs files: " + ", ".join(different))
    else:
        for path, data in payloads:
            atomic_write(path, data)
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="read-only pinned official TTF")
    parser.add_argument("--license-source", type=Path, default=DEFAULT_LICENSE,
                        help="read-only pinned Google Apache-2.0 license; defaults to existing game artifact")
    parser.add_argument("--header", type=Path, default=DEFAULT_HEADER)
    parser.add_argument("--artifacts", type=Path, default=DEFAULT_ARTIFACTS)
    parser.add_argument("--check", action="store_true", help="offline byte comparison; never write")
    args = parser.parse_args(argv)
    try:
        record = build(args.source, args.header, args.license_source, artifacts=args.artifacts, check=args.check)
    except (LinuxIconError, OSError, TTLibError) as exc:
        print(f"Linux icon failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": "check passed" if args.check else "generated",
                      "sourcefontSHA256": record["source"]["sourcefontSHA256"],
                      "glyph": record["glyphs"][GLYPH_NAME]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
