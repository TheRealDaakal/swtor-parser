"""
Children of Nul mechanics (Kenox Oro, Force Experiment V-0R), driven through
the real bundled definitions with real-syntax log lines.

What this proves: the translated definitions load, their chains/counters are
wired to each other correctly, and each trigger type fires on a line shaped
like the game's. What it does NOT prove: that the ids are right. No Children
of Nul pull has ever been in a local log, so every ability/effect id here is
taken on trust from the upstream data (see NOTICE-CHILDREN-OF-NUL.md).
"""
import json
from pathlib import Path

import pytest

from boss_definitions import load_definitions
from boss_intelligence import BossEncounterState
from log_parser import parse_line
from timers import TimerEngine

ROOT = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"
APPLY = "ApplyEffect {836045448945477}"
REMOVE = "RemoveEffect {836045448945478}"
MODIFY = "ModifyCharges {836045448953666}"
ENTER_COMBAT = "Event {836045448945472}: EnterCombat {836045448945489}"
CAST = "Event {836045448945472}: AbilityActivate {836045448945479}"
DAMAGE = f"{APPLY}: Damage {{836045448945501}}"

KENOX = "Kenox Oro {4922389003501568}:1001|(0,0,0,0)|(900000/1000000)"
EXPERIMENT = "Force Experiment V-0R {4932512241418240}:2001|(0,0,0,0)|(900000/1000000)"
ANA = "@Ana#1|(0,0,0,0)|(1/1)"
BOB = "@Bob#2|(0,0,0,0)|(1/1)"
CAROL = "@Carol#3|(0,0,0,0)|(1/1)"

SPLIT_FORCES = 4969234211799040
FREEZE = 4925593049104886
VENN = 4970050255585536
SHADOW_CLAIM = 4968658686181682
RADIANCE_CLAIM = 4968658686181674
JEDI_SIDE, SITH_SIDE = 4987792765485324, 4987797060452620
CRUSH = 5007098643480576
STARVING = 5007107233415439
PUNISHMENT = 4968555606966533


def L(source, target, ability, effect, tail=""):
    return parse_line(f"[18:44:05.178] [{source}] [{target}] [{ability}] [{effect}] {tail}".strip())


class Fight:
    def __init__(self, boss_id, boss_actor, difficulty="veteran", local="Ana"):
        self.defs = load_definitions(ROOT)
        self.state = BossEncounterState({boss_id: self.defs[boss_id]})
        self.state.difficulty = difficulty
        self.state.local_player_name = local
        self.engine = TimerEngine()
        self.boss = boss_actor
        self.feed(L(ANA, "=", "{1}", ENTER_COMBAT))
        self.feed(L(ANA, self.boss, "Shot {1}", DAMAGE, "(10 energy {1}) <10.0>"))
        assert self.state.active_boss is not None

    def feed(self, event):
        self.state.feed(event, self.engine)

    def cast(self, ability, source=None):
        self.feed(L(source or self.boss, "=", f"X {{{ability}}}", CAST))

    def effect(self, effect_id, target, kind=APPLY):
        self.feed(L(self.boss, target, f"M {{{effect_id}}}", f"{kind}: M {{{effect_id}}}"))

    def stacks(self, effect_id, target, n):
        self.feed(L(self.boss, target, f"M {{{effect_id}}}", f"{MODIFY}: M {{{effect_id}}}",
                    f"({n} charges {{836045448953667}})"))

    def tick(self):
        """Any following log line. A timer_started cancellation is seen by the
        engine on the NEXT event (started ids are collected at the top of
        each one) -- immaterial in a real log, which has many events a
        second, but a test has to supply that next line itself."""
        self.feed(L(ANA, self.boss, "Shot {1}", DAMAGE, "(10 energy {1}) <10.0>"))

    def running(self, timer_id):
        return self.engine.remaining_for_definition_id(timer_id)

    def rows(self, timer_id):
        return [t for t in self.engine.active if t.definition_id == timer_id]


# ------------------------------------------------------------------ structure
class TestStructure:
    def test_expected_inventory(self):
        defs = load_definitions(ROOT)
        # 15 ported, plus 4 measured from the author's log
        assert len(defs["kenox_oro"].timers) == 19 and len(defs["kenox_oro"].counters) == 4
        assert len(defs["force_experiment_v_0r"].timers) == 13  # 12 ported, 1 measured
        # nothing here is ported: these come from the author's log only
        for measured, count in (("engine_antechamber", 7), ("vunsilla_akossa", 16)):
            assert len(defs[measured].timers) == count and not defs[measured].counters

    @pytest.mark.parametrize("boss", ["kenox_oro", "force_experiment_v_0r"])
    def test_every_reference_resolves(self, boss):
        raw = json.loads((ROOT / f"{boss}.json").read_text(encoding="utf-8"))
        timer_ids = {t["id"] for t in raw["timers"]}
        counter_ids = {c["id"] for c in raw["counters"]}
        assert len(timer_ids) == len(raw["timers"]), "duplicate timer id"

        def walk(node):
            if isinstance(node, dict):
                if node.get("timer_id"):
                    assert node["timer_id"] in timer_ids, node
                if node.get("counter_id"):
                    assert node["counter_id"] in counter_ids, node
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(raw["timers"]); walk(raw["counters"])

    @pytest.mark.parametrize("boss", ["kenox_oro", "force_experiment_v_0r"])
    def test_attribution_travels_with_the_file(self, boss):
        raw = json.loads((ROOT / f"{boss}.json").read_text(encoding="utf-8"))
        assert "CC BY-SA 4.0" in raw["attribution"] and "BARAS" in raw["attribution"]

    def test_notice_and_license_text_ship_in_the_repo(self):
        repo = ROOT.parent
        assert "CC BY-SA 4.0" in (repo / "NOTICE-CHILDREN-OF-NUL.md").read_text(encoding="utf-8")
        assert (repo / "licenses" / "CC-BY-SA-4.0.txt").exists()


