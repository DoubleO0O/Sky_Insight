"""GTK monitor surfaces. Every window reads the application's shared history."""

import secrets
import time
from itertools import islice

from devices import quantity, speed
from gi.repository import Gdk, GLib, GObject, Gtk, Pango
from history import METRICS, SENSOR_METRICS
from layouts import places
from model import percent, stamp
from widgets import box, button, label, plot


def rgb(colour):
    return tuple(int(colour[i:i+2], 16) / 255 for i in (1, 3, 5))


def output_id(monitor, index):
    return monitor.get_connector() or f"显示器 {index + 1}"


def monitors(model):
    return {output_id(m, i): m for i, m in enumerate(model) if m.is_valid()}


class Tile:
    def __init__(self, board, index, item):
        self.board, self.item, self.index = board, item, index
        self.colour = rgb(item["colour"])
        self.widget = box(True, 4, "surface", hexpand=True, vexpand=True)
        self.widget.add_css_class("screen-tile")
        self.widget.set_size_request(138, 78 if board.mini else 108)
        self.header = box(spacing=6)
        self.header.append(label(METRICS[item["metric"]][0], "muted", hexpand=True,
                                 ellipsize=Pango.EllipsizeMode.END))
        self.at = label("", "caption", align=1)
        self.header.append(self.at)
        self.widget.append(self.header)
        self.number = label("建立基线", "screen-number", ellipsize=Pango.EllipsizeMode.END,
                            vexpand=item["view"] == "number", valign=Gtk.Align.CENTER)
        self.widget.append(self.number)
        self.series = []
        self.breaks = ()
        self.limit = 100
        self.chart = Gtk.DrawingArea(hexpand=True, vexpand=True, content_height=24 if board.mini else 38)
        self.chart.set_draw_func(self.draw)
        if item["view"] == "graph":
            self.widget.append(self.chart)
        if board.editable:
            self.widget.set_cursor_from_name("grab")
            self.widget.set_focusable(True)
            click = Gtk.GestureClick()
            click.connect("pressed", lambda *_: board.controller.select(index))
            self.widget.add_controller(click)
            source = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
            source.connect("prepare", self.prepare)
            self.widget.add_controller(source)
            target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
            target.connect("drop", self.drop)
            self.widget.add_controller(target)

    def prepare(self, *_):
        return Gdk.ContentProvider.new_for_value(f"{self.board.nonce}.{self.index}")

    def drop(self, _target, text, _x, _y):
        prefix, _, number = text.partition(".")
        if prefix != self.board.nonce or not number.isdecimal() or len(number) > 2:
            return False
        source = int(number)
        if source >= len(self.board.tiles) or source == self.index:
            return False
        GLib.idle_add(self.board.controller.reorder, source, self.index, self.board.nonce)
        return True

    def update(self, points):
        key = self.item["metric"]
        value = getattr(points[-1], key)
        app = self.board.controller.app
        unit = METRICS[key][1]
        if app.stream_error or app.last_sample is None:
            text = "已过期"
        elif value is None:
            text = "缺测"
        elif unit == "%":
            text = percent(value)
        elif unit in ("MHz", "°C"):
            text = quantity(value, unit)
        else:
            text = speed(value, app.table.binary, app.bits and key in ("net_up", "net_down"))
        self.number.set_markup(f'<span foreground="{self.item["colour"]}">{text}</span>')
        self.at.set_text(stamp(points[-1].measured_at(key)))
        note = f"{METRICS[key][0]}    {text}    ·    {stamp(points[0].measured_at(key))} – {self.at.get_text()}"
        if key in SENSOR_METRICS:
            note += "    ·    硬件按单独周期更新"
        self.widget.set_tooltip_text(note)
        if self.item["view"] == "graph":
            self.breaks = {i for i, point in enumerate(points) if point.gap}
            self.series = [getattr(p, key) for p in points]
            if unit == "°C":
                floor = min(0, min(((v or 0) for v in self.series), default=0))
                self.series = [v - floor if v is not None else None for v in self.series]
            if unit != "%":
                self.limit = max(1, max((v or 0) for v in self.series))
            self.chart.queue_draw()

    def draw(self, _area, cr, width, height):
        plot(cr, width, height, self.series, self.colour, self.limit, breaks=self.breaks)


