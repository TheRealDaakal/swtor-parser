"""
Children of Nul timers measured from the author's own log.

The Engine Antechamber and Vunsilla Akossa had no timers at all, and Kenox Oro
had none for Smash, the Light Echo or the Remnants. The 2026-12-17 Enigma
session (8 Player Story) has one pull of each: a Kenox kill, an Antechamber
kill, and a Vunsilla wipe with her at 59%. The numbers below come from that
log. Six Vunsilla attempts, a Kenox kill and an Antechamber kill on
2026-12-24 then landed within 2 s of them. A published guide confirms the openings and gives the same values for
Story and Veteran, so timers it agrees with run in both. Timers that only our
log supports, or where the guide disagrees with it, run in Story only.

Vunsilla's droid timers come from one 2026-12-24 attempt and matched the next
within 0.5 s. Her final phase rests on the one kill that night. The guide's 8
minute enrage was dropped: that kill took 9:40 with no sign of one.

Every Dark Shockwave but those in the final phase ends with her leaving, shown
by the Return to the Platform effect about 5 s later. That effect, not the
Shockwave, is what stops the timers that carry on in the final phase.
"""
from pathlib import Path

import pytest

from boss_definitions import load_definitions
from boss_intelligence import BossEncounterState
from log_parser import parse_line
from timers import TimerEngine

BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"
CAST = "Event {836045448945472}: AbilityActivate {836045448945479}"
APPLY = "ApplyEffect {836045448945477}"
REMOVE = "RemoveEffect {836045448945478}"
DEATH = "Event {836045448945472}: Death {836045448945493}"

KENOX = "Kenox Oro {4922389003501568}:1"
ECHO = "Manifested Light Echo {4930807139401728}:2"
REMNANT = "Latent Dark Remnant {4988110593064960}:3"
DARK = "Dark Child of Nul {4946333446176768}:4"
VUN = "Vunsilla Akossa {4946380690817024}:5"
PILLAR = "Energy Alignment Controller {5079846799540224}:6"
VOR = "Force Experiment V-0R {4932512241418240}:7"
# two droids share this name; only this one casts Shocking and Burning Follower
DROID = "Calibration Protection Droid {4946410755588096}:8"
OTHER_DROID = "Calibration Protection Droid {4946402165653504}:9"

STORM, LATER_SHOCKWAVE, SHIELD = "4946178827354112", "5092229190254592", "4946299086438400"
LEAVES = "5084017212784898"
LEAP, RECLAMATION = "5088166151192576", "4946947626500096"
ACTIVATION, ALIGNED = "5083686500302848", "5060278928605194"


class Fight:
    def __init__(self, boss_id, difficulty="story"):
        self.boss_id = boss_id
        self.state = BossEncounterState({boss_id: load_definitions(BUNDLED)[boss_id]})
        self.state.difficulty = difficulty
        self.engine = TimerEngine()
        # the pillar and the Echo only act once the boss is in the fight
        self.cast({"kenox_oro": KENOX, "engine_antechamber": DARK, "vunsilla_akossa": VUN,
                   "force_experiment_v_0r": VOR}[boss_id], "1")

    def feed(self, src, tgt, ability, event):
        wrap = lambda e: e if e in ("=", "") else f"{e}|(0,0,0,0)|(90/100)"
        ev = parse_line(f"[00:00:15.400] [{wrap(src)}] [{wrap(tgt)}] [{ability}] [{event}]", line_number=1)
        self.engine.tick()
        self.state.feed(ev, timer_engine=self.engine)
        self.engine.feed(ev, boss_id=self.boss_id, phase_id=self.state.active_phase_id,
                         local_player_name=None, alacrity_pct=0.0)
        return {t.definition_id for t in self.engine.active}

    def cast(self, src, ability_id):
        return self.feed(src, "=", f" {{{ability_id}}}", CAST)

    def effect(self, src, effect_id, kind=APPLY):
        return self.feed(src, "=", " {1}", f"{kind}: X {{{effect_id}}}")

    def dies(self, npc):
        return self.feed("@P0#0", npc, "", DEATH)


