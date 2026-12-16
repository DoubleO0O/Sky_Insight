"""Export a selected interval from real GTK controls in a dedicated X11 session."""

import hashlib
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path
from types import SimpleNamespace

if not os.environ.get("DISPLAY") or os.environ["DISPLAY"] != os.environ.get("SKY_INSIGHT_TEST_DISPLAY"):
    raise SystemExit("Use a dedicated test display")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from main import GLib, Monitor
from test_diagnostics import point

app = Monitor()
errors = []


def steps():
    for _ in range(90):
        if app.timeline and len(app.timeline.points) >= 3:
            break
        yield 100
    assert len(app.timeline.points) >= 3
    app.open_page("history")
    timeline = app.history_page
    assert timeline.drawing and timeline.readout.get_text()
    timeline.use_archive(SimpleNamespace(points=(), earlier=False, later=False, first=0, last=0))
    yield 100
    assert not timeline.drawing and not timeline.readout.get_text()
    assert not timeline.cursor.get_sensitive() and not timeline.selection()
    assert not any(name.get_text() or amount.get_text() for name, amount in timeline.rankings)
    pressure = [point(i, v, cpu_psi=14) for i, v in enumerate((87, 99, 92), start=1)]
    timeline.use_archive(SimpleNamespace(points=pressure, earlier=False, later=False, first=1, last=3))
    yield 180
    card = timeline.events_box.get_last_child()
    header = card.get_first_child()
    assert "3.00 秒" in header.get_first_child().get_text()
    assert "editor" in card.get_last_child().get_text()
    header.get_last_child().emit("clicked")
    yield 180
    assert timeline.selected == pressure[1].key
    assert "99.0%" in timeline.findings.get_text()
    assert "MHz" in timeline.explanation.get_text() and "°C" in timeline.explanation.get_text()
    print("PASS event duration, context and jump to actual peak")
    timeline.resume()
    assert timeline.drawing and timeline.cursor.get_sensitive()
    print("PASS empty archive clears old chart, peak, identities and cursor")
    timeline.choose_index(0)
    timeline.set_start()
    timeline.choose_index(2)
    timeline.set_end()
    timeline.export()
    panel = app.report_window
    assert len(panel.points) == 3
    with tempfile.TemporaryDirectory() as folder:
        for index, kind in enumerate(("txt", "csv", "json", "png")):
            panel.format.set_selected(index)
            if index == 2 and len(panel.keys) > 1:
                panel.subject.set_selected(1)
            if index > 0:
                assert not panel.save.get_sensitive()
                panel.create.emit("clicked")
            for _ in range(150):
                if panel.rendered:
                    break
                yield 40
            assert panel.rendered and panel.save.get_sensitive(), panel.status.get_text()
            doc, output, proof = panel.rendered
            assert output == kind and len(doc.points) == 3
            assert not list(Path(folder).glob("*"))
            yield 250
            if directory := os.environ.get("SKY_INSIGHT_TEST_EVIDENCE"):
                from PIL import ImageGrab

                ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(
                    Path(directory) / (kind + "-preview.png")
                )
            path = Path(folder) / ("test." + kind)
            panel.publish(path)
            for _ in range(100):
                if not panel.saving:
                    break
                yield 40
            assert path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == proof["sha256"]
            if kind == "png":
                assert path.read_bytes().startswith(b"\x89PNG")
                assert b"python3" not in path.read_bytes()
            if kind == "json":
                assert len(json.loads(path.read_bytes())["samples"]) == 3
            path.unlink()
            print(
                "PASS",
                kind,
                "frozen sample count",
                len(doc.points),
                "approved bytes",
                proof["length"],
                flush=True,
            )
        panel.window.close()
        assert app.report_window is None
    app.window.close()


def advance():
    try:
        GLib.timeout_add(next(scenario), advance)
    except StopIteration:
        pass
    except Exception:  # noqa: BLE001 - propagate every GTK callback failure to the test runner.
        errors.append(traceback.format_exc())
        if app.window:
            app.window.close()
        app.quit()
    return GLib.SOURCE_REMOVE


scenario = steps()
GLib.timeout_add(100, advance)
code = app.run(["test-report"])
if errors:
    raise AssertionError(errors)
assert code == 0 and app.feed is None
