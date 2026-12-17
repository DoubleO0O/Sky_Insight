"""The shareable image is the exact redacted preview, without desktop pixels."""

import io
from math import tau

import cairo
import gi

gi.require_version("PangoCairo", "1.0")
gi.require_version("Pango", "1.0")
from gi.repository import Pango, PangoCairo
from history import METRICS
from report import measure, utc

INK = (0.075, 0.14, 0.24)
MUTED = (0.31, 0.40, 0.52)
BLUE = (0.1, 0.35, 0.78)
PALETTE = (BLUE, (0.035, 0.52, 0.43), (0.55, 0.34, 0.75), (0.77, 0.39, 0.12))


def render(doc):
    rows = len(doc.metrics)
    note = doc.clock_note()
    member_lines = list(doc.member_summary())
    width, height = 1200, 258 + rows * 104 + len(member_lines) * 34 + (56 if note else 0)
    surface = cairo.ImageSurface(cairo.FORMAT_RGB24, width, height)
    ctx = cairo.Context(surface)
    ctx.set_source_rgb(0.951, 0.964, 0.985)
    ctx.paint()
    layout = PangoCairo.create_layout(ctx)

    def text(x, y, value, px=18, ink=INK, bold=False, *, right=1166):
        font = Pango.FontDescription()
        font.set_family("sans-serif")
        font.set_absolute_size(px * Pango.SCALE)
        if bold:
            font.set_weight(Pango.Weight.BOLD)
        layout.set_font_description(font)
        layout.set_text(value, -1)
        # Keep complete numbers and timestamps even with wider fallback fonts.
        while layout.get_pixel_size().width > right - x and px > 8:
            px -= 1
            font.set_absolute_size(px * Pango.SCALE)
            layout.set_font_description(font)
        ctx.set_source_rgb(*ink)
        ctx.move_to(x, y)
        PangoCairo.show_layout(ctx, layout)

    def rect(x, y, w, h, colour):
        ctx.set_source_rgb(*colour)
        ctx.rectangle(x, y, w, h)
        ctx.fill()

    rect(0, 0, width, 7, BLUE)
    text(44, 31, "天空洞察   /   监控摘要", 31, bold=True)
    text(1014, 39, "已脱敏  ·  UTC", 18, BLUE, True)
    text(46, 85, f"{utc(doc.points[0].wall_ms)}    至    {utc(doc.points[-1].wall_ms)}", 18, MUTED)
    text(863, 85, f"{len(doc.points)} 个样本    ·    {doc.gaps} 处间断", 18, MUTED)
    for x, title in ((48, "系统指标"), (289, "趋势"), (749, "峰值与发生时间"), (1044, "缺测次数")):
        text(x, 132, title, 16, MUTED, True)
    y = 164
    for index, key in enumerate(doc.metrics):
        name, unit = METRICS[key]
        peak = doc.peaks[key]
        color = PALETTE[index % len(PALETTE)]
        rect(34, y, 1132, 94, (1, 1, 1))
        rect(34, y, 5, 94, color)
        text(55, y + 19, name, 21, INK, True, right=274)
        text(55, y + 52, unit, 16, MUTED)
        text(1053, y + 29, str(doc.missing[key]), 23, INK, True)
        if peak:
            text(748, y + 12, measure(peak["value"], unit), 22, color, True, right=1028)
            text(748, y + 50, utc(peak["wall_ms"]), 16, MUTED, right=1028)
            limit = 100 if unit == "%" else max(peak["value"], 1)
            floor = min(0, min((getattr(p, key) or 0 for p in doc.points), default=0))
            ctx.set_source_rgb(*color)
            ctx.set_line_width(2.4)
            ctx.set_line_cap(cairo.LINE_CAP_ROUND)
            ctx.set_line_join(cairo.LINE_JOIN_ROUND)
            active = False
            for i, p in enumerate(doc.points):
                value = getattr(p, key)
                if value is None or p.gap:
                    active = False
                if value is None:
                    continue
                x = 286 + 405 * i / (len(doc.points) - 1) if len(doc.points) > 1 else 488.5
                z = y + 75 - min(1, max(0, (value - floor) / (limit - floor))) * 56
                if not active:
                    following = doc.points[i + 1] if i + 1 < len(doc.points) else None
                    if following is None or following.gap or getattr(following, key) is None:
                        ctx.new_sub_path()
                        ctx.arc(x, z, 2.5, 0, tau)
                    ctx.move_to(x, z)
                    active = True
                else:
                    ctx.line_to(x, z)
            ctx.stroke()
        else:
            text(289, y + 30, "无有效读数", 19, MUTED)
            text(750, y + 30, "—", 19, MUTED)
        y += 104
    if note:
        rect(34, y, 1132, 44, (1, 0.958, 0.866))
        text(49, y + 9, note, 18, (0.50, 0.25, 0.02), True)
        y += 56
    for index, line in enumerate(member_lines):
        text(49, y + 3, line, 18, INK, index == 0)
        y += 34
    text(47, y + 22, "缺测不作零值处理  ·  各行按自身量程绘制  ·  进程 CPU 按单核 100% 计算", 17, MUTED)
    stream = io.BytesIO()
    surface.write_to_png(stream)
    surface.finish()
    return stream.getvalue()