def _timers(boss_id):
    return {t.id: t for t in load_definitions(BUNDLED)[boss_id].timers}


@pytest.mark.parametrize("boss_id, timer_id, seconds", [
    ("kenox_oro", "kenox_oro_1st_smash", 9.0),
    ("engine_antechamber", "engine_antechamber_1st_disrupting_blast", 15.2),
    ("engine_antechamber", "engine_antechamber_1st_wall_beams", 25.7),
    ("vunsilla_akossa", "vunsilla_akossa_1st_force_choke", 12.1),
    ("vunsilla_akossa", "vunsilla_akossa_1st_lightning_storm", 17.3),
    ("vunsilla_akossa", "vunsilla_akossa_1st_dark_shockwave", 40.1),
])
def test_opening_timers(boss_id, timer_id, seconds):
    t = _timers(boss_id)[timer_id]
    assert t.duration_seconds == seconds and t.trigger.type == "combat_start"


@pytest.mark.parametrize("boss_id, src, ability_id, expected", [
    ("kenox_oro", ECHO, "4987547952349184", {"kenox_oro_light_echo_shield_cast"}),
    ("kenox_oro", KENOX, "4997117139484672", {"kenox_oro_remnant_spawned", "kenox_oro_remnant_explodes"}),
    ("kenox_oro", KENOX, "4997134319353856", {"kenox_oro_remnant_spawned", "kenox_oro_remnant_explodes"}),
    ("engine_antechamber", DARK, LEAP,
     {"engine_antechamber_main_beam_cast", "engine_antechamber_main_beam_first_shot"}),
    ("engine_antechamber", DARK, RECLAMATION,
     {"engine_antechamber_disrupting_blast_after_beam", "engine_antechamber_wall_beams_after_beam"}),
    ("vunsilla_akossa", VUN, "4946178827354112", {"vunsilla_akossa_lightning_storm_next"}),
    ("vunsilla_akossa", VUN, "4946183122321408", {"vunsilla_akossa_dark_shockwave_cast"}),
    ("vunsilla_akossa", VUN, "5092229190254592", {"vunsilla_akossa_dark_shockwave_cast"}),
    ("vunsilla_akossa", DROID, "4961464615960576", {"vunsilla_akossa_shocking_energy_next"}),
    ("vunsilla_akossa", DROID, "4961447436091392", {"vunsilla_akossa_burning_follower_next"}),
    ("force_experiment_v_0r", VOR, "5016710780289024", {"force_experiment_implant_malfunction_after_food"}),
    # cast by the pillar, not by her
    ("vunsilla_akossa", PILLAR, "5063165146562560", {"vunsilla_akossa_pillar_pulse_next"}),
])
def test_a_real_cast_starts_its_timers(sim_clock, boss_id, src, ability_id, expected):
    assert expected <= Fight(boss_id).cast(src, ability_id)


def test_killing_the_remnant_stops_its_countdown(sim_clock):
    f = Fight("kenox_oro")
    assert "kenox_oro_remnant_explodes" in f.cast(KENOX, "4997117139484672")
    assert "kenox_oro_remnant_explodes" not in f.dies(REMNANT)


def test_the_main_beam_stops_the_cleave_countdown(sim_clock):
    f = Fight("engine_antechamber")
    assert "engine_antechamber_cleave_next" in f.cast(DARK, "4946174532386816")
    assert "engine_antechamber_cleave_next" not in f.cast(DARK, LEAP)


def test_the_pillar_round_ends_early_when_the_charge_is_delivered(sim_clock):
    f = Fight("vunsilla_akossa")
    assert {"vunsilla_akossa_pillar_round", "vunsilla_akossa_pillar_round_ends"} <= f.effect(PILLAR, ALIGNED)
    assert "vunsilla_akossa_pillar_round_ends" not in f.effect(PILLAR, ALIGNED, REMOVE)


