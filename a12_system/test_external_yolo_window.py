"""The external YOLO window is extended from several threads; it must never shrink."""

import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from a12_system.__main__ import extend_external_yolo_window


def test_window_never_shortens():
    st = {"external_yolo_until": 0.0}
    extend_external_yolo_window(st, 100.0, "a")
    extend_external_yolo_window(st, 50.0, "b")
    assert st["external_yolo_until"] == 100.0


def test_reports_previously_active():
    st = {"external_yolo_until": 1e12}
    assert extend_external_yolo_window(st, 1e12 + 1, "a") is True
    assert extend_external_yolo_window({"external_yolo_until": 0.0}, 5.0, "a") is False


def test_concurrent_extensions_keep_maximum():
    st = {"external_yolo_until": 0.0}
    threads = [
        threading.Thread(target=extend_external_yolo_window, args=(st, float(i), "t"))
        for i in range(1, 200)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert st["external_yolo_until"] == 199.0