class Board:
    def __init__(self, controller, profile, *, editable=False, mini=False):
        self.controller, self.profile = controller, profile
        self.editable, self.mini = editable, mini
        self.widget = Gtk.Grid(column_homogeneous=True, row_homogeneous=True,
                               column_spacing=10, row_spacing=10, hexpand=True, vexpand=True)
        self.columns = 1 if mini else 3
        self.tiles = []
        self.last = 0
        self.rebuild()

    def rebuild(self):
        self.nonce = secrets.token_hex(10)
        for tile in self.tiles:
            self.widget.remove(tile.widget)
        self.tiles = []
        cards = self.profile["cards"]
        if self.mini:
            # A full-size tile can span two rows. Both mini readings must fit
            # together even if the main layout uses a four-cell card.
            cards = [dict(item, w=1, h=1) for item in cards[:2]]
        for i, (item, rect) in enumerate(zip(cards, places(cards, self.columns), strict=True)):
            tile = Tile(self, i, item)
            self.tiles.append(tile)
            self.widget.attach(tile.widget, *rect)
        self.update(force=True)

    def resize(self, width):
        columns = 1 if self.mini else max(1, min(4, width // 240))
        if columns != self.columns and width > 0:
            self.columns = columns
            self.rebuild()

    def update(self, force=False):
        now = time.monotonic()
        if not force and now - self.last < self.profile["refresh"] - 0.02:
            return
        points = list(islice(reversed(self.controller.app.timeline.points), 60))
        if not points:
            return
        self.last = now
        points.reverse()
        for tile in self.tiles:
            tile.update(points)


class Screen:
    def __init__(self, controller, profile, mode):
        self.controller, self.profile, self.mode = controller, profile, mode
        self.closed = False
        self.missing = False
        self.mini = mode == "mini"
        self.window = Gtk.ApplicationWindow(application=controller.app,
                                            default_width=300 if self.mini else 840,
                                            default_height=310 if self.mini else 520)
        self.window.add_css_class("insight")
        self.window.add_css_class("mini-screen" if self.mini else "monitor-screen")
        self.window.connect("close-request", self.close)
        self.window.connect("map", self.mapped)
        head = Gtk.HeaderBar()
        self.title = label("", "muted", ellipsize=Pango.EllipsizeMode.END)
        head.set_title_widget(self.title)
        head.pack_start(button("返回布局编辑", lambda _: controller.present(), icon="document-edit-symbolic"))
        if not self.mini:
            head.pack_end(button("切换全屏", self.toggle, icon="view-fullscreen-symbolic"))
        self.window.set_titlebar(head)
        self.board = Board(controller, profile, mini=self.mini)
        body = box(True, 4, "monitor-body")
        body.append(Gtk.ScrolledWindow(child=self.board.widget, hexpand=True, vexpand=True))
        self.info = label("", "caption", ellipsize=Pango.EllipsizeMode.END)
        body.append(self.info)
        self.window.set_child(body)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.key)
        self.window.add_controller(keys)
        self.sync()
        self.window.present()
        self.window.connect("notify::fullscreened", self.describe)
        self.describe()

    def mapped(self, window):
        surface = window.get_surface()
        surface.connect("notify::width", self.resize)
        self.resize(surface)

    def resize(self, surface, *_):
        if not self.closed:
            self.board.resize(surface.get_width() - 32)

    def sync(self):
        self.window.set_title(f"{self.profile['name']} · Sky Insight")
        self.title.set_text(self.profile["name"])
        self.window.set_opacity(self.profile["opacity"] / 100)
        self.board.rebuild()
        self.reconcile()

    def reconcile(self):
        if self.closed:
            return
        if self.mode == "fullscreen":
            target = self.profile["monitor"]
            outputs = monitors(self.controller.outputs)
            self.missing = bool(target and target not in outputs)
            if self.missing:
                self.window.unfullscreen()
                self.window.set_default_size(640, 410)
            elif target:
                self.window.fullscreen_on_monitor(outputs[target])
            else:
                self.window.fullscreen()
        else:
            self.window.unfullscreen()
            self.missing = False
        self.describe()

    def describe(self, *_):
        if self.missing:
            text = "显示器已断开，回到窗口模式。重连后尝试恢复。"
        elif self.mini:
            text = "布局前两项 · 置顶由桌面控制"
        elif self.window.is_fullscreen():
            text = "全屏    ·    Esc 返回窗口"
        elif self.mode == "fullscreen":
            text = "已请求全屏，等待桌面确认"
        else:
            text = "F11 全屏    ·    拖动窗口可更换显示器"
        self.info.set_text(text)
        self.info.set_tooltip_text(text)

    def key(self, _, key, *args):
        if key == Gdk.KEY_Escape and self.mode == "fullscreen" or key == Gdk.KEY_F11 and not self.mini:
            self.toggle()
        else:
            return False
        return True

    def toggle(self, *_):
        self.mode = "window" if self.mode == "fullscreen" else "fullscreen"
        self.reconcile()

    def close(self, *_):
        self.closed = True
        if self in self.controller.windows:
            self.controller.windows.remove(self)
        return False
