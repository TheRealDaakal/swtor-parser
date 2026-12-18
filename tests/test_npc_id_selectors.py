"""
Numeric selectors and the opening phase.

BARAS writes most npc_appears / entity_death selectors as NPC type ids
(`3025258999185408`), not display names. The engine only compared names, so
every such selector sat in a list of strings it could never equal: 33 of them
across 10 bundled bosses never matched. On the Terror From Beyond that meant no
tentacle spawn or death was ever seen, so its death counters stayed at zero and
the fight never left its first phase. Found by replaying 31 real Master pulls
through the real engine, where 4 of 21 timers fired.

A second bug sat next to it: the first LISTED phase was always the opening
phase, so a definition with a trigger-less leftover ahead of the real
combat_start phase opened the fight in the wrong one (the Terror From Beyond in
its second phase, Dread Council in its phase-2 transition).
"""
import glob
import json
from pathlib import Path

from boss_definitions import (
    BossDefinition, BossPhase, Condition, EvalContext, _definition_from_dict, load_definitions,
)
from boss_intelligence import BossEncounterState
from conftest import log_line
from log_parser import parse_line
from timers import TimerEngine

BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"


def _ev(source, target="", effect_type="ApplyEffect", effect_name="Damage {2}",
        ability="Slam {1}", ts="00:00:00.000"):
    return parse_line(
        log_line(ts, source, target=target, ability=ability,
                 effect_type=effect_type, effect_name=effect_name),
        line_number=1)


def _ctx(event, seen=None):
    return EvalContext(
        event=event, boss_names=[], local_player_name=None, counters={},
        seen_entities=seen if seen is not None else set(),
        recently_expired_timer_ids=[], recently_ended_phase_ids=[],
        fired_hp_thresholds=set(), recently_entered_phase_ids=[], active_phase_id=None,
        fired_counter_reaches=set(), recently_started_timer_ids=[], changed_counter_ids=set(),
    )


def _load(selector, cond_type):
    d = {"id": "x", "name": "X", "boss_names": ["X"],
         "phases": [{"id": "p", "name": "P"}],
         "counters": [{"id": "c", "name": "C", "increment_on": {"type": cond_type, "selector": selector}}]}
    return _definition_from_dict(d).counters[0].increment_on


class TestLoading:
    def test_a_numeric_selector_becomes_an_npc_id_not_a_name(self):
        c = _load([3025258999185408, "Add"], "npc_appears")
        assert c.selector == ["Add"]
        assert c.selector_npc_ids == ["3025258999185408"]

    def test_an_all_digit_string_is_an_id_too(self):
        c = _load(["3025258999185408"], "entity_death")
        assert c.selector == [] and c.selector_npc_ids == ["3025258999185408"]

    def test_names_are_untouched(self):
        c = _load(["Tunneling Tentacle"], "npc_appears")
        assert c.selector == ["Tunneling Tentacle"] and c.selector_npc_ids == []

    def test_other_condition_types_keep_their_selector_exactly(self):
        # hp_below etc. never took ids; they must not start losing entries.
        c = _load(["Boss", 5], "hp_below")
        assert c.selector == ["Boss", 5] and c.selector_npc_ids == []


class TestNpcAppears:
    def test_matches_by_the_id_in_the_entity_bracket(self):
        cond = _load([111], "npc_appears")
        assert cond.matches(_ctx(_ev("Tentacle {111}:900", "@P#1")))

    def test_ignores_a_different_id_with_the_same_name(self):
        cond = _load([111], "npc_appears")
        assert not cond.matches(_ctx(_ev("Tentacle {222}:900", "@P#1")))

    def test_fires_once_per_kind_of_npc_not_per_event_or_per_copy(self):
        cond = _load([111], "npc_appears")
        seen = set()
        assert cond.matches(_ctx(_ev("Tentacle {111}:900", "@P#1"), seen))
        assert not cond.matches(_ctx(_ev("Tentacle {111}:900", "@P#1"), seen))
        assert not cond.matches(_ctx(_ev("Tentacle {111}:901", "@P#1"), seen))

    def test_each_listed_id_gets_its_own_first_sighting(self):
        cond = _load([111, 222], "npc_appears")
        seen = set()
        assert cond.matches(_ctx(_ev("A {111}:1", "@P#1"), seen))
        assert cond.matches(_ctx(_ev("B {222}:2", "@P#1"), seen))

    def test_it_can_be_the_target_that_is_seen(self):
        cond = _load([111], "npc_appears")
        assert cond.matches(_ctx(_ev("@P#1", "Tentacle {111}:900")))

    def test_the_read_only_check_does_not_use_up_the_sighting(self):
        cond = _load([111], "npc_appears")
        seen = set()
        assert cond.matches(_ctx(_ev("Tentacle {111}:900", "@P#1"), seen), commit=False)
        assert seen == set()
        assert cond.matches(_ctx(_ev("Tentacle {111}:900", "@P#1"), seen))

    def test_name_selectors_still_work(self):
        cond = _load(["Add"], "npc_appears")
        assert cond.matches(_ctx(_ev("Add {5}:1", "@P#1")))

    def test_an_id_and_a_name_for_the_same_npc_do_not_shadow_each_other(self):
        cond = _load([111, "Tentacle"], "npc_appears")
        seen = set()
        assert cond.matches(_ctx(_ev("Tentacle {111}:1", "@P#1"), seen))
        # the name was never recorded, so a differently-id'd copy still counts once
        assert cond.matches(_ctx(_ev("Tentacle {999}:2", "@P#1"), seen))