# ----------------------------------------------------------------- Kenox Oro
class TestKenoxOro:
    def test_enrage_runs_from_combat_start(self):
        f = Fight("kenox_oro", KENOX)
        assert f.running("kenox_oro_enrage") > 400

    def test_split_forces_cast_starts_its_timers_even_from_an_add_or_the_boss(self):
        f = Fight("kenox_oro", KENOX)
        f.cast(SPLIT_FORCES)
        # 23.8 s since the 2026-12-17 calibration (it was 40); anything over 20
        # still means "started and counting from the cast".
        assert f.running("kenox_oro_split_forces") > 20
        assert f.running("kenox_oro_deadly_dual_saber_throw") is not None

    def test_one_effect_landing_on_three_players_starts_one_timer_not_three(self):
        f = Fight("kenox_oro", KENOX)
        for who in (ANA, BOB, CAROL):
            f.effect(FREEZE, who)
        assert len(f.rows("kenox_oro_freeze_tag")) == 1

    def test_freeze_picks_the_low_stack_timer_while_stacks_are_under_three(self):
        f = Fight("kenox_oro", KENOX)
        f.effect(FREEZE, ANA)
        assert f.running("kenox_oro_freeze_tag") > 55
        assert f.running("kenox_oro_freeze_tag_high_stacks") is None

    def test_freeze_picks_the_high_stack_timer_at_three_shadow_stacks(self):
        f = Fight("kenox_oro", KENOX)
        f.stacks(SHADOW_CLAIM, ANA, 3)
        assert f.state.counters["kenox_oro_shadow_claim"] == 3
        # The stack change itself starts the side-switch timer; clear it so
        # this isolates the freeze-timer choice.
        f.engine.cancel_by_definition_id("kenox_oro_split_forces_side_switch")
        f.effect(FREEZE, BOB)
        assert f.running("kenox_oro_freeze_tag_high_stacks") > 45
        assert f.running("kenox_oro_freeze_tag") is None

    def test_a_stack_change_starts_the_side_switch_and_cancels_what_it_supersedes(self):
        f = Fight("kenox_oro", KENOX)
        f.cast(SPLIT_FORCES)
        f.effect(FREEZE, ANA)
        assert f.running("kenox_oro_split_forces") is not None
        assert f.running("kenox_oro_freeze_tag") is not None
        f.stacks(RADIANCE_CLAIM, ANA, 1)
        f.tick()
        assert f.running("kenox_oro_split_forces_side_switch") > 10
        assert f.running("kenox_oro_split_forces") is None
        assert f.running("kenox_oro_freeze_tag") is None

    def test_a_repeated_stack_line_at_the_same_count_is_not_a_change(self):
        f = Fight("kenox_oro", KENOX)
        f.stacks(RADIANCE_CLAIM, ANA, 2)
        f.engine.cancel_by_definition_id("kenox_oro_split_forces_side_switch")
        f.stacks(RADIANCE_CLAIM, ANA, 2)
        assert f.running("kenox_oro_split_forces_side_switch") is None

    def test_side_trackers_flip_between_jedi_and_sith(self):
        f = Fight("kenox_oro", KENOX)
        f.effect(JEDI_SIDE, ANA)
        assert f.state.counters["kenox_oro_jedi_side"] == 1
        assert f.state.counters["kenox_oro_sith_side"] == 0
        f.effect(SITH_SIDE, ANA)
        assert f.state.counters["kenox_oro_sith_side"] == 1
        assert f.state.counters["kenox_oro_jedi_side"] == 0  # reset by the opposite side

    def test_the_sith_side_gates_the_post_split_freeze(self):
        f = Fight("kenox_oro", KENOX)
        f.cast(SPLIT_FORCES)
        assert f.running("kenox_oro_freeze_after_split_forces") is None  # no side yet
        f.effect(SITH_SIDE, ANA)
        f.cast(SPLIT_FORCES)
        assert f.running("kenox_oro_freeze_after_split_forces") > 10

    def test_story_and_veteran_get_different_post_venn_timers(self):
        veteran = Fight("kenox_oro", KENOX, "veteran")
        veteran.effect(FREEZE, ANA)
        assert veteran.running("kenox_oro_split_forces_after_venn_freeze") is not None
        assert veteran.running("kenox_oro_split_forces_after_venn_freeze_sm") is None
        story = Fight("kenox_oro", KENOX, "story")
        story.effect(FREEZE, ANA)
        assert story.running("kenox_oro_split_forces_after_venn_freeze_sm") is not None
        assert story.running("kenox_oro_split_forces_after_venn_freeze") is None

    def test_high_stacks_alert_is_veteran_only(self):
        for diff, expect in (("veteran", True), ("story", False)):
            f = Fight("kenox_oro", KENOX, diff)
            f.effect(4987792765485330, ANA)
            assert (f.running("kenox_oro_high_stacks") is not None) is expect

    def test_stack_punishment_alert_is_for_the_local_player_only(self):
        f = Fight("kenox_oro", KENOX, local="Ana")
        f.effect(PUNISHMENT, BOB)
        assert f.running("kenox_oro_punishment_effect") is None
        f.effect(PUNISHMENT, ANA)
        assert f.running("kenox_oro_punishment_effect") is not None

    def test_venn_effect_ids_start_the_venn_timer(self):
        f = Fight("kenox_oro", KENOX)
        f.effect(VENN, ANA)
        assert f.running("kenox_oro_venn_diagram") > 55


