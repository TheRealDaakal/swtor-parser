"""
Kephess the Undying: the definition said "Kephess", the log says "Kephess the Undying".

Boss recognition runs on npc ids, so the fight was always recognised, which hid
the problem. But everything that compares NAMES never matched: the boss as the
source of a cast, the 50% and 10% HP phases, and the kill test (the boss has to
be seen dying by name). Replaying the 2026-12-03 Asation Master log, only 2 of
18 timers fired, the Cascade and Burn phases never started, and every Kephess
kill in the corpus (08-30, 10-03, 10-24, 12-03/12-04) was labelled "reset".

With the real name: 8 timers fire, Cascade starts at 176.7 s and Burn at 286.1 s
on the 298 s kill, and the four kills are labelled kills (each has a parsed
death event for Kephess the Undying; no non-kill pull does).

Not fixed here, on purpose: seven Kephess timers are gated on a counter their
own cast increments (nanites_count eq 0 and the like), and the engine applies
the increment before it checks the condition, so the "eq 0" ones never fire.
That shape also exists in watchdog, nefra and kanoth. And four ORBS timers in
this file belong to Warlord Kephess (a separate fight with its own definition).
"""
from pathlib import Path

from boss_definitions import load_definitions
from boss_intelligence import BossEncounterState
from conftest import log_line
from log_parser import parse_line
from timers import TimerEngine

BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"
KEPHESS = "Kephess the Undying {3013121421606912}:69607000100001"


def _ev(source, target="@P#1|(0,0,0,0)|(400000/400000)", ability="Wrist Laser {1}",
        effect_type="ApplyEffect", effect_name="Damage {2}", ts="00:00:01.000"):
    return parse_line(log_line(ts, source, target=target, ability=ability,
                               effect_type=effect_type, effect_name=effect_name), line_number=1)


def _fight():
    defs = load_definitions(BUNDLED)
    state = BossEncounterState({"kephess_the_undying": defs["kephess_the_undying"]})
    state.difficulty = "master"
    return defs["kephess_the_undying"], state, TimerEngine()


def _feed(state, engine, ev):
    engine.tick()
    state.feed(ev, timer_engine=engine)
    engine.feed(ev, boss_id="kephess_the_undying", phase_id=state.active_phase_id,
                local_player_name=None, alacrity_pct=0.0)


class TestTheName:
    def test_the_boss_is_listed_under_the_name_the_log_uses(self):
        boss = load_definitions(BUNDLED)["kephess_the_undying"]
        assert boss.boss_names == ["Kephess the Undying"]

    def test_the_kill_test_waits_for_that_name_to_die(self):
        boss = load_definitions(BUNDLED)["kephess_the_undying"]
        assert boss.kill_names() == ["Kephess the Undying"]

    def test_the_hp_phases_watch_that_name(self):
        boss = load_definitions(BUNDLED)["kephess_the_undying"]
        sel = {p.id: p.start_trigger.selector for p in boss.phases if p.start_trigger}
        assert sel["kephess_cascade"] == ["Kephess the Undying"]
        assert sel["kephess_burn"] == ["Kephess the Undying"]

    def test_warlord_kephess_is_still_its_own_boss(self):
        defs = load_definitions(BUNDLED)
        assert defs["warlord_kephess"].boss_names[0] == "Warlord Kephess"
        assert "Kephess the Undying" not in defs["warlord_kephess"].boss_names


class TestOnRealShapedEvents:
    def test_the_fight_is_recognised_and_opens_in_main(self, sim_clock):
        _, state, engine = _fight()
        _feed(state, engine, _ev(KEPHESS))
        assert state.active_boss.id == "kephess_the_undying"
        assert state.active_phase_id == "kephess_main"

    def test_cascade_starts_when_kephess_drops_below_half(self, sim_clock):
        _, state, engine = _fight()
        _feed(state, engine, _ev(KEPHESS))
        hit = _ev("@P#1|(0,0,0,0)|(400000/400000)",
                  target=KEPHESS + "|(0,0,0,0)|(480000/1000000)", ts="00:02:56.700")
        _feed(state, engine, hit)
        assert state.active_phase_id == "kephess_cascade"

    def test_burn_starts_when_kephess_drops_below_ten_percent(self, sim_clock):
        _, state, engine = _fight()
        _feed(state, engine, _ev(KEPHESS))
        _feed(state, engine, _ev("@P#1|(0,0,0,0)|(400000/400000)",
                                 target=KEPHESS + "|(0,0,0,0)|(480000/1000000)", ts="00:02:56.700"))
        _feed(state, engine, _ev("@P#1|(0,0,0,0)|(400000/400000)",
                                 target=KEPHESS + "|(0,0,0,0)|(90000/1000000)", ts="00:04:46.100"))
        assert state.active_phase_id == "kephess_burn"

    def test_the_cascade_cast_starts_its_two_timers(self, sim_clock):
        _, state, engine = _fight()
        _feed(state, engine, _ev(KEPHESS))
        cast = parse_line(
            f"[00:03:04.200] [{KEPHESS}|(0,0,0,0)|(100/100)] [=] [Cascade {{3008070540066816}}] "
            f"[Event {{1}}: AbilityActivate {{2}}]", line_number=1)
        _feed(state, engine, cast)
        started = {t.definition_id: t.duration_seconds for t in engine.active}
        assert started["kephess_invulnerable"] == 9.0
        assert started["kephess_first_nanites"] == 15.0
