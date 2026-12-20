"""
The game crashing mid-pull and starting a new log file on relog.

The pull in progress used to be carried into the new file: saved under the new
file's name with the old file's line numbers, and, when the relog came after
midnight, kept open while the next pulls piled into it.
"""
import pytest

import log_watcher
import main
from aggro_tracker import AggroTracker
from auto_profile import AreaProfileSwitcher
from boss_definitions import _definition_from_dict
from boss_intelligence import BossEncounterState
from conftest import log_line
from dots_hots import HotTracker
from resource_tracker import ResourceTracker
from stats import StatsTracker
from taunt_tracker import TauntTracker
from timers import TimerEngine

BEFORE = "combat_2026-01-01_23_00_00_000000.txt"


def _stamp(t):
    return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{t % 60:06.3f}"


def _area(t, who="Me"):
    return log_line(_stamp(t), f"@{who}#1", effect_type="AreaEntered", effect_name="Fleet {9}")


def _pull(t, seconds, who="Me", ends=True):
    out = [log_line(_stamp(t), f"@{who}#1", effect_type="Event", effect_name="EnterCombat {1}")]
    out += [log_line(_stamp(t + s), f"@{who}#1", target="Test Boss", ability="Hit {1}",
                     effect_name="Damage {2}", amount="1000") for s in range(1, seconds)]
    if ends:
        out.append(log_line(_stamp(t + seconds), f"@{who}#1", effect_type="Event", effect_name="ExitCombat {1}"))
    return out


class _Writer:
    def __init__(self):
        self.saved = []

    def submit(self, encounter):
        self.saved.append(encounter)


@pytest.fixture
def play(monkeypatch, tmp_path, sim_clock):
    monkeypatch.setenv("APPDATA", str(tmp_path))

    def run(*files):
        for name, lines in files:
            (tmp_path / name).write_text("\n".join(lines) + "\n", encoding="cp1252")
        monkeypatch.setattr(log_watcher, "watch_folder", lambda _dir, on_error=None: (
            (str(tmp_path / name), n, raw) for name, lines in files for n, raw in enumerate(lines, 1)))
        boss = _definition_from_dict({
            "id": "b", "name": "Test Boss", "boss_names": ["Test Boss"],
            "phases": [{"id": "p1", "name": "Phase 1"}],
            "timers": [{"id": "e", "label": "Enrage", "duration_seconds": 600.0,
                        "trigger": {"type": "combat_start"}}]})
        tracker, timers, state, writer = StatsTracker(), TimerEngine(), BossEncounterState({"b": boss}), _Writer()
        status = main.StatusHolder()
        main.background_reader(str(tmp_path), tracker, timers, state, HotTracker(), TauntTracker(),
                               AggroTracker(), ResourceTracker(), AreaProfileSwitcher(), status,
                               writer, main.CharacterSettingsHolder())
        assert status.text.startswith("Watching"), status.text
        return tracker, timers, state, writer
    return run


T = 23 * 3600 + 1800.0
RELOGS = [("combat_2026-01-01_23_32_00_000000.txt", T + 120),   # same evening
          ("combat_2026-01-02_00_05_00_000000.txt", 300.0)]      # after midnight


@pytest.mark.parametrize("after, t", RELOGS)
def test_the_crashed_pull_is_saved_against_its_own_log(play, after, t):
    old = [_area(T - 60)] + _pull(T, 60, ends=False)
    tracker, _timers, _state, writer = play(
        (BEFORE, old), (after, [_area(t)] + _pull(t + 10, 40) + _pull(t + 100, 30) + [_area(t + 200)]))

    pulls = tracker.history
    assert [(e.log_path.endswith(BEFORE), round(e.duration())) for e in pulls] == [
        (True, 59), (False, 40), (False, 30)]
    assert (pulls[0].start_line, pulls[0].end_line) == (2, len(old))
    assert pulls[0].players["Me"].damage_done == 59000
    assert writer.saved == pulls, "each is written to disk once"


@pytest.mark.parametrize("after, t", RELOGS)
def test_nothing_from_the_crashed_pull_is_still_live_after_the_relog(play, after, t):
    tracker, timers, state, _writer = play(
        (BEFORE, [_area(T - 60)] + _pull(T, 60, ends=False)), (after, [_area(t)]))
    assert state.active_boss is None
    assert [x.label for x in timers.active if x.boss_id == "b"] == []
    assert tracker.current.log_path.endswith(after)
    rows, _duration = tracker.snapshot()
    assert rows, "the meter keeps showing the last fight until the next one"


def test_zone_line_from_the_old_log_is_not_used_for_the_new_one(play):
    tracker, *_ = play((BEFORE, ["x"] * 50 + [_area(T)]), (RELOGS[0][0], _pull(T + 120, 10)))
    assert tracker.current.area_entered_line is None


def test_relogging_onto_another_character_switches_to_it(play):
    _tracker, _timers, state, _writer = play(
        (BEFORE, [_area(T)]), (RELOGS[0][0], [_area(T + 120, "Alt")]))
    assert state.local_player_name == "Alt"
