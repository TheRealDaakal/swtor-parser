"""
Valk & Jos: the definition said "Valk" and "Jos", the log says "Valk Beroya" and
"Jos Beroya".

Recognition runs on npc ids, so the fight was always found and the mistake hid.
But two things compare NAMES: the boss as the source of a cast (the Jet Charge
and Aerial Strike timers, which name no source and default to the boss names)
and the kill test, which waits for each boss name to die.

Measured on the real corpus: all four Valk & Jos pulls (2026-11-01, both
2026-12-16 pulls, 2026-12-18) have both Beroyas dying with no player deaths,
and all four were labelled "reset". With the real names all four are kills, and
the Jet Charge (5/6/5/3 casts) and Aerial Strike (3/4/3/2 casts) timers start
on every real cast.

Not changed here: those two timers are 30 s and 33 s, and consecutive real casts
are about 30.9 s and 33.4 s apart, so they expire ~0.9 s and ~0.4 s early.
"""
from pathlib import Path

from analysis.corpus import replay_pulls
from boss_definitions import load_definitions
from boss_intelligence import BossEncounterState
from conftest import log_line
from log_parser import parse_line
from timers import TimerEngine

BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"
VALK = "Valk Beroya {3384198006046720}:100"
JOS = "Jos Beroya {3384193711079424}:101"


def _defs():
    return load_definitions(BUNDLED)


class TestTheNames:
    def test_the_bosses_are_listed_under_the_names_the_log_uses(self):
        assert _defs()["valk_jos"].boss_names == ["Jos Beroya", "Valk Beroya"]

    def test_the_kill_test_waits_for_both_of_them(self):
        assert sorted(_defs()["valk_jos"].kill_names()) == ["Jos Beroya", "Valk Beroya"]


def _log(tmp_path, dead):
    lines = [
        log_line("00:00:00.000", "@Dps#1", effect_type="Event", effect_name="EnterCombat {1}"),
        log_line("00:00:01.000", VALK, ability="Jet Charge", effect_name="AbilityActivate {1}"),
        log_line("00:00:02.000", JOS, ability="Aerial Strike", effect_name="AbilityActivate {1}"),
        log_line("00:00:07.000", "@Dps#1", target=VALK, ability="Smash", effect_name="Damage {2}", amount="1000"),
    ]
    for i, who in enumerate(dead):
        lines.append(log_line(f"00:00:{10 + i:02d}.000", "@Dps#1", target=who, ability="Smash",
                              effect_type="Event", effect_name="Death"))
    p = tmp_path / "combat_2026-12-18_15_00_00_1.txt"
    p.write_text("\n".join(lines) + "\n", encoding="cp1252")
    return str(p)


class TestKillDetection:
    def test_both_dying_is_a_kill(self, tmp_path):
        pulls = replay_pulls(_log(tmp_path, [JOS, VALK]), _defs())
        assert [p["outcome"] for p in pulls] == ["kill"]

    def test_only_one_dying_is_not_a_kill(self, tmp_path):
        pulls = replay_pulls(_log(tmp_path, [JOS]), _defs())
        assert [p["outcome"] for p in pulls] != ["kill"]


def _started(sim_clock, who, ability, ability_id):
    state = BossEncounterState({"valk_jos": _defs()["valk_jos"]})
    state.difficulty = "veteran"
    engine = TimerEngine()
    sim_clock(0.0)
    for line in (
        log_line("00:00:00.000", who, target="@P#1|(0,0,0,0)|(400000/400000)", ability="Slash {1}",
                 effect_name="Damage {2}"),
        f"[00:00:05.000] [{who}|(0,0,0,0)|(100/100)] [=] [{ability} {{{ability_id}}}] "
        f"[Event {{1}}: AbilityActivate {{2}}]",
    ):
        ev = parse_line(line, line_number=1)
        engine.tick()
        state.feed(ev, timer_engine=engine)
        engine.feed(ev, boss_id="valk_jos", phase_id=state.active_phase_id,
                    local_player_name=None, alacrity_pct=0.0)
    return {t.definition_id for t in engine.active}


class TestTimers:
    def test_jet_charge_by_valk_starts_its_timer(self, sim_clock):
        assert "valk_jos_orbs_jet_charge" in _started(sim_clock, VALK, "Jet Charge", "3395794417745920")

    def test_aerial_strike_by_jos_starts_its_timer(self, sim_clock):
        assert "valk_jos_orbs_aerial_strike" in _started(sim_clock, JOS, "Aerial Strike", "3394445798014976")
