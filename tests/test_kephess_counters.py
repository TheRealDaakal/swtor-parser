"""
Kephess the Undying: timers gated on a counter that their own cast bumps.

The engine updates counters BEFORE it checks a timer's conditions, so a timer
triggered by the very cast that increments its counter sees the post-increment
value. The Kephess definition was written for the pre-increment value, which
left three timers unable to fire at all (Laser Blast, Nanites 1, Jump 1) and
made the others fire one cast early (the "2nd" Nanites timer on the first cast).

Checked against the 2026-12-03 Asation Master 298 s kill, the 2026-10-03
Veteran pull and the Story pulls:
  - Corrupted Nanites (6 casts, ~15.4 s apart): Nanites 1 on cast 1, 2 on
    cast 2, 3 on cast 3; each timer expires 0.1 to 0.8 s before the next cast.
  - Laser Blast follows every SECOND Overcharge cast (#2, #4, #6, #8, #10) by
    4.3 to 4.9 s, never the odd ones. All 5 real Laser Blasts get a timer, each
    expiring within -0.45 to +0.23 s of the real one. The counter is reset by the
    real Laser Blast cast (counter_reaches is one-shot per pull, so it cannot
    cycle).
Not changed: the Nanites counter still resets once, at 4, so cycles after the
second are not covered; and what the Jump alert predicts is unverified.
"""
import json
from pathlib import Path

from boss_definitions import load_definitions
from boss_intelligence import BossEncounterState
from conftest import log_line
from log_parser import parse_line
from timers import TimerEngine

BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"
KEPHESS = "Kephess the Undying {3013121421606912}:69607000100001"
NANITES = "2977765250826240"
OVERCHARGE = "3012687629910016"


def _fight(difficulty="master"):
    defs = load_definitions(BUNDLED)
    state = BossEncounterState({"kephess_the_undying": defs["kephess_the_undying"]})
    state.difficulty = difficulty
    return state, TimerEngine()


def _cast(state, engine, clock, t, name, ability_id):
    clock(t)
    ev = parse_line(
        f"[00:00:{int(t) % 60:02d}.000] [{KEPHESS}|(0,0,0,0)|(100/100)] [=] "
        f"[{name} {{{ability_id}}}] [Event {{1}}: AbilityActivate {{2}}]", line_number=1)
    engine.tick()
    state.feed(ev, timer_engine=engine)
    engine.feed(ev, boss_id="kephess_the_undying", phase_id=state.active_phase_id,
                local_player_name=None, alacrity_pct=0.0)
    return {x.definition_id for x in engine.active}


def _start(state, engine, clock):
    clock(0.0)
    state.feed(parse_line(log_line("00:00:00.000", KEPHESS, target="@P#1|(0,0,0,0)|(400000/400000)",
                                   ability="Wrist Laser {1}", effect_name="Damage {2}"), line_number=1),
               timer_engine=engine)



class TestNanites:
    def _run(self, sim_clock, n, difficulty="master"):
        state, engine = _fight(difficulty)
        _start(state, engine, sim_clock)
        out = []
        for i in range(n):
            out.append(_cast(state, engine, sim_clock, 20 + 60 * i, "Corrupted Nanites", NANITES))
        return out

    def test_master_casts_one_two_three_get_their_own_timers(self, sim_clock):
        c1, c2, c3 = self._run(sim_clock, 3)
        assert {"kephess_nanites_1", "kephess_jump_1"} <= c1
        assert "kephess_nanites_2_mm" not in c1 and "kephess_nanites_3" not in c1
        assert "kephess_nanites_2_mm" in c2
        assert "kephess_nanites_1" not in c2 and "kephess_nanites_3" not in c2
        assert {"kephess_nanites_3", "kephess_jump_3"} <= c3
        assert "kephess_nanites_2_mm" not in c3

    def test_the_fourth_cast_has_no_nanites_timer(self, sim_clock):
        c4 = self._run(sim_clock, 4)[3]
        assert not {i for i in c4 if i.startswith("kephess_nanites") or i.startswith("kephess_jump")}

    def test_veteran_uses_its_own_second_timer(self, sim_clock):
        c1, c2, _ = self._run(sim_clock, 3, "veteran")
        assert "kephess_nanites_2_vm" in c2 and "kephess_nanites_2_mm" not in c2
        assert "kephess_nanites_1" in c1

    def test_story_gets_none(self, sim_clock):
        for ids in self._run(sim_clock, 4, "story"):
            assert not {i for i in ids if i.startswith("kephess_nanites") or i.startswith("kephess_jump")}


class TestLaserBlast:
    def _overcharge_run(self, sim_clock, n):
        state, engine = _fight()
        _start(state, engine, sim_clock)
        out = []
        for i in range(n):
            t = 20 + 60 * i
            out.append("kephess_laser_blast" in _cast(state, engine, sim_clock, t, "Overcharge", OVERCHARGE))
            # the real Laser Blast follows every second Overcharge by ~4.4 s
            if i % 2 == 1:
                _cast(state, engine, sim_clock, t + 4.4, "Laser Blast", "1")
        return out

    def test_only_every_second_overcharge_starts_the_timer(self, sim_clock):
        assert self._overcharge_run(sim_clock, 10) == [False, True] * 5

    def test_it_keeps_working_past_the_second_cycle(self, sim_clock):
        # counter_reaches resets only once per pull; resetting on the real
        # Laser Blast cast is what lets the fifth timer start.
        assert self._overcharge_run(sim_clock, 10)[9] is True

    def test_the_timer_is_4_5_seconds(self):
        d = json.load(open(BUNDLED / "kephess_the_undying.json", encoding="utf-8"))
        assert [t["duration_seconds"] for t in d["timers"] if t["id"] == "kephess_laser_blast"] == [4.5]


def _key(c):
    if not isinstance(c, dict):
        return None
    return (c.get("type"), (c.get("keyword") or "").lower(), tuple(sorted(map(str, c.get("ability_ids") or []))))


def _walk(c):
    if isinstance(c, dict):
        yield c
        for v in c.get("conditions") or []:
            yield from _walk(v)
        if c.get("condition"):
            yield from _walk(c["condition"])


def test_no_bundled_timer_waits_for_a_counter_value_its_own_trigger_has_just_passed():
    """The engine bumps a counter before it checks the timer, so a timer
    triggered by the same event that increments its counter can never see 0.
    A gate of "eq 0" or "lt 1" on such a counter can never fire."""
    bad = []
    for f in sorted(BUNDLED.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        counters = {c["id"]: c for c in d.get("counters", [])}
        for t in d.get("timers", []):
            tk = _key(t.get("trigger"))
            for cond in t.get("conditions") or []:
                for x in _walk(cond):
                    c = counters.get(x.get("counter_id")) if x.get("type") == "counter_compare" else None
                    if not c or not c.get("increment_on") or not tk:
                        continue
                    ik = _key(c["increment_on"])
                    same = ik[0] == tk[0] and ((ik[1] and ik[1] == tk[1]) or (ik[2] and ik[2] == tk[2]))
                    v = x.get("value") or 0
                    never = (x["operator"] == "eq" and v == 0) or (x["operator"] == "lt" and v <= 1) \
                        or (x["operator"] == "lte" and v < 1)
                    if same and never:
                        bad.append((d["id"], t.get("id"), x["operator"], v))
    assert not bad, f"timers that can never fire: {bad}"
