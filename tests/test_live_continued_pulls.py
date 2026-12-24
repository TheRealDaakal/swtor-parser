"""
The live tracker joins a fight that carried on, as the offline replay does.

Combat can drop mid-fight with the boss still in it. Live, the first half is
saved to History (and can raise the wipe banner) the moment it ends; nothing is
held back. If the next pull then shows the same boss spawn at the same health,
that History entry is taken back out, on disk too, and the fight carries on.
Without this, live capture kept the split the replay no longer makes, so the
same log gave different History rows depending on how it was captured.
"""
import json

import pytest

import log_watcher
import main
import storage
from aggro_tracker import AggroTracker
from analysis.corpus import replay_pulls
from app_runtime import HistoryWriter, StatusHolder
from auto_profile import AreaProfileSwitcher
from boss_definitions import _definition_from_dict
from boss_intelligence import BossEncounterState
from conftest import log_line
from dots_hots import HotTracker
from resource_tracker import ResourceTracker
from stats import StatsTracker
from stats_models import Encounter
from taunt_tracker import TauntTracker
from test_continued_pulls import BOSS, RESPAWNED, _defs, _pull, _ts
from timers import TimerEngine

LOG = "combat_2026-12-21_02_49_01_1.txt"


class _Writer:
    """Records what main.py asks the history writer to do, in order."""
    def __init__(self):
        self.saved = []
        self.log = []

    def submit(self, encounter):
        self.saved.append(encounter)
        self.log.append(("append", encounter.start_line))

    def retract(self, encounter):
        self.saved.remove(encounter)
        self.log.append(("remove", encounter.start_line))


@pytest.fixture
def live(monkeypatch, tmp_path, sim_clock):
    monkeypatch.setenv("APPDATA", str(tmp_path))

    def run(*chunks):
        lines = [line for c in chunks for line in c]
        (tmp_path / LOG).write_text("\n".join(lines) + "\n", encoding="cp1252")
        monkeypatch.setattr(log_watcher, "watch_folder", lambda _dir, on_error=None: (
            (str(tmp_path / LOG), n, raw) for n, raw in enumerate(lines, 1)))
        tracker, writer = StatsTracker(), _Writer()
        status = main.StatusHolder()
        main.background_reader(str(tmp_path), tracker, TimerEngine(), BossEncounterState(_defs()),
                               HotTracker(), TauntTracker(), AggroTracker(), ResourceTracker(),
                               AreaProfileSwitcher(), status, writer, main.CharacterSettingsHolder())
        assert status.text.startswith("Watching"), status.text
        tracker.flush_current()  # what closing the app does
        replay = [(r["encounter"].start_line, r["encounter"].end_line)
                  for r in replay_pulls(str(tmp_path / LOG), _defs())]
        return tracker, writer, lines, replay
    return run


def _spans(encounters):
    return [(e.start_line, e.end_line) for e in encounters]


class TestLive:
    def test_a_wipe_the_group_then_finishes_is_one_fight(self, live):
        tracker, writer, lines, replay = live(_pull(0, 1.0, 0.62, dead=2), _pull(100, 0.62, 0.0, boss_dies=True))
        assert _spans(tracker.history) == [(1, len(lines))]
        assert _spans(tracker.history) == replay, "live and replay agree"

    def test_the_first_half_was_saved_then_taken_back(self, live):
        """Saved at once (the wipe review is never held back), then removed."""
        tracker, writer, lines, _ = live(_pull(0, 1.0, 0.62, dead=2), _pull(100, 0.62, 0.0, boss_dies=True))
        assert writer.log == [("append", 1), ("remove", 1)]
        assert writer.saved == [], "the joined fight is still in progress until flush_current"

    def test_the_joined_fight_counts_both_halves(self, live):
        tracker, _w, _l, _r = live(_pull(0, 1.0, 0.62, dead=2), _pull(100, 0.62, 0.0, boss_dies=True))
        (fight,) = tracker.history
        assert sum(p.damage_done for p in fight.players.values() if p.is_player) == 20 * 1000

    def test_healing_between_the_halves_does_not_break_the_join(self, live):
        heal = [log_line(_ts(60 + i), "@P1#1", target="@P0#0", ability="Mend",
                         effect_name="Heal {3}", amount="500") for i in range(3)]
        tracker, _w, lines, replay = live(_pull(0, 1.0, 0.62, dead=2), heal,
                                          _pull(100, 0.62, 0.0, boss_dies=True))
        assert _spans(tracker.history) == [(1, len(lines))] == replay

    @pytest.mark.parametrize("second", [
        lambda: _pull(100, 1.0, 0.0, boss_dies=True),                  # back at full
        lambda: _pull(100, 0.62, 0.0, boss=RESPAWNED, boss_dies=True),  # another spawn
        lambda: _pull(100, 0.70, 0.0, boss_dies=True),                 # other health
    ])
    def test_a_genuinely_new_pull_stays_apart(self, live, second):
        tracker, writer, _l, replay = live(_pull(0, 1.0, 0.62, dead=4), second())
        assert len(tracker.history) == 2 and _spans(tracker.history) == replay
        assert [a for a, _ in writer.log] == ["append"]

    def test_a_dead_boss_never_carries_on(self, live):
        loot = [log_line(_ts(40 + i), "@P1#1", target=BOSS, ability="Slicing",
                         effect_name="Damage {2}", amount="1", target_hp="0/1000000") for i in range(8)]
        fight = _pull(0, 1.0, 0.0, dead=4)
        tracker, writer, _l, _r = live(fight, loot)
        assert tracker.history[0].end_line == len(fight)
        assert [a for a, _ in writer.log] == ["append"]


class TestDisk:
    def test_retract_removes_the_saved_entry_after_its_append(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        keep, gone = Encounter(), Encounter()
        for e, (a, b) in ((keep, (1, 50)), (gone, (60, 90))):
            e.log_path, e.start_line, e.end_line = "x.txt", a, b
        w = HistoryWriter(StatusHolder())
        w.submit(keep)
        w.submit(gone)
        w.retract(gone)
        import time
        deadline = time.time() + 5
        rows = []
        while time.time() < deadline:
            path = storage.data_dir() / "history.json"
            rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
            if len(rows) == 1 and w._queue.empty():
                break
            time.sleep(0.01)
        assert [(r["start_line"], r["end_line"]) for r in rows] == [(1, 50)]

    def test_removing_an_entry_that_is_not_there_changes_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        e = Encounter()
        e.log_path, e.start_line, e.end_line = "x.txt", 1, 50
        storage.append_history_entry(e)
        storage.remove_history_entry("x.txt", 60, 90)
        assert len(json.loads((storage.data_dir() / "history.json").read_text(encoding="utf-8"))) == 1
