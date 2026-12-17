"""Per-timer preferences layered over (bundled) boss definitions.

"Customize" copies a whole fight into a user file that then shadows the
bundled one forever -- so someone who only wanted one timer quieter silently
stopped getting every later fix to that fight. Preferences name a timer
instead of copying the fight, so they survive bundled updates.
"""
import json

import pytest

import storage
from boss_definitions import (
    BossDefinition, BossPhase, BossTimerDef, Condition, apply_timer_prefs,
    definition_fingerprint, timer_key,
)
from boss_intelligence import BossEncounterState
from conftest import log_line
from log_parser import parse_line
from timers import TimerEngine


def _boss(*timers):
    return BossDefinition(
        id="b", name="B", boss_names=["TestBoss"],
        phases=[BossPhase(id="p1", name="P1", start_trigger=Condition(type="combat_start"))],
        timers=list(timers),
    )


def _timers():
    return (
        BossTimerDef(id="first", label="First", duration_seconds=10.0, warn_seconds_before=3.0,
                     trigger=Condition(type="combat_start")),
        BossTimerDef(id="second", label="Second", duration_seconds=20.0,
                     trigger=Condition(type="timer_expires", timer_id="first")),
        BossTimerDef(label="No Id Label", duration_seconds=5.0, keyword="x"),
    )


class TestApply:
    def test_disables_changes_voice_and_warning_by_id_or_label(self):
        d = _boss(*_timers())
        apply_timer_prefs({"b": d}, {"b": {
            "first": {"enabled": False},
            "second": {"voice_alert": False, "warn_seconds_before": 4.5},
            "No Id Label": {"warn_seconds_before": 2},
        }})
        first, second, third = d.timers
        assert first.hidden and not second.hidden
        assert second.voice_alert is False and second.warn_seconds_before == 4.5
        assert third.warn_seconds_before == 2.0
        assert timer_key(third) == "No Id Label"

    def test_unknown_encounters_and_timers_are_ignored(self):
        d = _boss(*_timers())
        apply_timer_prefs({"b": d}, {"nope": {"first": {"enabled": False}}, "b": {"ghost": {"enabled": False}}})
        assert not any(t.hidden for t in d.timers)

    def test_garbage_is_tolerated(self):
        d = _boss(*_timers())
        apply_timer_prefs({"b": d}, {"b": {"first": "bad", "second": {"warn_seconds_before": "x"}}})
        apply_timer_prefs({"b": d}, None)
        assert d.timers[1].warn_seconds_before == 0.0


class TestHiddenTimersStillChain:
    """477 bundled timers chain off another's start/expiry, so a switched-off
    timer must keep running -- silently and unseen -- or everything after it
    would quietly stop."""

    def _run(self, sim_clock, monkeypatch, hide_first):
        import timers as timers_mod
        spoken = []
        monkeypatch.setattr(timers_mod.audio, "speak", lambda text, category=None, **kw: spoken.append(text))
        d = _boss(*_timers()[:2])
        if hide_first:
            apply_timer_prefs({"b": d}, {"b": {"first": {"enabled": False}}})
        engine = TimerEngine()
        state = BossEncounterState({"b": d})
        sim_clock(0.0)
        state.feed(parse_line(log_line("00:00:00.000", "@Tank#1", effect_type="Event",
                                       effect_name="EnterCombat {1}"), line_number=1), timer_engine=engine)
        sim_clock(1.0)
        state.feed(parse_line(log_line("00:00:01.000", "@Tank#1", target="TestBoss", ability="Slam {1}",
                                       effect_name="Damage {2}", amount="5"), line_number=2), timer_engine=engine)
        return engine, state, spoken

    def test_hidden_timer_is_silent_and_not_shown(self, sim_clock, monkeypatch):
        engine, _state, spoken = self._run(sim_clock, monkeypatch, hide_first=True)
        assert engine.snapshot() == []
        sim_clock(9.5)       # inside the warn_seconds_before=3 window of a normal timer
        engine.tick()
        assert spoken == []

    def test_an_unhidden_timer_is_visible_and_speaks(self, sim_clock, monkeypatch):
        engine, _state, spoken = self._run(sim_clock, monkeypatch, hide_first=False)
        assert [r[0] for r in engine.snapshot()] == ["First"]
        sim_clock(9.5)        # same moment the hidden version stays silent
        engine.tick()
        assert spoken == ["First soon"]

    def test_the_timer_chained_off_a_hidden_one_still_starts(self, sim_clock, monkeypatch):
        engine, state, _spoken = self._run(sim_clock, monkeypatch, hide_first=True)
        sim_clock(12.0)       # "first" (10s, started ~0) has expired
        engine.tick()
        state.feed(parse_line(log_line("00:00:12.000", "@Tank#1", target="TestBoss", ability="Slam {1}",
                                       effect_name="Damage {2}", amount="5"), line_number=3), timer_engine=engine)
        assert [r[0] for r in engine.snapshot()] == ["Second"]


class TestStorage:
    def test_round_trip_keeps_only_valid_preferences(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        saved = storage.save_timer_prefs({
            "b": {"first": {"enabled": False, "junk": 1}, "second": {}, "third": {"warn_seconds_before": -4}},
            "bad": "x", 3: {},
        })
        assert saved == {"b": {"first": {"enabled": False}, "third": {"warn_seconds_before": 0.0}}}
        assert storage.load_timer_prefs() == saved

    def test_corrupt_file_loads_as_empty(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        storage.save_timer_prefs({"b": {"x": {"enabled": False}}})
        storage._timer_prefs_path().write_text("{nope", encoding="utf-8")
        assert storage.load_timer_prefs() == {}


class TestFingerprint:
    def test_line_endings_dont_count_as_a_change(self, tmp_path):
        a, b = tmp_path / "a.json", tmp_path / "b.json"
        a.write_bytes(b'{"id": "x"}\n')
        b.write_bytes(b'{"id": "x"}\r\n')
        assert definition_fingerprint(a) == definition_fingerprint(b)
        b.write_bytes(b'{"id": "y"}\r\n')
        assert definition_fingerprint(a) != definition_fingerprint(b)

    def test_missing_file_is_none(self, tmp_path):
        assert definition_fingerprint(tmp_path / "nope.json") is None
