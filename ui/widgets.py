"""Reusable GTK4 views. The model survives resorting and row recycling."""
from gi.repository import Gio, GObject, Gtk, Pango


def box(vertical=False, spacing=8, css=None, **kwargs):
    widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
                     spacing=spacing, **kwargs)
    if css:
        widget.add_css_class(css)
    return widget


def label(text="", css=None, align=0, **kwargs):
    widget = Gtk.Label(label=text, xalign=align, **kwargs)
    if css:
        widget.add_css_class(css)
    return widget


def button(title, callback, tip=None, icon=None, toggle=False):
    cls = Gtk.ToggleButton if toggle else Gtk.Button
    obj = cls(icon_name=icon) if icon else cls(label=title)
    obj.set_tooltip_text(tip or title)
    obj.update_property([Gtk.AccessibleProperty.LABEL], [title])
    obj.connect("toggled" if toggle else "clicked", callback)
    return obj


def plot(context, width, height, series, colour, ceiling=100, *, breaks=()):
    """A break starts a new run at this index. Only None discards a reading."""
    if not series or ceiling <= 0:
        return
    context.set_line_width(2)
    context.set_line_join(1)
    context.set_line_cap(1)
    floor = height - 2
    n = len(series)
    start = None
    last = 0
    for i, value in enumerate([*series, None]):
        if start is not None and (value is None or i in breaks):
            context.set_source_rgba(*colour, 0.96)
            context.stroke_preserve()
            context.line_to(last, floor)
            context.line_to(start, floor)
            context.close_path()
            context.set_source_rgba(*colour, 0.12)
            context.fill()
            start = None
        if value is None:
            continue
        last = 1 + (width - 2) * i / (n - 1) if n > 1 else width / 2
        y = floor - min(1.0, max(0.0, value / ceiling)) * (height - 5)
        if start is None:
            start = last
            context.move_to(last, y)
        context.line_to(last, y)


class Metric:
    def __init__(self, name, colour, hint):
        self.widget = box(spacing=12, css="metric", hexpand=True)
        self.widget.set_tooltip_text(hint)
        content = box(True, spacing=2)
        self.title = label(name, "muted")
        self.value = label("—", "value")
        self.note = label("", "caption")
        content.append(self.title)
        content.append(self.value)
        content.append(self.note)
        self.widget.append(content)
        self.chart = Gtk.DrawingArea(hexpand=True, valign=Gtk.Align.CENTER, content_height=46)
        self.chart.set_draw_func(self.draw)
        self.widget.append(self.chart)
        self.series = []
        self.breaks = ()
        self.colour = colour

    def update(self, value, note, series, *, breaks=()):
        self.value.set_text(value)
        self.note.set_text(note)
        self.series = series
        self.breaks = breaks
        self.chart.queue_draw()

    def draw(self, area, context, width, height):
        plot(context, width, height, self.series, self.colour, breaks=self.breaks)


class Slot(GObject.Object):
    """A viewport slot is never used as an operating-system identity."""

    def __init__(self):
        super().__init__()
        self.labels = {}
        self.text = ()
        self.retired = False

    def bind(self, index, widget):
        self.labels[index] = widget
        self.paint(index, widget)

    def paint(self, index, widget):
        text = self.text[index] if index < len(self.text) else ""
        if widget.get_text() != text:
            widget.set_text(text)
            if index == 0:
                widget.set_tooltip_text(text or None)
        if self.retired:
            widget.add_css_class("retired")
        else:
            widget.remove_css_class("retired")

    def update(self, fields, retired):
        if self.text == fields and self.retired == retired:
            return
        self.text, self.retired = fields, retired
        for i, widget in self.labels.items():
            self.paint(i, widget)


class Grid:
    COLUMNS = (
        ("进程名称", 162, 0), ("PID", 82, 1), ("状态", 96, 0),
        ("CPU", 96, 1), ("内存 · RSS", 120, 1), ("线程", 78, 1),
        ("UID", 82, 1), ("父 PID", 86, 1), ("Nice", 70, 1), ("虚拟内存", 126, 1),
    )

    def __init__(self, on_select):
        self.store = Gio.ListStore.new(Slot)
        self.selection = Gtk.SingleSelection.new(self.store)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        self.view = Gtk.ColumnView.new(self.selection)
        self.view.set_show_row_separators(True)
        self.view.set_single_click_activate(False)
        self.view.set_reorderable(True)
        self.columns = []
        self.on_select = on_select
        self.painting = False
        self.slots = []
        self.selection.connect("notify::selected", self.selected)
        for index, (title, width, align) in enumerate(self.COLUMNS):
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self.create_label, index, align)
            factory.connect("bind", self.bind, index)
            factory.connect("unbind", self.unbind, index)
            column = Gtk.ColumnViewColumn.new(title, factory)
            column.set_resizable(True)
            column.set_expand(index == 0)
            column.set_fixed_width(width)
            column.set_visible(index < 7)
            self.view.append_column(column)
            self.columns.append(column)
        self.widget = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self.widget.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.widget.set_child(self.view)
        self.widget.add_css_class("surface")

    @staticmethod
    def create_label(factory, item, index, align):
        text = label("", "cell", align, ellipsize=Pango.EllipsizeMode.END)
        if index == 0:
            text.add_css_class("process-name")
        if index == 3:
            text.add_css_class("cpu-cell")
        item.set_child(text)

    @staticmethod
    def bind(factory, item, index):
        item.get_item().bind(index, item.get_child())

    @staticmethod
    def unbind(factory, item, index):
        slot = item.get_item()
        if slot and slot.labels.get(index) is item.get_child():
            slot.labels.pop(index, None)

    def selected(self, selection, prop):
        if not self.painting:
            self.on_select(selection.get_selected())

    def render(self, table, reveal=False):
        self.painting = True
        try:
            n = len(table.rows)
            before = len(self.slots)
            if n > before:
                new = [Slot() for _ in range(n - before)]
                self.slots.extend(new)
                self.store.splice(before, 0, new)
            elif n < before:
                self.store.splice(n, before - n, [])
                del self.slots[n:]
            for index, slot in enumerate(self.slots):
                slot.update(table.fields(index), bool(table.rows[index].get("exited")))
            target = table.order.index(table.selected) if table.selected in table.order else Gtk.INVALID_LIST_POSITION
            if self.selection.get_selected() != target:
                self.selection.set_selected(target)
            if reveal and target != Gtk.INVALID_LIST_POSITION:
                self.view.scroll_to(target, None, Gtk.ListScrollFlags.NONE, None)
        finally:
            self.painting = False