def test_vunsilla_coming_down_restarts_her_opening_and_stops_the_pillar(sim_clock):
    f = Fight("vunsilla_akossa")
    f.cast(PILLAR, "5063165146562560")
    running = f.effect(VUN, ACTIVATION, REMOVE)
    assert {"vunsilla_akossa_force_choke_after_return",
            "vunsilla_akossa_lightning_storm_after_return"} <= running
    assert "vunsilla_akossa_pillar_pulse_next" not in running


def test_a_shockwave_stops_cleave_but_not_the_storm_repeat(sim_clock):
    f = Fight("vunsilla_akossa")
    f.cast(VUN, STORM)
    assert "vunsilla_akossa_cleave_next" in f.cast(VUN, "4946174532386816")
    running = f.cast(VUN, LATER_SHOCKWAVE)
    assert "vunsilla_akossa_cleave_next" not in running
    assert "vunsilla_akossa_lightning_storm_next" in running


def test_leaving_for_her_platform_stops_the_final_phase_countdowns(sim_clock):
    f = Fight("vunsilla_akossa")
    f.cast(VUN, STORM)
    repeats = {"vunsilla_akossa_lightning_storm_next", "vunsilla_akossa_dark_shockwave_next",
               "vunsilla_akossa_force_choke_after_shockwave"}
    assert repeats <= f.cast(VUN, LATER_SHOCKWAVE)
    assert not repeats & f.effect(VUN, LEAVES)


def test_her_death_stops_the_final_phase_countdowns(sim_clock):
    f = Fight("vunsilla_akossa")
    f.cast(VUN, STORM)
    f.cast(VUN, LATER_SHOCKWAVE)
    assert not {"vunsilla_akossa_lightning_storm_next", "vunsilla_akossa_dark_shockwave_next",
                "vunsilla_akossa_force_choke_after_shockwave"} & f.dies(VUN)


def test_the_last_landing_does_not_repeat_the_opening_order(sim_clock):
    # there she casts Lightning Storm and Dark Shockwave within 5 s of landing
    f = Fight("vunsilla_akossa")
    f.effect(VUN, ACTIVATION, REMOVE)
    assert "vunsilla_akossa_lightning_storm_after_return" not in f.cast(VUN, STORM)
    assert "vunsilla_akossa_force_choke_after_return" not in f.cast(VUN, LATER_SHOCKWAVE)


def test_the_final_shield_is_called(sim_clock):
    assert "vunsilla_akossa_final_shield_cast" in Fight("vunsilla_akossa").cast(VUN, SHIELD)


def test_only_the_right_droids_death_stops_the_droid_countdowns(sim_clock):
    f = Fight("vunsilla_akossa")
    both = {"vunsilla_akossa_shocking_energy_next", "vunsilla_akossa_burning_follower_next"}
    f.cast(DROID, "4961464615960576")
    assert both <= f.cast(DROID, "4961447436091392")
    assert both <= f.dies(OTHER_DROID)
    assert not both & f.dies(DROID)


def test_vunsilla_has_no_enrage_countdown():
    assert "vunsilla_akossa_enrage" not in _timers("vunsilla_akossa")


def test_vomiting_replaces_the_implant_malfunction_repeat(sim_clock):
    f = Fight("force_experiment_v_0r")
    assert "force_experiment_implant_malfunction" in f.cast(VOR, "5042514943803392")
    f.cast(VOR, "5016710780289024")
    running = f.cast(VOR, "1")  # a timer_started cancel is seen on the next line
    assert "force_experiment_implant_malfunction_after_food" in running
    assert "force_experiment_implant_malfunction" not in running


def test_timers_only_our_story_log_supports_stay_out_of_veteran(sim_clock):
    assert "vunsilla_akossa_pillar_pulse_next" not in Fight(
        "vunsilla_akossa", "veteran").cast(PILLAR, "5063165146562560")
    assert "engine_antechamber_wall_beams_after_beam" not in Fight(
        "engine_antechamber", "veteran").cast(DARK, RECLAMATION)