class TestEntityDeath:
    def _death(self, victim):
        return _ev("@P#1", victim, effect_type="Event", effect_name="Death {836045448945493}", ability="")

    def test_matches_by_the_victims_id(self):
        cond = _load([111], "entity_death")
        assert cond.matches(_ctx(self._death("Tentacle {111}:900")))

    def test_every_copy_dying_counts(self):
        cond = _load([111], "entity_death")
        assert cond.matches(_ctx(self._death("Tentacle {111}:900")))
        assert cond.matches(_ctx(self._death("Tentacle {111}:901")))

    def test_a_different_id_does_not_match(self):
        assert not _load([111], "entity_death").matches(_ctx(self._death("Tentacle {222}:900")))

    def test_only_deaths_count(self):
        cond = _load([111], "entity_death")
        assert not cond.matches(_ctx(_ev("@P#1", "Tentacle {111}:900")))

    def test_name_selectors_still_work(self):
        assert _load(["Add"], "entity_death").matches(_ctx(self._death("Add {5}:1")))


class TestOpeningPhase:
    def _boss(self, phases):
        return BossDefinition(id="b", name="B", boss_names=["B"], phases=phases)

    def test_the_combat_start_phase_opens_the_fight_even_when_listed_later(self):
        stub = BossPhase(id="stub", name="Stub")
        real = BossPhase(id="real", name="Real", start_trigger=Condition(type="combat_start"))
        assert self._boss([stub, real]).initial_phase().id == "real"

    def test_combat_start_inside_an_any_of_counts(self):
        stub = BossPhase(id="stub", name="Stub")
        real = BossPhase(id="real", name="Real", start_trigger=Condition(
            type="any_of", conditions=[Condition(type="combat_start"),
                                       Condition(type="timer_expires", timer_id="t")]))
        assert self._boss([stub, real]).initial_phase().id == "real"

    def test_an_all_of_with_combat_start_is_not_an_opening(self):
        stub = BossPhase(id="stub", name="Stub")
        other = BossPhase(id="other", name="Other", start_trigger=Condition(
            type="all_of", conditions=[Condition(type="combat_start")]))
        assert self._boss([stub, other]).initial_phase().id == "stub"

    def test_without_one_the_first_listed_phase_opens_as_before(self):
        a = BossPhase(id="a", name="A")
        b = BossPhase(id="b", name="B", start_trigger=Condition(type="hp_below", percent=50))
        assert self._boss([a, b]).initial_phase().id == "a"

    def test_a_combat_start_phase_for_another_difficulty_is_skipped(self):
        sm = BossPhase(id="sm", name="SM", start_trigger=Condition(type="combat_start"),
                       difficulties=["story"])
        hm = BossPhase(id="hm", name="HM", start_trigger=Condition(type="combat_start"),
                       difficulties=["master"])
        boss = self._boss([sm, hm])
        assert boss.initial_phase("master").id == "hm"
        assert boss.initial_phase("story").id == "sm"

    def test_no_phases_is_none(self):
        assert self._boss([]).initial_phase() is None

    def test_the_engine_opens_in_it(self):
        stub = BossPhase(id="stub", name="Stub")
        real = BossPhase(id="real", name="Real", start_trigger=Condition(type="combat_start"))
        state = BossEncounterState({"b": self._boss([stub, real])})
        change = state.feed(_ev("@P#1", "B"))
        assert state.active_phase_id == "real"
        assert change.phase_id == "real"


