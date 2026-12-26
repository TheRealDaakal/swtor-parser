"""
Covers app_runtime.AppCloser -- what the window's X (and the self-updater)
runs: the last pull reaches history.json, then the whole process ends, even
if saving gets stuck.
"""
import threading

import storage
from app_runtime import AppCloser, HistoryWriter, StatusHolder


class _Tracker:
    def __init__(self, flush):
        self.flush_current = flush


def _writer(monkeypatch, append):
    monkeypatch.setattr(storage, "append_history_entry", append)
    return HistoryWriter(StatusHolder())


def test_closing_saves_queued_pulls_and_the_one_in_progress_before_exiting(monkeypatch):
    happened = []
    w = _writer(monkeypatch, happened.append)
    w.submit("earlier pull")
    AppCloser(_Tracker(lambda: "last pull"), w, exit_process=lambda code: happened.append(("exit", code))).close()
    assert happened == ["earlier pull", "last pull", ("exit", 0)]


def test_a_pull_that_cannot_be_saved_does_not_stop_the_exit(monkeypatch):
    def fail():
        raise RuntimeError("bad pull")

    exits = []
    AppCloser(_Tracker(fail), _writer(monkeypatch, lambda e: None), exit_process=exits.append).close()
    assert exits == [0]


def test_a_stuck_save_does_not_keep_the_app_open(monkeypatch):
    stuck = threading.Event()
    exits = []
    closer = AppCloser(_Tracker(lambda: "pull"), _writer(monkeypatch, lambda e: stuck.wait()),
                       exit_process=exits.append)
    closer.SAVE_SECONDS = 0.2
    closer.close()
    stuck.set()
    assert exits == [0]