# ------------------------------------------------------- Force Experiment V-0R
class TestForceExperiment:
    def hit(self, f, target, tail):
        f.feed(L(f.boss, target, f"Crush {{{CRUSH}}}", DAMAGE, tail))

    def test_opening_timers_start_with_combat(self):
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        for tid in ("force_experiment_1st_force_infused_clap", "force_experiment_1st_crush",
                    "force_experiment_1st_implant_malfunction"):
            assert f.running(tid) is not None, tid

    def test_crush_starts_from_a_landed_hit(self):
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        self.hit(f, ANA, "(9778 energy {1}) <9778.0>")
        assert f.running("force_experiment_crush") > 17

    @pytest.mark.parametrize("tail", [
        "(0 -parry {836045448945503}) <1.0>", "(0 -dodge {836045448945505}) <1.0>",
        "(0 -immune {836045448945506}) <1.0>"])
    def test_crush_also_starts_when_the_hit_is_avoided(self, tail):
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        self.hit(f, ANA, tail)
        assert f.running("force_experiment_crush") > 17

    def test_one_crush_hitting_several_targets_is_one_timer(self):
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        for who in (ANA, BOB, CAROL):
            self.hit(f, who, "(9778 energy {1}) <9778.0>")
        assert len(f.rows("force_experiment_crush")) == 1

    def test_a_different_ability_does_not_start_crush(self):
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        f.feed(L(EXPERIMENT, ANA, "Slap {999}", DAMAGE, "(10 energy {1}) <10.0>"))
        assert f.running("force_experiment_crush") is None

    def test_boss_is_starving_only_when_the_boss_is_the_recipient(self):
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        f.feed(L(ANA, ANA, f"M {{{STARVING}}}", f"{APPLY}: M {{{STARVING}}}"))
        assert f.running("force_experiment_is_starving") is None
        f.feed(L(ANA, EXPERIMENT, f"M {{{STARVING}}}", f"{APPLY}: M {{{STARVING}}}"))
        assert f.running("force_experiment_is_starving") is not None

    def test_bile_brain_rot_is_veteran_only_and_local_player_only(self):
        rot = 5008013471515042
        vet = Fight("force_experiment_v_0r", EXPERIMENT, "veteran", local="Ana")
        vet.effect(rot, BOB)
        assert vet.running("force_experiment_bile_brain_rot_received") is None
        vet.effect(rot, ANA)
        assert vet.running("force_experiment_bile_brain_rot_received") is not None
        story = Fight("force_experiment_v_0r", EXPERIMENT, "story", local="Ana")
        story.effect(rot, ANA)
        assert story.running("force_experiment_bile_brain_rot_received") is None

    def test_implant_malfunction_restarts_instead_of_stacking(self):
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        f.cast(5042514943803392)
        f.cast(5042514943803392)
        assert len(f.rows("force_experiment_implant_malfunction")) == 1

    def test_reversal_of_fortune_starts_clap_after_food_and_supersedes_the_opener(self):
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        f.cast(5016710780289024)
        f.tick()
        assert f.running("force_experiment_reversal_of_fortune") is not None
        assert f.running("force_experiment_force_infused_clap_after_food") is not None
        assert f.running("force_experiment_1st_force_infused_clap") is None

    def test_crush_after_food_waits_while_a_crush_is_still_more_than_5s_away(self):
        # The source only restarts Crush after Reversal of Fortune when no
        # Crush timer has more than 5s left; the opener has ~10s at pull start.
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        f.cast(5016710780289024)
        assert f.running("force_experiment_crush_after_food") is None
        assert f.running("force_experiment_1st_crush") is not None

    def test_crush_after_food_starts_once_no_crush_is_more_than_5s_away(self):
        f = Fight("force_experiment_v_0r", EXPERIMENT)
        f.engine.cancel_by_definition_id("force_experiment_1st_crush")  # as if it had run out
        f.cast(5016710780289024)
        assert f.running("force_experiment_crush_after_food") > 4