class TestBundledDefinitions:
    def _raw(self):
        for path in sorted(glob.glob(str(BUNDLED / "*.json"))):
            yield Path(path).name, json.load(open(path, encoding="utf-8"))

    def test_phase_ids_are_unique_within_a_boss(self):
        """Two phases with one id are indistinguishable to the engine: phase_by_id
        finds the first, and both are skipped when it is the active one."""
        offenders = []
        for name, d in self._raw():
            ids = [p["id"] for p in d.get("phases", [])]
            dup = sorted({i for i in ids if ids.count(i) > 1})
            if dup:
                offenders.append(f"{name}: {dup}")
        assert not offenders, "\n".join(offenders)

    def test_no_numeric_selector_is_left_where_it_cannot_match(self):
        """Ids belong on npc_appears / entity_death only; anywhere else they would
        sit in a name list and never match."""
        bad = []

        def walk(o, where):
            if isinstance(o, dict):
                if o.get("type") not in ("npc_appears", "entity_death") and any(
                        isinstance(x, int) for x in o.get("selector", [])):
                    bad.append(where)
                for v in o.values():
                    walk(v, where)
            elif isinstance(o, list):
                for v in o:
                    walk(v, where)
        for name, d in self._raw():
            walk(d, name)
        assert not bad, bad

    def test_every_bundled_numeric_selector_loads_as_ids(self):
        defs = load_definitions(BUNDLED)
        n = 0

        def conds(c):
            if c is None:
                return
            yield c
            for sub in c.conditions:
                yield from conds(sub)
            yield from conds(c.condition)

        for boss in defs.values():
            roots = [p.start_trigger for p in boss.phases] + [p.end_trigger for p in boss.phases]
            roots += [t.trigger for t in boss.timers] + [t.cancel_trigger for t in boss.timers]
            roots += [x for c in boss.counters for x in (c.increment_on, c.decrement_on, c.reset_on)]
            for root in roots:
                for c in conds(root):
                    if c.type in ("npc_appears", "entity_death"):
                        assert all(not s.isdigit() for s in map(str, c.selector)), (boss.id, c.selector)
                        n += len(c.selector_npc_ids)
        assert n >= 33  # the 33 that used to be dead

    def test_four_bosses_that_opened_in_the_wrong_phase_now_open_in_their_combat_start_phase(self):
        defs = load_definitions(BUNDLED)
        for boss_id, expected in (("the_terror_from_beyond", "tfb_phase1"),
                                  ("dread_council", None), ("master_blaster", None), ("raptus", None)):
            phase = defs[boss_id].initial_phase()
            assert phase.start_trigger is not None, boss_id
            if expected:
                assert phase.id == expected


class TestTerrorFromBeyondOnRealShapedEvents:
    """The definition driven end to end by lines shaped like the real log
    (ids and names copied from a Master pull on 2026-12-04)."""

    TENT_A = "Tunneling Tentacle {3025258999185408}:46735000192623"
    TENT_B = "Tunneling Tentacle {3025271884087296}:46735000192713"
    BOSS = "The Terror From Beyond {3025220344479744}:46735000187253"

    def _state(self, sim_clock):
        defs = load_definitions(BUNDLED)
        state = BossEncounterState({"the_terror_from_beyond": defs["the_terror_from_beyond"]})
        state.difficulty = "master"
        return state, TimerEngine()

    def _feed(self, state, engine, ev):
        engine.tick()
        state.feed(ev, timer_engine=engine)
        engine.feed(ev, boss_id="the_terror_from_beyond", phase_id=state.active_phase_id,
                    local_player_name=None, alacrity_pct=0.0)

    def _death(self, victim, ts):
        return _ev("@P#1", victim, effect_type="Event", effect_name="Death {836045448945493}",
                   ability="", ts=ts)

    def test_it_opens_in_tunneling_tentacles(self, sim_clock):
        state, engine = self._state(sim_clock)
        self._feed(state, engine, _ev(self.BOSS, "@P#1", ts="00:00:01.000"))
        assert state.active_phase_id == "tfb_phase1"

    def test_a_tentacle_spawning_starts_the_slam_countdown(self, sim_clock):
        state, engine = self._state(sim_clock)
        self._feed(state, engine, _ev(self.BOSS, "@P#1", ts="00:00:01.000"))
        self._feed(state, engine, _ev(self.TENT_A, "@P#1", ts="00:00:03.700"))
        assert any(t.label == "Tunneling Slam" for t in engine.active)

    def test_two_tentacle_deaths_move_it_to_add_dodge(self, sim_clock):
        state, engine = self._state(sim_clock)
        self._feed(state, engine, _ev(self.BOSS, "@P#1", ts="00:00:01.000"))
        self._feed(state, engine, _ev(self.TENT_A, "@P#1", ts="00:00:03.700"))
        self._feed(state, engine, self._death(self.TENT_A, "00:01:22.500"))
        assert state.active_phase_id == "tfb_phase1"      # one is not enough
        self._feed(state, engine, self._death(self.TENT_B, "00:01:23.300"))
        assert state.active_phase_id == "the_terror_from_beyond_p1_intermission"

    def test_the_adds_cast_in_the_real_log_starts_the_adds_timer(self, sim_clock):
        state, engine = self._state(sim_clock)
        self._feed(state, engine, _ev(self.BOSS, "@P#1", ts="00:00:01.000"))
        cast = parse_line(
            f"[00:00:34.700] [{self.TENT_A}|(0,0,0,0)|(100/100)] [=] [ {{3025916129181696}}] "
            f"[Event {{1}}: AbilityActivate {{2}}]", line_number=1)
        self._feed(state, engine, cast)
        # 31.0 s: measured over 31 real Master pulls, the next Adds cast came a
        # median 31.0 s after the last (the definition used to say 30).
        assert any(t.label == "Adds" and t.duration_seconds == 31.0 for t in engine.active)
