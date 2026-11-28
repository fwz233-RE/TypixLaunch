#!/usr/bin/env python3
"""Install the EVA Plymouth boot animation on a Raspberry Pi.

The source asset is kept as a WebM file and converted locally to PNG frames,
because Plymouth's script plugin cannot decode video files during early boot.
The installer only changes the Plymouth theme and initramfs on the selected
host. It does not change the boot target, display manager, or kernel command
line.

    $env:MIXOS_SSH_PASSWORD='pi'
    py -3.12 tools/deploy_eva_boot_animation.py --host 192.168.1.50
    py -3.12 tools/deploy_eva_boot_animation.py --host 192.168.1.50 --dry-run
"""
from __future__ import annotations

import argparse
import io
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

from remote import Remote

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ASSET = ROOT / "assets" / "eva-nerv.webm"
THEME = "typix-eva"
REMOTE_THEME_DIR = f"/usr/share/plymouth/themes/{THEME}"
REMOTE_STAGE = "/tmp/typix-eva-plymouth.tar.gz"
FPS = 12
WIDTH = 1024
HEIGHT = 768


def make_script(frame_count: int) -> str:
    image_lines = "\n".join(
        f'frames[{index}] = Image("frame-{index + 1:03d}.png");'
        for index in range(frame_count)
    )
    return f"""# Typix EVA boot animation. Generated from the local WebM asset.
frame_count = {frame_count};
frame_rate = {FPS};
frames = [];
{image_lines}

sprite = Sprite(frames[0]);
sprite.SetPosition(0, 0, -100);
frame = 0;
finished = 0;

fun refresh_callback()
{{
  if (finished == 0)
    {{
      sprite.SetImage(frames[frame]);
      if (frame >= frame_count - 1)
        finished = 1;
      else
        frame += 1;
    }}
}}

# Play the five-second asset once. Do not wrap to frame zero: Plymouth can
# remain active across the initramfs-to-root handoff for longer than the clip.
Plymouth.SetRefreshRate(frame_rate);
Plymouth.SetRefreshFunction(refresh_callback);

# Keep diagnostic boot messages from covering the artwork during normal boot.
message_sprite = Sprite();
message_sprite.SetPosition(0, 0, 10000);
fun display_message_callback(text)
{{
  message_sprite.SetOpacity(0);
}}
Plymouth.SetDisplayMessageFunction(display_message_callback);
"""


def make_plymouth_file() -> str:
    return """[Plymouth Theme]
Name=Typix EVA
Description=Typix EVA boot animation
ModuleName=script

[script]
ImageDir=/usr/share/plymouth/themes/typix-eva
ScriptFile=/usr/share/plymouth/themes/typix-eva/typix-eva.script
"""


def build_archive(asset: Path, destination: Path) -> tuple[int, int]:
    if shutil.which("ffmpeg") is None:
        raise SystemExit("ffmpeg is required to convert the WebM asset.")
    if not asset.is_file():
        raise SystemExit(f"Animation asset not found: {asset}")

    with tempfile.TemporaryDirectory(prefix="typix-eva-") as temporary:
        frames = Path(temporary) / "frames"
        frames.mkdir()
        pattern = str(frames / "frame-%03d.png")
        command = [
            "ffmpeg", "-y", "-v", "error", "-i", str(asset),
            "-vf",
            f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={WIDTH}:{HEIGHT},fps={FPS}",
            pattern,
        ]
        subprocess.run(command, check=True)
        frame_paths = sorted(frames.glob("frame-*.png"))
        if not frame_paths:
            raise SystemExit("ffmpeg produced no animation frames.")

        with tarfile.open(destination, mode="w:gz") as archive:
            for frame in frame_paths:
                archive.add(frame, arcname=f"{THEME}/{frame.name}")
            script = make_script(len(frame_paths)).encode("ascii")
            info = tarfile.TarInfo(f"{THEME}/{THEME}.script")
            info.size = len(script)
            info.mode = 0o644
            info.mtime = int(time.time())
            archive.addfile(info, io.BytesIO(script))
            plymouth = make_plymouth_file().encode("ascii")
            info = tarfile.TarInfo(f"{THEME}/{THEME}.plymouth")
            info.size = len(plymouth)
            info.mode = 0o644
            info.mtime = int(time.time())
            archive.addfile(info, io.BytesIO(plymouth))
        return len(frame_paths), destination.stat().st_size


def install_script(stage: str) -> str:
    quoted_stage = shlex.quote(stage)
    return f"""set -eu
backup=/etc/plymouth/plymouthd.conf.typix-eva.before
if [ ! -e "$backup" ] && [ -e /etc/plymouth/plymouthd.conf ]; then
  cp -a /etc/plymouth/plymouthd.conf "$backup"
fi
install -d -m 0755 /usr/share/plymouth/themes/{THEME}
tar -xzf {quoted_stage} -C /usr/share/plymouth/themes
if grep -q '^Theme=' /etc/plymouth/plymouthd.conf 2>/dev/null; then
  sed -i 's/^Theme=.*/Theme={THEME}/' /etc/plymouth/plymouthd.conf
else
  printf '\\n[Daemon]\\nTheme={THEME}\\n' >> /etc/plymouth/plymouthd.conf
fi
update-initramfs -u -k all
printf 'theme={THEME}\\nframes=%s\\n' "$(find {REMOTE_THEME_DIR} -name 'frame-*.png' -type f | wc -l)"
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="192.168.1.50")
    parser.add_argument("--user", default="pi")
    parser.add_argument("--asset", type=Path, default=DEFAULT_ASSET)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    asset = args.asset if args.asset.is_absolute() else ROOT / args.asset
    with tempfile.TemporaryDirectory(prefix="typix-eva-package-") as temporary:
        package = Path(temporary) / "typix-eva-plymouth.tar.gz"
        frames, size = build_archive(asset, package)
        print(f"Prepared {frames} frames, package {size:,} bytes")
        if args.dry_run:
            return 0

        password = os.environ.get("MIXOS_SSH_PASSWORD")
        if not password:
            raise SystemExit("Set MIXOS_SSH_PASSWORD before deploying.")
        remote = Remote(args.host, args.user, password, Path(temporary))
        print(f"Uploading theme to {args.user}@{args.host}")
        remote.run(f"cat > {REMOTE_STAGE}", data=package.read_bytes(), timeout=120)
        result = remote.run(
            f"sudo -S -p '' bash -c {shlex.quote(install_script(REMOTE_STAGE))}",
            data=(password + "\n").encode(),
            timeout=300,
        )
        print(result.stdout.decode("utf-8", "replace"))
        remote.run(f"rm -f {REMOTE_STAGE}", check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
