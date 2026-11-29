#!/usr/bin/env python3
"""Build a standalone Windows executable (.exe) for Colab Monitor Dashboard."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def generate_icon(out_path: Path) -> None:
    from PIL import Image, ImageDraw, ImageFilter

    size = 256
    base = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    bg = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(bg).rounded_rectangle([14, 14, 242, 242], radius=58, fill=(246, 249, 254, 255))

    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    dg = ImageDraw.Draw(glow)
    dg.ellipse([18, 12, 168, 162], fill=(0, 122, 255, 58))
    dg.ellipse([110, 96, 245, 232], fill=(88, 86, 214, 48))
    glow = glow.filter(ImageFilter.GaussianBlur(26))

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([14, 14, 242, 242], radius=58, fill=255)
    base.paste(bg, (0, 0), mask)
    base.paste(glow, (0, 0), mask)

    ov = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    do = ImageDraw.Draw(ov)
    do.rounded_rectangle([14, 14, 242, 242], radius=58, outline=(203, 213, 225, 220), width=5)
    do.rounded_rectangle([40, 44, 216, 212], radius=36, fill=(255, 255, 255, 195), outline=(255, 255, 255, 255), width=4)
    do.arc([64, 68, 192, 196], start=135, end=380, fill=(0, 122, 255, 255), width=14)
    do.arc([88, 92, 168, 172], start=165, end=340, fill=(88, 86, 214, 230), width=11)
    do.ellipse([116, 120, 140, 144], fill=(22, 163, 74, 255))
    base = Image.alpha_composite(base, ov)
    base.save(
        out_path,
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )


def main() -> int:
    build_dir = ROOT / "build"
    dist_dir = ROOT / "dist"
    ico_path = build_dir / "colab_monitor.ico"
    build_dir.mkdir(parents=True, exist_ok=True)

    generate_icon(ico_path)

    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "run", "--with", "pywebview", "--with", "pyinstaller", "pyinstaller"]
    else:
        cmd = [sys.executable, "-m", "PyInstaller"]

    cmd += [
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "ColabMonitorDashboard",
        "--icon",
        str(ico_path),
        "--collect-submodules",
        "webview",
        "--collect-data",
        "webview",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(build_dir / "work"),
        "--specpath",
        str(build_dir / "spec"),
        str(ROOT / "colab_monitor.py"),
    ]
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, check=True)
    print(f"Done! Output binary is in: {dist_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
