"""
One error in the live reader used to end live tracking until the app was
restarted: everything ran inside a single try. Losing the night to one odd line
is far worse than losing the line.
"""
import builtins
import os

import pytest

import log_watcher
import main
import storage
from aggro_tracker import AggroTracker
from app_runtime import HistoryWriter, ProblemLog, StatusHolder
from auto_profile import AreaProfileSwitcher
from boss_intelligence import BossEncounterState
from dots_hots import HotTracker
from log_watcher import watch_folder
from resource_tracker import ResourceTracker
from stats import StatsTracker
from taunt_tracker import TauntTracker
from test_relog import T, BEFORE, _Writer, _area, _pull
from timers import TimerEngine


class Rig:
    """The reader with all its real parts, fed two pulls from a fake folder."""
    def __init__(self, monkeypatch, tmp_path):
        self.mp, self.dir = monkeypatch, tmp_path
        self.lines = [_area(T)] + _pull(T + 10, 20) + _pull(T + 100, 20) + [_area(T + 200)]
        self.tracker, self.timers, self.boss = StatsTracker(), TimerEngine(), BossEncounterState({})
        self.hots, self.writer, self.status = HotTracker(), _Writer(), StatusHolder()
        self.path = tmp_path / BEFORE

    def feed(self, _dir, on_error=None):
        for n, raw in enumerate(self.lines, 1):
            yield str(self.path), n, raw

    def run(self, watch=None):
        self.path.write_text("\n".join(self.lines) + "\n", encoding="cp1252")
        self.mp.setattr(log_watcher, "watch_folder", watch or self.feed)
        main.background_reader(
            str(self.dir), self.tracker, self.timers, self.boss, self.hots, TauntTracker(),
            AggroTracker(), ResourceTracker(), AreaProfileSwitcher(), self.status, self.writer,
            main.CharacterSettingsHolder())
        return [e.players["Me"].damage_done for e in self.writer.saved]

    def error_log(self):
        with open(os.path.join(storage.data_dir(), "errors.log"), encoding="utf-8") as f:
            return f.read()


@pytest.fixture
def rig(monkeypatch, tmp_path, sim_clock):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    return Rig(monkeypatch, tmp_path)


def _boom(*_a, **_k):
    raise ValueError("boom")


def _once(real, when):
    """`real`, except that the call number `when` blows up."""
    calls = {"n": 0}

    def wrapped(*a, **k):
        calls["n"] += 1
        if calls["n"] == when:
            _boom()
        return real(*a, **k)
    return wrapped


def test_nothing_wrong_means_no_problem_shown(rig):
    assert rig.run() == [19000, 19000]
    assert rig.status.text == f"Watching: {rig.dir}"


def test_a_line_that_cannot_be_parsed_costs_only_that_line(rig):
    rig.mp.setattr(main, "parse_line", _once(main.parse_line, 5))
    assert rig.run() == [18000, 19000]
    assert "1 problem skipped" in rig.status.text and "errors.log" in rig.status.text
    log = rig.error_log()
    assert "ValueError: boom" in log and rig.lines[4] in log


@pytest.mark.parametrize("part, method", [
    ("timers", "feed"), ("timers", "tick"), ("boss", "feed"), ("boss", "reset"), ("hots", "feed"), ("hots", "reset")])
def test_a_part_that_always_fails_does_not_stop_the_numbers(rig, part, method):
    rig.mp.setattr(getattr(rig, part), method, _boom)
    assert rig.run() == [19000, 19000]
    assert rig.error_log().count("Traceback") == 1, "the same error is written once, not per line"


def test_a_finished_pull_is_saved_even_if_the_next_one_fails_to_start(rig):
    from stats_models import Encounter
    real = Encounter.apply

    def apply(self, event, **k):
        if event.is_combat_start and k["at_time"] > T + 50:
            _boom()
        return real(self, event, **k)
    rig.mp.setattr(Encounter, "apply", apply)
    assert rig.run() == [19000, 19000]


def test_the_folder_watch_failing_is_restarted(rig):
    runs = []

    def watch(d, on_error=None):
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("folder trouble")
        yield from rig.feed(d)
    assert rig.run(watch) == [19000, 19000]


def test_one_failed_save_does_not_stop_later_ones(monkeypatch):
    saved = []

    def append(e):
        if e == "bad":
            raise TypeError("not serialisable")
        saved.append(e)
    monkeypatch.setattr(storage, "append_history_entry", append)
    w = HistoryWriter(StatusHolder())
    import time
    for e in ("a", "bad", "b"):
        w.submit(e)
    deadline = time.time() + 5
    while len(saved) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert saved == ["a", "b"]


def test_error_log_that_cannot_be_written_is_not_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "data_dir", lambda: str(tmp_path / "missing" / "folder"))
    status = StatusHolder()
    ProblemLog(status, "Watching: x").report("testing", ValueError("v"))
    assert "1 problem skipped" in status.text


# ---- the watcher itself

def _log(tmp_path, name, text, age=0):
    p = tmp_path / name
    p.write_text(text)
    if age:
        os.utime(p, (os.path.getmtime(p) - age,) * 2)
    return p


def test_a_locked_log_is_retried_from_the_same_line(tmp_path, monkeypatch):
    log = _log(tmp_path, "combat_a.txt", "old\n")
    gen = watch_folder(str(tmp_path), poll_interval=0.01)
    real_open, locked = builtins.open, {"left": 0, "hit": 0}

    def fake_open(path, *a, **k):
        if str(path) == str(log) and locked["left"] and a[:1] in (("r",), ("rb",)):
            locked["left"] -= 1
            locked["hit"] += 1
            raise PermissionError("in use")
        return real_open(path, *a, **k)
    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(log_watcher.time, "sleep", _appender(log, real_open))
    assert next(gen)[1:] == (2, "new1\n")

    # it becomes unreadable: another file takes over, then this one is locked
    other = tmp_path / "combat_b.txt"
    with real_open(other, "w") as f:
        f.write("b1\n")
    os.utime(other, (os.path.getmtime(log) + 10,) * 2)
    assert next(gen)[1:] == (1, "b1\n")
    with real_open(log, "a") as f:
        f.write("new2\n")
    os.utime(log, (os.path.getmtime(other) + 10,) * 2)
    locked["left"] = 3
    assert next(gen)[1:] == (3, "new2\n")
    assert locked["hit"] == 3


def _appender(log, real_open):
    done = []

    def sleep(_s):
        if not done:
            done.append(1)
            with real_open(log, "a") as f:
                f.write("new1\n")
    return sleep


def test_a_log_that_stays_unreadable_is_reported_once(tmp_path, monkeypatch):
    log = _log(tmp_path, "combat_a.txt", "old\n")
    real_open, told, sleeps = builtins.open, [], []

    def fake_open(path, *a, **k):
        if str(path) == str(log) and len(sleeps) < 60:
            raise PermissionError("in use")
        return real_open(path, *a, **k)

    def sleep(_s):
        sleeps.append(1)
        if len(sleeps) == 61:
            with real_open(log, "a") as f:
                f.write("new\n")
    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(log_watcher.time, "sleep", sleep)
    assert next(watch_folder(str(tmp_path), on_error=told.append))[2] == "new\n"
    assert len(told) == 1


def test_a_file_vanishing_while_the_folder_is_listed(tmp_path, monkeypatch):
    keep = _log(tmp_path, "combat_a.txt", "x\n")
    ghost = str(tmp_path / "combat_gone.txt")
    monkeypatch.setattr(log_watcher.glob, "glob", lambda _p: [ghost, str(keep)])
    assert log_watcher.find_latest_log(str(tmp_path)) == str(keep)
