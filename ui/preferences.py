"""Explicit, data-only display preferences for the normal window."""

from threading import Thread

from layouts import LayoutError, LayoutFile, config_path

# Stable IDs, independent of column position and translated captions.
COLUMNS = ("name", "pid", "state", "cpu", "rss", "threads", "uid", "ppid", "nice", "virtual")
FLAGS = ("dark", "normalized", "binary", "bits")


def validate(data):
    try:
        if (
            type(data) is not dict
            or set(data) != {"version", "columns", *FLAGS}
            or type(data["version"]) is not int
            or data["version"] != 1
            or not all(type(data[key]) is bool for key in FLAGS)
            or type(data["columns"]) is not list
            or len(data["columns"]) != len(COLUMNS)
        ):
            raise ValueError
        seen = set()
        for column in data["columns"]:
            if type(column) is not list or len(column) != 3:
                raise ValueError
            key, visible, width = column
            if (
                key not in COLUMNS
                or key in seen
                or type(visible) is not bool
                or (key == "name" and not visible)
                or type(width) is not int
                or not 1 <= width <= 4096
            ):
                raise ValueError
            seen.add(key)
    except (TypeError, ValueError) as exc:
        raise LayoutError("显示设置的内容或版本无效，已保留原文件。") from exc
    return data


def storage():
    return LayoutFile(config_path("display.json"), initial=lambda: None, check=validate)


class DisplaySettings:
    def __init__(self, app, menu):
        from widgets import box, button, label

        self.app = app
        self.file = storage()
        self.ready = False
        self.saving = False
        self.edited = False
        self.initial = self.snapshot()
        row = box()
        self.save = button("保存显示设置", self.save_requested)
        self.save.set_sensitive(False)
        row.append(self.save)
        self.defaults = button("使用默认值", self.reset)
        self.defaults.set_sensitive(False)
        row.append(self.defaults)
        menu.append(row)
        self.message = label("正在读取显示设置…", "caption", wrap=True, max_width_chars=26)
        menu.append(self.message)
        for check in app.format_checks.values():
            check.connect("toggled", self.changed)
        for column in app.grid.columns:
            column.connect("notify::visible", self.changed)
            column.connect("notify::fixed-width", self.changed)
        app.grid.view.get_columns().connect("items-changed", self.changed)
        app.theme_button.connect("clicked", self.changed)

    def snapshot(self):
        app = self.app
        ids = dict(zip(app.grid.columns, COLUMNS, strict=True))
        columns = [
            [ids[col], col.get_visible(), col.get_fixed_width()]
            for col in app.grid.view.get_columns()
        ]
        return {
            "version": 1,
            "dark": app.dark,
            "normalized": app.table.normalized,
            "binary": app.table.binary,
            "bits": app.bits,
            "columns": columns,
        }

    def load(self):
        """Only touch the filesystem on the existing configuration worker."""
        from gi.repository import GLib

        try:
            value = self.file.load()
        except (OSError, LayoutError):
            value = None
        GLib.idle_add(self.loaded, value)

    def current(self):
        return self.app.window and self.app.display_settings is self and not self.app.transferring

    def changed(self, *_):
        self.edited = True
        if self.ready and not self.saving and self.file.loaded:
            self.message.set_text("本次调整尚未保存。保存后将在下次正常启动时使用。")

    def loaded(self, value):
        if not self.current():
            return
        self.ready = True
        self.defaults.set_sensitive(True)
        if not self.file.loaded:
            self.message.set_text("无法读取显示设置，已保留原件。本次调整仍然有效。")
            return
        self.save.set_sensitive(True)
        if value is not None:
            if self.edited or self.snapshot() != self.initial:
                self.message.set_text("已保留启动时的新调整。保存后将在下次启动时使用。")
                return
            self.apply(value)
        self.edited = False
        self.message.set_text("保存主题、单位、CPU 口径和列布局，下次正常启动时使用。")

    def apply(self, value):
        app = self.app
        if app.dark != value["dark"]:
            app.theme(app.theme_button)
        for key, check in app.format_checks.items():
            check.set_active(value[key])
        grid = app.grid
        for position, (key, visible, width) in enumerate(value["columns"]):
            index = COLUMNS.index(key)
            column = grid.columns[index]
            if index:
                app.column_checks[index].set_active(visible)
            column.set_fixed_width(width)
            if grid.view.get_columns().get_item(position) != column:
                grid.view.insert_column(position, column)

    def reset(self, *_):
        self.apply(self.initial)
        if self.save.get_sensitive():
            self.message.set_text("已使用默认值。点击保存可在下次启动时继续使用。")

    def save_requested(self, *_):
        from gi.repository import GLib

        if not self.current() or not self.save.get_sensitive():
            return
        data = self.snapshot()
        self.saving = True
        self.edited = False
        self.save.set_sensitive(False)
        self.message.set_text("正在保存显示设置…")
        finish = self.app.writes.begin("显示设置")

        def write():
            try:
                self.file.save(data)
                message = None
            except LayoutError as exc:
                message = str(exc)
            except OSError:
                message = "无法保存显示设置，请检查配置目录和可用空间。"
            GLib.idle_add(self.saved, finish, message)

        try:
            Thread(target=write, name="sky-display-save", daemon=True).start()
        except (OSError, RuntimeError, MemoryError):
            self.saved(finish, "无法启动保存任务，请稍后再试。")

    def saved(self, finish, message):
        self.saving = False
        finish(message)
        if self.current():
            self.save.set_sensitive(True)
            if message is None:
                message = (
                    "已保存点击时的设置，后续调整尚未保存。"
                    if self.edited
                    else "已保存显示设置，下次正常启动时使用。"
                )
            self.message.set_text(message)
