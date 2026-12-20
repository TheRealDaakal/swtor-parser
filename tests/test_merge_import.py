"""
Merging several people's logs of one raid.

It used to build a single Encounter out of everything: the clock stopped at the
first ExitCombat while damage kept adding up, so a whole night read as e.g.
337,862 DPS for someone whose best pull was 38,465. A fight across midnight
lasted 86,399 seconds. And duplicates were only spotted when two PCs stamped
the same hit with the same millisecond, which they don't.
"""
import json
import threading
import urllib.request

import pytest

from analysis.corpus import replay_events, replay_pulls
from log_merger import merge_events
from stats import StatsTracker
from taunt_tracker import TauntTracker
from timers import TimerEngine
from web_server import make_server

BOSS = "Boss {55}:7|(0,0,0,0)|(500/900)"


def _stamp(t):
    t %= 86400
    return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{t % 60:06.3f}"


def _line(t, who, event, value="", target="=", ability=""):
    return f"[{_stamp(t)}] [@{who}#1|(0,0,0,0)|(9/9)] [{target}] [{ability}] [{event}] {value}".rstrip() + "\n"


def _pull(t, owner, length=40, seed=0, hits=("Ann", "Bob")):
    """One pull as `owner`'s client logs it: both players' hits, own markers."""
    out = [_line(t, owner, "Event {1}: EnterCombat {2}")]
    for s in range(1, length):
        for n, who in enumerate(hits):
            out.append(_line(t + s + n / 10, who, "ApplyEffect {3}: Damage {4}",
                             f"({1000 + seed + s * 10 + n} energy {{5}})", BOSS, "Shot {6}"))
    out.append(_line(t + length, owner, "Event {1}: ExitCombat {2}"))
    return out


def _write(tmp_path, name, lines):
    path = tmp_path / name
    path.write_text("".join(lines), encoding="cp1252")
    return str(path)


def _pulls(merged):
    return [p["encounter"] for p in replay_events(merged.events, {}, midnight_epoch=0.0)]


ANN = "combat_2026-01-01_20_00_00_000000.txt"
BOB = "combat_2026-01-01_19_00_00_000000.txt"
T = 20 * 3600.0


# Bob's PC: in step, a few seconds off, and an hour behind (time zone)
@pytest.mark.parametrize("skew", [0.0, 3.217, -3600.4])
def test_two_full_logs_merge_to_the_same_numbers_as_one(tmp_path, skew):
    ann = _pull(T, "Ann") + _pull(T + 300, "Ann", seed=5000)
    bob = _pull(T + skew, "Bob") + _pull(T + 300 + skew, "Bob", seed=5000)
    a = _write(tmp_path, ANN, ann)
    merged = merge_events([a, _write(tmp_path, BOB, bob)])
    assert merged.used == 2 and not merged.left_out

    alone = [p["encounter"] for p in replay_pulls(a, {})]
    both = _pulls(merged)
    assert len(both) == len(alone) == 2
    for m, s in zip(both, alone):
        assert m.duration() == pytest.approx(s.duration(), abs=0.01)
        for who in ("Ann", "Bob"):
            assert m.players[who].damage_done == s.players[who].damage_done


def test_hits_missing_from_one_log_are_filled_in_from_the_other(tmp_path):
    full = _pull(T, "Ann")
    gap = [l for l in full if not ("@Bob" in l and "20:00:2" in l)]
    assert len(gap) < len(full)
    merged = merge_events([_write(tmp_path, ANN, gap), _write(tmp_path, BOB, _pull(T + 2.5, "Bob"))])
    want = replay_pulls(_write(tmp_path, "full_" + ANN, full), {})[0]["encounter"]
    assert _pulls(merged)[0].players["Bob"].damage_done == want.players["Bob"].damage_done


def test_identical_hits_within_one_log_are_both_kept(tmp_path):
    twin = [_line(T + 10.5, "Ann", "ApplyEffect {3}: Damage {4}", "(777 energy {5})", BOSS, "Tick {8}")] * 2
    ann = sorted(_pull(T, "Ann") + twin, key=lambda l: l[:14])
    bob = sorted(_pull(T, "Bob") + twin, key=lambda l: l[:14])
    merged = merge_events([_write(tmp_path, ANN, ann), _write(tmp_path, BOB, bob)])
    assert _pulls(merged)[0].players["Ann"].damage_by_ability["Tick"] == 1554


def test_a_teammate_leaving_combat_early_does_not_end_the_pull(tmp_path):
    bob = _pull(T, "Bob")
    bob.insert(30, _line(T + 14.9, "Bob", "Event {1}: ExitCombat {2}"))
    merged = merge_events([_write(tmp_path, ANN, _pull(T, "Ann")), _write(tmp_path, BOB, bob[:-1])])
    assert [round(e.duration()) for e in _pulls(merged)] == [40]


def test_a_fight_across_midnight(tmp_path):
    t = 86400 - 20.0
    merged = merge_events([_write(tmp_path, ANN, _pull(t, "Ann")),
                           _write(tmp_path, BOB, _pull(t + 1.5, "Bob"))])
    assert [round(e.duration()) for e in _pulls(merged)] == [40]


def test_a_log_of_another_fight_is_left_out(tmp_path):
    other = _write(tmp_path, "combat_2026-01-01_20_00_09_000000.txt",
                   _pull(T, "Zed", seed=90000, hits=("Zed", "Yan")))
    merged = merge_events([_write(tmp_path, ANN, _pull(T, "Ann")), other,
                           _write(tmp_path, BOB, _pull(T, "Bob"))])
    assert merged.used == 2
    assert merged.left_out == ["combat_2026-01-01_20_00_09_000000.txt"]
    assert "Zed" not in _pulls(merged)[0].players


@pytest.fixture
def app(monkeypatch, tmp_path):
    (tmp_path / "appdata").mkdir()
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    tracker = StatsTracker()
    srv = make_server(tracker, TimerEngine(), None, TauntTracker(), None, None, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def merge(*paths):
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/import/merge",
                                     data=json.dumps({"paths": paths}).encode())
        return json.load(urllib.request.urlopen(req, timeout=10))
    yield merge, tracker
    srv.shutdown()
    srv.server_close()


def test_import_adds_one_row_per_pull_once(app, tmp_path):
    merge, tracker = app
    a = _write(tmp_path, ANN, _pull(T, "Ann") + _pull(T + 300, "Ann", seed=5000))
    b = _write(tmp_path, BOB, _pull(T + 2, "Bob") + _pull(T + 302, "Bob", seed=5000))
    assert merge(a, b)["imported"] == 2
    assert all(e.label.endswith("(merged)") and e.log_path is None for e in tracker.history)
    assert merge(a, b)["imported"] == 0
    assert len(tracker.history) == 2


def test_import_of_a_single_log_splits_it_into_pulls(app, tmp_path):
    merge, tracker = app
    a = _write(tmp_path, ANN, _pull(T, "Ann") + _pull(T + 300, "Ann", seed=5000))
    assert merge(a)["imported"] == 2
    assert [e.log_path for e in tracker.history] == [a, a], "each pull can be opened in Deep Dive"


def test_unrelated_logs_are_refused_not_mixed(app, tmp_path):
    merge, tracker = app
    a = _write(tmp_path, ANN, _pull(T, "Ann"))
    b = _write(tmp_path, BOB, _pull(T, "Zed", seed=90000, hits=("Zed", "Yan")))
    result = merge(a, b)
    assert result["imported"] == 0 and "same fight" in result["message"]
    assert tracker.history == []
