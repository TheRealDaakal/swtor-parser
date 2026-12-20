"""
history.json must survive a save being cut off.

It was rewritten in place on every pull, and a file that didn't parse was
treated as an empty history. So a crash (or the updater's os._exit) part-way
through a save left a truncated file, and the next completed pull was then
saved over it: up to 200 pulls gone, with no error.
"""
import os
import threading

import pytest

import storage
from stats import Encounter


@pytest.fixture(autouse=True)
def _appdata(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))


def _labels():
    return [e.label for e in storage.load_history()]


def _aside():
    return list(storage.data_dir().glob("history.json.damaged-*"))


def test_a_save_cut_off_midway_leaves_the_old_history(monkeypatch):
    storage.append_history_entry(Encounter("first"))

    def die(*_a):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", die)
        with pytest.raises(KeyboardInterrupt):
            storage.append_history_entry(Encounter("second"))
    assert _labels() == ["first"]

    storage.append_history_entry(Encounter("third"))
    assert _labels() == ["first", "third"]


@pytest.mark.parametrize("damage", [b'[{"label": "old", "pla', b"\x00" * 50, b"\xff\xfe\x81", b"", b"{}"])
def test_a_damaged_file_is_kept_aside_not_overwritten(damage):
    storage._history_path().write_bytes(damage)
    storage.append_history_entry(Encounter("new"))
    assert _labels() == ["new"]
    assert [p.read_bytes() for p in _aside()] == [damage]


def test_loading_a_damaged_file_does_not_crash_startup():
    storage._history_path().write_bytes(b"\xff\xfe\x81")
    assert storage.load_history() == []
    assert len(_aside()) == 1


def test_a_file_that_cannot_be_read_is_left_alone(monkeypatch):
    storage.append_history_entry(Encounter("old"))
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)

    def locked(*_a, **_k):
        raise PermissionError("in use")

    with monkeypatch.context() as m:
        m.setattr(type(storage._history_path()), "read_text", locked)
        with pytest.raises(OSError):
            storage.append_history_entry(Encounter("new"))
    assert _labels() == ["old"]


def test_simultaneous_saves_keep_every_pull():
    threads = [threading.Thread(target=storage.append_history_entry, args=(Encounter(str(i)),))
               for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(_labels(), key=int) == [str(i) for i in range(20)]
