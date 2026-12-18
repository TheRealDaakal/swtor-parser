"""
Two conditions waiting on the same NPC must each see it appear.

`npc_appears` fires once per kind of NPC per fight. That "already seen" record
was one set shared by every condition, so when a phase and several first-cast
timers (or two timers) all waited on the same NPC, the first one evaluated
used it up and the rest never fired for the whole pull. hp_below and
counter_reaches had already been fixed for exactly this by keying on the
condition object; npc_appears was missed.

Found replaying the 2026-12-14 log: on the Trandoshans, Greus appears at about
+3 s in every real pull, trandos_divebomb_1st fired, and
trandos_fire_blast_1st (the same selector, also Master) never did. Eight
selectors in six bundled bosses share an NPC this way: Coratanni (Ruugar, a
phase and five timers), Styrak (a phase and five timers), Dread Council,
Dominique, Olok and the Trandoshans (Titax, Greus, Ultimate Hunter).
"""
import json
from pathlib import Path

from boss_definitions import Condition, EvalContext, _definition_from_dict, load_definitions
from boss_intelligence import BossEncounterState
from conftest import log_line
from log_parser import parse_line
from timers import TimerEngine

BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"


def _ev(source, target="", ts="00:00:01.000"):
    return parse_line(log_line(ts, source, target=target, ability="Slam {1}",
                               effect_type="ApplyEffect", effect_name="Damage {2}"), line_number=1)


def _ctx(event, seen):
    return EvalContext(
        event=event, boss_names=[], local_player_name=None, counters={},
        seen_entities=seen, recently_expired_timer_ids=[], recently_ended_phase_ids=[],
        fired_hp_thresholds=set(), recently_entered_phase_ids=[], active_phase_id=None,
        fired_counter_reaches=set(), recently_started_timer_ids=[], changed_counter_ids=set(),
    )


NPC = "Greus {4245978899021824}:1"


class TestTwoConditionsOneNpc:
    def test_each_condition_sees_the_npc_appear(self):
        a = Condition(type="npc_appears", selector=["Greus"])
        b = Condition(type="npc_appears", selector=["Greus"])
        seen = set()
        ev = _ev(NPC, "@P#1")
        assert a.matches(_ctx(ev, seen)) is True
        assert b.matches(_ctx(ev, seen)) is True        # used to be False: a had consumed it

    def test_the_same_condition_still_fires_only_once_per_npc_kind(self):
        a = Condition(type="npc_appears", selector=["Greus"])
        seen = set()
        assert a.matches(_ctx(_ev(NPC, "@P#1"), seen)) is True
        assert a.matches(_ctx(_ev(NPC, "@P#1", ts="00:00:02.000"), seen)) is False

    def test_it_works_for_id_selectors_too(self):
        a = Condition(type="npc_appears", selector_npc_ids=["4245978899021824"])
        b = Condition(type="npc_appears", selector_npc_ids=["4245978899021824"])
        seen = set()
        ev = _ev(NPC, "@P#1")
        assert a.matches(_ctx(ev, seen)) is True
        assert b.matches(_ctx(ev, seen)) is True

    def test_peeking_without_commit_consumes_nothing(self):
        a = Condition(type="npc_appears", selector=["Greus"])
        seen = set()
        ev = _ev(NPC, "@P#1")
        assert a.matches(_ctx(ev, seen), commit=False) is True
        assert seen == set()
        assert a.matches(_ctx(ev, seen)) is True


class TestTrandoshansOnRealShapedEvents:
    def test_both_greus_first_timers_start_when_greus_appears(self):
        defs = load_definitions(BUNDLED, None)
        state = BossEncounterState(defs)
        engine = TimerEngine()
        for ts, src in (("00:00:01.000", "Titax {4245970309087232}:1"),
                        ("00:00:03.000", "Greus {4245978899021824}:2")):
            ev = _ev(src, "@P#1", ts=ts)
            engine.tick()
            state.feed(ev, timer_engine=engine)
            engine.feed(ev, boss_id=state.active_boss and state.active_boss.id,
                        phase_id=state.active_phase_id, local_player_name=None, alacrity_pct=0.0)
        started = {t.definition_id for t in engine.active}
        assert "trandos_divebomb_1st" in started
        assert "trandos_fire_blast_1st" in started


class TestBundledDefinitionsShareNpcsSafely:
    def test_every_shared_npc_selector_is_now_reachable_by_each_user(self):
        """Every npc_appears condition in the bundled bosses fires on its own NPC,
        even when other conditions in the same boss wait on the same one."""
        for f in sorted(BUNDLED.glob("*.json")):
            d = json.loads(f.read_text(encoding="utf-8"))
            definition = _definition_from_dict(d)
            conds = []
            for ph in definition.phases:
                conds += [c for c in (ph.start_trigger, ph.end_trigger) if c and c.type == "npc_appears"]
            for t in definition.timers:
                if t.trigger and t.trigger.type == "npc_appears":
                    conds.append(t.trigger)
            by = {}
            for c in conds:
                for k in list(c.selector) + [f"#{i}" for i in c.selector_npc_ids]:
                    by.setdefault(k, []).append(c)
            for key, users in by.items():
                if len(users) < 2:
                    continue
                if key.startswith("#"):
                    ev = _ev(f"X {{{key[1:]}}}:1", "@P#1")
                else:
                    ev = _ev(f"{key} {{1}}:1", "@P#1")
                seen = set()
                results = [c.matches(_ctx(ev, seen)) for c in users]
                assert all(results), f"{d['id']}: '{key}' shared by {len(users)} conditions, results {results}"
