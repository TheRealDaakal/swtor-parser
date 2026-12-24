"""
Uprising timers, measured from the author's own Master-mode pulls.

BARAS ships no Uprising timers, so these come only from real December 2026
casts. Countdowns use the shortest gaps seen, so they call slightly early
rather than late, and are limited to Master because no other mode was logged.
Replaying every logged pull: 273 of 296 spoken countdowns landed within 4 s of
the real cast. Sterla, Tassar and the Gargantuan rest on 9 kills each; the
other seven bosses on one or two pulls.
"""
import json
from pathlib import Path

import pytest

from boss_definitions import load_definitions
from boss_intelligence import BossEncounterState
from log_parser import parse_line
from timers import TimerEngine

BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"
TIMED = ["scout_captain_sterla", "commander_tassar", "primal_gargantuan", "forgemaster_droub",
         "refactored_battle_droid", "kt_55_and_pr_98", "lord_anril_and_major_korven",
         "major_nayva_isoder", "captain_dakarus_garnik", "elarea_aldraste"]


class Fight:
    def __init__(self, boss_id, difficulty="master"):
        self.defs = load_definitions(BUNDLED)
        self.boss_id = boss_id
        self.state = BossEncounterState({boss_id: self.defs[boss_id]})
        self.state.difficulty = difficulty
        self.engine = TimerEngine()

    def _feed(self, line):
        ev = parse_line(line, line_number=1)
        self.engine.tick()
        self.state.feed(ev, timer_engine=self.engine)
        self.engine.feed(ev, boss_id=self.boss_id, phase_id=self.state.active_phase_id,
                         local_player_name=None, alacrity_pct=0.0)
        return {t.definition_id for t in self.engine.active}

    def _npc(self, name):
        d = self.defs[self.boss_id]
        return f"{name} {{{d.boss_npc_ids[d.boss_names.index(name)]}}}:77|(0,0,0,0)|"

    def cast(self, name, ability_id):
        return self._feed(f"[00:00:15.400] [{self._npc(name)}(90/100)] [=] [ {{{ability_id}}}] "
                          f"[Event {{1}}: AbilityActivate {{2}}]")

    def dies(self, name):
        return self._feed(f"[00:00:16.400] [@P0#0|(0,0,0,0)|(100/100)] [{self._npc(name)}(0/100)] [] "
                          f"[Event {{836045448945472}}: Death {{836045448945493}}]")


@pytest.mark.parametrize("boss_id", TIMED)
def test_every_timer_starts_on_its_own_cast(sim_clock, boss_id):
    raw = json.loads((BUNDLED / f"{boss_id}.json").read_text(encoding="utf-8"))
    assert raw["timers"]
    for t in raw["timers"]:
        fight = Fight(boss_id)
        assert t["id"] in fight.cast(raw["boss_names"][0], t["trigger"]["ability_ids"][0])


def test_a_countdown_stops_when_its_caster_dies(sim_clock):
    """Sterla's towers were called 20 s after she died, while adds were left."""
    f = Fight("scout_captain_sterla")
    assert "scout_captain_sterla_overload_towers_next" in f.cast("Scout Captain Sterla", "4057438424662016")
    assert "scout_captain_sterla_overload_towers_next" not in f.dies("Scout Captain Sterla")


def test_the_gargantuans_shield_phase_stops_smash_and_toss_and_starts_howl(sim_clock):
    f = Fight("primal_gargantuan")
    f.cast("Primal Gargantuan", "4059268080730112")
    running = f.cast("Primal Gargantuan", "4059255195828224")
    assert {"primal_gargantuan_smash_next", "primal_gargantuan_toss_next"} <= running
    assert f.cast("Primal Gargantuan", "4061862240976896") == set()
    assert f.cast("Primal Gargantuan", "4059315325370368") == {"primal_gargantuan_howl_next"}


def test_measured_countdowns_stay_out_of_modes_never_logged(sim_clock):
    f = Fight("scout_captain_sterla", difficulty="story")
    running = f.cast("Scout Captain Sterla", "4057945230802944")
    assert running == {"scout_captain_sterla_vengeful_slam_cast"}  # the cast itself is still called
