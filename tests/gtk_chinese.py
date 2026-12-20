"""Check Pango glyph coverage using the fonts actually available to GTK."""

import os
import re
import sys
from pathlib import Path

if "--installed" in sys.argv:
    if (
        os.environ.get("SKY_TEST_SESSION") != "isolated"
        or os.environ.get("WLR_BACKENDS") != "headless"
        or not Path("/dev/virtio-ports/sky.results").is_char_device()
    ):
        raise SystemExit("Use a disposable Wayland guest")
    directory = Path("/usr/lib/sky-insight")
elif (
    os.environ.get("DISPLAY")
    and os.environ.get("SKY_INSIGHT_TEST_DISPLAY") == os.environ["DISPLAY"]
):
    directory = Path(__file__).resolve().parents[1] / "ui"
else:
    raise SystemExit("Use an isolated display")

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

source = "".join(path.read_text(encoding="utf-8") for path in directory.glob("*.py"))
characters = "".join(sorted(set(re.findall(r"[\u3400-\u9fff\uf900-\ufaff]", source))))
if not set("天空洞察强制结束取消").issubset(characters):
    raise SystemExit("Missing interface text")

for weight in ("normal", "bold"):
    label = Gtk.Label()
    label.set_markup(f'<span weight="{weight}">{characters}</span>')
    layout = label.get_layout()
    missing = layout.get_unknown_glyphs_count()
    if missing or layout.get_character_count() != len(characters):
        raise SystemExit(
            f"{weight} Chinese font coverage failed, {missing} missing glyphs"
        )
    print(f"PASS Chinese labels {weight} {len(characters)} characters")
