"""
Foundry Guardian, Voss Mystics and Engine Antechamber: definitions named their
bosses something other than what the log calls them.

  Foundry Guardian      "Foundry Guardian"            -> "The Foundry Guardian"
  Voss Mystics          "Temu San" (and "Rada-Ki")    -> "Tem-Su" (and "Rada-Ki")
  Engine Antechamber    "Dark/Light Acolyte"          -> "Dark/Light Child of Nul"

Recognition uses npc ids, so every pull was found, which hid it. The kill test
waits for each boss NAME to die, so none of these could ever be a kill. Checked
against all 225 of the real logs: these are the only bosses whose names are
missing from the logs AND whose pulls had the real boss NPCs dying with no
player dying (Foundry Guardian 2 of 4 pulls, Voss Mystics 1 of 3, Engine
Antechamber 1 of 1). All four were labelled "reset" before.

Entities are written the way the game logs them: `Name {npc type id}:instance`.
"""
from pathlib import Path

from analysis.corpus import replay_pulls
from boss_definitions import load_definitions
from boss_intelligence import BossEncounterState
from conftest import log_line
from log_parser import parse_line
from timers import TimerEngine

BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"

FOUNDRY = "The Foundry Guardian {747710856560640}:10"
TEM_SU = "Tem-Su {4705596234268672}:20"
RADA_KI = "Rada-Ki {4705591939301376}:21"
DARK = "Dark Child of Nul {4946333446176768}:30"
LIGHT = "Light Child of Nul {4946329151209472}:31"


def _defs():
    return load_definitions(BUNDLED)


class TestTheNames:
    def test_foundry_guardian(self):
        assert _defs()["foundry_guardian"].boss_names == ["The Foundry Guardian"]
        assert _defs()["foundry_guardian"].kill_names() == ["The Foundry Guardian"]

    def test_voss_mystics_needs_both_to_die(self):
        boss = _defs()["voss_mystics"]
        assert boss.boss_names == ["Tem-Su", "Rada-Ki"]
        assert sorted(boss.kill_names()) == ["Rada-Ki", "Tem-Su"]

    def test_engine_antechamber_needs_both_to_die(self):
        boss = _defs()["engine_antechamber"]
        assert boss.boss_names == ["Dark Child of Nul", "Light Child of Nul"]
        assert sorted(boss.kill_names()) == ["Dark Child of Nul", "Light Child of Nul"]


def _log(tmp_path, bosses, dead):
    lines = [log_line("00:00:00.000", "@Dps#1", effect_type="Event", effect_name="EnterCombat {1}")]
    for i, who in enumerate(bosses):
        lines.append(log_line(f"00:00:{1 + i:02d}.000", who, ability="Intro", effect_name="AbilityActivate {1}"))
    lines.append(log_line("00:00:07.000", "@Dps#1", target=bosses[0], ability="Smash",
                          effect_name="Damage {2}", amount="1000"))
    for i, who in enumerate(dead):
        lines.append(log_line(f"00:00:{10 + i:02d}.000", "@Dps#1", target=who, ability="Smash",
                              effect_type="Event", effect_name="Death"))
    p = tmp_path / "combat_2026-12-17_15_00_00_1.txt"
    p.write_text("\n".join(lines) + "\n", encoding="cp1252")
    return str(p)


def _outcomes(tmp_path, bosses, dead):
    return [p["outcome"] for p in replay_pulls(_log(tmp_path, bosses, dead), _defs())]


class TestKills:
    def test_foundry_guardian_dying_is_a_kill(self, tmp_path):
        assert _outcomes(tmp_path, [FOUNDRY], [FOUNDRY]) == ["kill"]

    def test_foundry_guardian_alive_is_not(self, tmp_path):
        assert _outcomes(tmp_path, [FOUNDRY], []) != ["kill"]

    def test_voss_mystics_both_dying_is_a_kill(self, tmp_path):
        assert _outcomes(tmp_path, [TEM_SU, RADA_KI], [RADA_KI, TEM_SU]) == ["kill"]

    def test_voss_mystics_one_dying_is_not(self, tmp_path):
        # the real 2026-10-18 wipe: Rada-Ki died, Tem-Su did not
        assert _outcomes(tmp_path, [TEM_SU, RADA_KI], [RADA_KI]) != ["kill"]

    def test_engine_antechamber_both_dying_is_a_kill(self, tmp_path):
        assert _outcomes(tmp_path, [DARK, LIGHT], [DARK, LIGHT]) == ["kill"]

    def test_engine_antechamber_one_dying_is_not(self, tmp_path):
        assert _outcomes(tmp_path, [DARK, LIGHT], [DARK]) != ["kill"]


def test_foundry_guardians_charge_up_starts_its_timer(sim_clock):
    state = BossEncounterState({"foundry_guardian": _defs()["foundry_guardian"]})
    state.difficulty = "veteran"
    engine = TimerEngine()
    sim_clock(0.0)
    for line in (
        log_line("00:00:00.000", FOUNDRY, target="@P#1|(0,0,0,0)|(400000/400000)", ability="Slash {1}",
                 effect_name="Damage {2}"),
        f"[00:00:05.000] [{FOUNDRY}|(0,0,0,0)|(100/100)] [=] [Charge Up {{1}}] "
        f"[Event {{1}}: AbilityActivate {{2}}]",
    ):
        ev = parse_line(line, line_number=1)
        engine.tick()
        state.feed(ev, timer_engine=engine)
        engine.feed(ev, boss_id="foundry_guardian", phase_id=state.active_phase_id,
                    local_player_name=None, alacrity_pct=0.0)
    assert "foundry_guardian_orbs_molten_burst" in {t.definition_id for t in engine.active}
