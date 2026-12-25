"""
Children of Nul timers, calibrated against the first real pulls.

The Kenox Oro and Force Experiment V-0R definitions were adapted from BARAS
and had never been checked against a real log. The 2026-12-17 Enigma session
(8 Player Story) has one kill of each. Each timer's expiry was compared with
the real event it counts down to, in the engine's own clock. Most already
landed within about a second; these did not:

  V-0R       Force Infused Clap repeat  11.0 -> 11.8   9 gaps, 11.2 to 11.8
  V-0R       Crush repeat               18.5 -> 20.1   shortest of both nights
  V-0R       Crush after food            5.0 -> 5.7    5.7 and 5.7
  V-0R       Clap after food             3.0 -> 3.7    3.7 and 3.6

After the change the median error against the real events is within 0.1 s.
A second V-0R kill (2026-12-24) corrected the first pass: the Implant repeat
had been raised to 21.5 and Crush to 21.6, but they can come after 20.0 and
20.1 s. It also showed that his vomit resets Implant Malfunction: the next one
came 19.1 to 20.6 s after all six vomits followed by one, so it has its own timer.
Both bosses rest on Story pulls only. Left alone on purpose: the two 60 s
Freeze and Venn Diagram timers (no real event is 60 s after the last: the
gaps were 30 s then ~99 s, and 20 s then ~102 s), the opening timers, and the
after-food conditions, which compare against the old durations (3 s and 5 s).

The Kenox Split Forces repeat was also cut to 23.8 s at first, and that was a
mistake. Every ~24 s gap in that pull had a Freeze, a Venn Diagram or a side
switch in the middle, and each of those has its own Split Forces timer that
replaces this one. The 40 s repeat covers the casts with nothing in between; a
published guide gives 40 s as well. No logged pull has such a gap yet.
"""
from pathlib import Path

import pytest

from boss_definitions import load_definitions
from boss_intelligence import BossEncounterState
from log_parser import parse_line
from timers import TimerEngine

BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"

KENOX = "Kenox Oro {4922389003501568}:69607000100001"
VOR = "Force Experiment V-0R {4932512241418240}:69607000200001"


def _cast(src, ability_id, ts):
    return parse_line(
        f"[{ts}] [{src}|(0,0,0,0)|(100/100)] [=] [ {{{ability_id}}}] "
        f"[Event {{1}}: AbilityActivate {{2}}]", line_number=1)


def _timers(boss_id):
    d = load_definitions(BUNDLED)
    return {t.id: t for t in d[boss_id].timers}


class TestCorrectedDurations:
    def test_kenox_split_forces_repeat_is_the_uninterrupted_gap(self):
        assert _timers("kenox_oro")["kenox_oro_split_forces"].duration_seconds == 40.0

    @pytest.mark.parametrize("timer_id, seconds", [
        ("force_experiment_force_infused_clap", 11.8),
        ("force_experiment_crush", 20.1),
        ("force_experiment_implant_malfunction", 20.0),
        ("force_experiment_crush_after_food", 5.7),
        ("force_experiment_force_infused_clap_after_food", 3.7),
    ])
    def test_vor_timers(self, timer_id, seconds):
        assert _timers("force_experiment_v_0r")[timer_id].duration_seconds == seconds

    def test_the_timers_that_do_not_match_any_real_gap_are_unchanged(self):
        k = _timers("kenox_oro")
        assert k["kenox_oro_freeze_tag"].duration_seconds == 60.0
        assert k["kenox_oro_venn_diagram"].duration_seconds == 60.0

    def test_after_food_conditions_still_compare_against_the_old_thresholds(self):
        # The conditions say "the regular timer would have run out within N s of
        # the food anyway"; N was left at 3 and 5 because one pull cannot show
        # which timers should start.
        t = _timers("force_experiment_v_0r")
        assert t["force_experiment_force_infused_clap_after_food"].conditions[0].condition.value == 3.0
        assert t["force_experiment_crush_after_food"].conditions[0].condition.value == 5.0


class TestOnRealShapedEvents:
    def _run(self, sim_clock, boss_id, boss_src, ability_id, ts="00:00:15.400"):
        defs = load_definitions(BUNDLED)
        state = BossEncounterState({boss_id: defs[boss_id]})
        state.difficulty = "story"
        engine = TimerEngine()
        ev = _cast(boss_src, ability_id, ts)
        engine.tick()
        state.feed(ev, timer_engine=engine)
        engine.feed(ev, boss_id=boss_id, phase_id=state.active_phase_id,
                    local_player_name=None, alacrity_pct=0.0)
        return {t.definition_id: t for t in engine.active}

    def test_a_real_split_forces_cast_starts_the_repeat_countdown(self, sim_clock):
        started = self._run(sim_clock, "kenox_oro", KENOX, "4969234211799040")
        assert started["kenox_oro_split_forces"].duration_seconds == 40.0
        # the saber-throw timers the same cast starts were already right (8 of 8 within 0.1 s)
        assert started["kenox_oro_deadly_dual_saber_throw"].duration_seconds == 4.7

    def test_a_real_clap_starts_the_corrected_countdown(self, sim_clock):
        started = self._run(sim_clock, "force_experiment_v_0r", VOR, "5007120118317056", ts="00:00:05.400")
        assert started["force_experiment_force_infused_clap"].duration_seconds == 11.8
