"""
Parser/engine support needed by the Children of Nul timers: effect ids that
are distinct from ability ids, stack counts from ModifyCharges lines,
effect stacks as a counter source, explicit "any source", and damage_taken
with defence outcomes. Every log line below is shaped like a real one (the
ids are the game's real effect-type / damage / mitigation ids).
"""
import json
from pathlib import Path

import pytest

from boss_definitions import (
    BossCounter, BossDefinition, BossPhase, Condition, EffectStackSpec,
    EvalContext, _definition_from_dict,
)
from boss_intelligence import BossEncounterState
from log_parser import parse_line
from timers import TimerEngine

APPLY = "ApplyEffect {836045448945477}"
REMOVE = "RemoveEffect {836045448945478}"
MODIFY = "ModifyCharges {836045448953666}"
BOSS = "Kenox Oro {4922389003501568}:1001|(0,0,0,0)|(900000/1000000)"
EFFECT = 4968658686181674
OTHER_EFFECT = 4968658686181682


def _line(source, target, ability, effect, tail=""):
    return (f"[18:44:05.178] [{source}] [{target}] [{ability}] [{effect}] {tail}").strip()


def _stack_line(target, kind, effect_id=EFFECT, n=None):
    tail = f"({n} charges {{836045448953667}})" if n is not None else ""
    effect = {"apply": APPLY, "modify": MODIFY, "remove": REMOVE}[kind]
    return _line(BOSS, f"@{target}#1|(0,0,0,0)|(1/1)", f"Claim {{{effect_id}}}",
                 f"{effect}: Claim {{{effect_id}}}", tail)


def _ctx(event, boss_names=("Kenox Oro",), local=None):
    return EvalContext(event, list(boss_names), local, {}, set(), [], [], set(), [])


# --------------------------------------------------------------- log parsing
class TestParsing:
    def test_effect_id_is_the_second_id_not_the_effect_type_id(self):
        e = parse_line(_stack_line("Ana", "apply"))
        assert e.effect_id == str(EFFECT)
        assert e.effect_id != "836045448945477"   # the ApplyEffect type id

    def test_effect_id_is_independent_of_ability_id(self):
        line = _line(BOSS, "@Ana#1|(0,0,0,0)|(1/1)", "Big Slam {111}",
                     f"{APPLY}: Bleed {{222}}")
        e = parse_line(line)
        assert (e.ability_id, e.effect_id) == ("111", "222")

    def test_unnamed_effect_still_has_an_id(self):
        e = parse_line(_line(BOSS, "@Ana#1|(0,0,0,0)|(1/1)", "{111}", f"{APPLY}: {{222}}"))
        assert e.effect_id == "222"

    def test_line_without_an_effect_colon_has_no_effect_id(self):
        e = parse_line(_line(BOSS, "@Ana#1|(0,0,0,0)|(1/1)", "X {1}", "Spend {836045448945473}"))
        assert e.effect_id is None

    def test_modify_charges_reads_the_stack_count(self):
        assert parse_line(_stack_line("Ana", "modify", n=3)).charges == 3

    def test_non_charge_lines_have_no_charges(self):
        assert parse_line(_stack_line("Ana", "apply")).charges is None

    @pytest.mark.parametrize("tail,expected", [
        ("(0 -parry {836045448945503})", ("parry",)),
        ("(0 -dodge {836045448945505})", ("dodge",)),
        ("(0 -immune {836045448945506})", ("immune",)),
        ("(5974 energy {836045448940874} -shield {836045448945509} (3663 absorbed {836045448945511}))", ("shield",)),
        ("(812 kinetic {836045448940873})", ()),
    ])
    def test_damage_mitigation_words(self, tail, expected):
        e = parse_line(_line(BOSS, "@Ana#1|(0,0,0,0)|(1/1)", "Slam {1}",
                             "ApplyEffect {836045448945477}: Damage {836045448945501}", tail))
        assert e.damage_mitigation == expected


# ---------------------------------------------------------------- conditions
class TestEffectIdConditions:
    def test_effect_applied_matches_by_effect_id(self):
        e = parse_line(_stack_line("Ana", "apply"))
        assert Condition(type="effect_applied", effect_ids=[str(EFFECT)]).matches(_ctx(e))
        assert not Condition(type="effect_applied", effect_ids=[str(OTHER_EFFECT)]).matches(_ctx(e))

    def test_effect_id_does_not_match_a_removal(self):
        e = parse_line(_stack_line("Ana", "remove"))
        assert not Condition(type="effect_applied", effect_ids=[str(EFFECT)]).matches(_ctx(e))
        assert Condition(type="effect_removed", effect_ids=[str(EFFECT)]).matches(_ctx(e))

    def test_a_missing_id_never_matches_an_id_condition(self):
        e = parse_line(_line(BOSS, "@Ana#1|(0,0,0,0)|(1/1)", "X {1}", "Spend {836045448945473}"))
        assert not Condition(type="effect_applied", effect_ids=[str(EFFECT)]).matches(_ctx(e))

    def test_local_player_target_scoping_still_applies(self):
        e = parse_line(_stack_line("Ana", "apply"))
        cond = Condition(type="effect_applied", effect_ids=[str(EFFECT)], target="local_player")
        assert cond.matches(_ctx(e, local="Ana"))
        assert not cond.matches(_ctx(e, local="Bob"))

    def test_target_npc_id_selects_a_boss_as_the_recipient(self):
        on_boss = parse_line(_line("@Ana#1|(0,0,0,0)|(1/1)", BOSS, "Feed {1}", f"{APPLY}: Fed {{{EFFECT}}}"))
        on_player = parse_line(_stack_line("Ana", "apply"))
        cond = Condition(type="effect_applied", effect_ids=[str(EFFECT)],
                         target_npc_ids=["4922389003501568"])
        assert cond.matches(_ctx(on_boss))
        assert not cond.matches(_ctx(on_player))


class TestAnySource:
    def _cast(self, source):
        return parse_line(_line(source, "=", "Split Forces {4969234211799040}",
                                "Event {836045448945472}: AbilityActivate {836045448945479}"))

    def test_omitted_source_defaults_to_boss_names(self):
        cond = Condition(type="ability_cast", ability_ids=["4969234211799040"])
        assert cond.matches(_ctx(self._cast(BOSS)))
        assert not cond.matches(_ctx(self._cast("Some Add {1}:2|(0,0,0,0)|(1/1)")))

    def test_explicit_any_source_matches_an_add(self):
        cond = Condition(type="ability_cast", ability_ids=["4969234211799040"], any_source=True)
        assert cond.matches(_ctx(self._cast("Some Add {1}:2|(0,0,0,0)|(1/1)")))


class TestDamageTaken:
    ABILITY = "5007098643480576"

    def _hit(self, tail):
        return parse_line(_line(BOSS, "@Ana#1|(0,0,0,0)|(1/1)", f"Crush {{{self.ABILITY}}}",
                                "ApplyEffect {836045448945477}: Damage {836045448945501}", tail))

    def _cond(self, **kw):
        return Condition(type="damage_taken", ability_ids=[self.ABILITY], any_source=True, **kw)

    def test_landed_damage_matches_with_no_mitigation_listed(self):
        assert self._cond().matches(_ctx(self._hit("(9778 energy {836045448940874}) <9778.0>")))

    def test_shielded_but_landed_still_counts_as_landed(self):
        hit = self._hit("(5974 energy {1} -shield {836045448945509} (3663 absorbed {2})) <5974.0>")
        assert self._cond().matches(_ctx(hit))

    @pytest.mark.parametrize("word,id_", [("parry", 836045448945503), ("dodge", 836045448945505),
                                           ("miss", 836045448945502), ("immune", 836045448945506)])
    def test_an_avoided_attempt_is_not_landed_damage(self, word, id_):
        assert not self._cond().matches(_ctx(self._hit(f"(0 -{word} {{{id_}}}) <1.0>")))

    def test_mitigation_list_matches_only_those_outcomes(self):
        cond = self._cond(mitigation=["parry", "dodge"])
        assert cond.matches(_ctx(self._hit("(0 -parry {836045448945503}) <1.0>")))
        assert not cond.matches(_ctx(self._hit("(0 -miss {836045448945502}) <1.0>")))
        assert not cond.matches(_ctx(self._hit("(9778 energy {1}) <9778.0>")))

    def test_the_boss_pair_in_the_source_matches_any_hit_on_the_ability(self):
        # Source pairs a landed-damage condition with a mitigated one under any_of.
        both = Condition(type="any_of", conditions=[
            self._cond(), self._cond(mitigation=["miss", "parry", "dodge", "shield", "reflected", "immune"])])
        assert both.matches(_ctx(self._hit("(9778 energy {1}) <9778.0>")))
        assert both.matches(_ctx(self._hit("(0 -immune {836045448945506}) <1.0>")))

    def test_other_abilities_do_not_match(self):
        other = parse_line(_line(BOSS, "@Ana#1|(0,0,0,0)|(1/1)", "Slap {999}",
                                 "ApplyEffect {836045448945477}: Damage {836045448945501}",
                                 "(5 energy {1}) <5.0>"))
        assert not self._cond().matches(_ctx(other))

    def test_non_damage_events_do_not_match(self):
        assert not self._cond().matches(_ctx(parse_line(_stack_line("Ana", "apply"))))


# ------------------------------------------------------------ stack counters
def _state(aggregation="max", reset_on=None):
    counter = BossCounter(
        id="claim", name="Claim stacks", reset_on=reset_on,
        track_effect_stacks=EffectStackSpec(effect_ids=[str(EFFECT)], aggregation=aggregation))
    boss = BossDefinition(
        id="kenox", name="Kenox Oro", boss_names=["Kenox Oro"],
        phases=[BossPhase(id="main", name="Main", start_trigger=Condition(type="combat_start"))],
        counters=[counter])
    state = BossEncounterState({"kenox": boss})
    engine = TimerEngine()
    # Recognise the boss with an ordinary hit on it.
    state.feed(parse_line(_line("@Ana#1|(0,0,0,0)|(1/1)", BOSS, "Shot {1}",
                                "ApplyEffect {836045448945477}: Damage {836045448945501}",
                                "(10 energy {1}) <10.0>")), engine)
    assert state.active_boss is not None
    return state, engine


def _feed(state, engine, target, kind, n=None, effect_id=EFFECT):
    state.feed(parse_line(_stack_line(target, kind, effect_id, n)), engine)
    return state.counters["claim"]


class TestEffectStackCounter:
    def test_apply_then_modify_then_remove(self):
        state, engine = _state()
        assert _feed(state, engine, "Ana", "apply") == 1
        assert _feed(state, engine, "Ana", "modify", n=2) == 2
        assert _feed(state, engine, "Ana", "modify", n=3) == 3
        assert _feed(state, engine, "Ana", "remove") == 0

    def test_stacks_going_down_are_followed(self):
        state, engine = _state()
        _feed(state, engine, "Ana", "modify", n=4)
        assert _feed(state, engine, "Ana", "modify", n=2) == 2

    def test_max_across_targets(self):
        state, engine = _state("max")
        _feed(state, engine, "Ana", "modify", n=2)
        assert _feed(state, engine, "Bob", "modify", n=5) == 5
        assert _feed(state, engine, "Bob", "remove") == 2

    def test_sum_across_targets(self):
        state, engine = _state("sum")
        _feed(state, engine, "Ana", "modify", n=2)
        assert _feed(state, engine, "Bob", "modify", n=5) == 7

    def test_a_refresh_does_not_knock_a_higher_stack_back_to_one(self):
        state, engine = _state()
        _feed(state, engine, "Ana", "modify", n=3)
        assert _feed(state, engine, "Ana", "apply") == 3

    def test_other_effects_do_not_touch_the_counter(self):
        state, engine = _state()
        _feed(state, engine, "Ana", "modify", n=2)
        assert _feed(state, engine, "Ana", "modify", n=9, effect_id=OTHER_EFFECT) == 2

    def test_unrelated_events_do_not_inflate_it(self):
        state, engine = _state()
        _feed(state, engine, "Ana", "modify", n=2)
        for _ in range(5):
            state.feed(parse_line(_line(BOSS, "=", "Slam {1}",
                                        "Event {836045448945472}: AbilityActivate {836045448945479}")), engine)
        assert state.counters["claim"] == 2

    def test_counter_changes_fires_only_when_the_value_moves(self):
        state, engine = _state()
        state.feed(parse_line(_stack_line("Ana", "modify", n=2)), engine)
        assert "claim" in state._changed_counter_ids
        state.feed(parse_line(_stack_line("Ana", "modify", n=2)), engine)
        assert "claim" not in state._changed_counter_ids

    def test_reset_clears_the_tracked_stacks_not_just_the_number(self):
        state, engine = _state(reset_on=Condition(type="combat_end"))
        _feed(state, engine, "Ana", "modify", n=4)
        state.feed(parse_line(_line("@Ana#1|(0,0,0,0)|(1/1)", "=", "{1}",
                                    "Event {836045448945472}: ExitCombat {836045448945490}")), engine)
        assert state.counters["claim"] == 0
        # Had Ana's 4 survived the reset, this apply would show 4, not 1.
        assert _feed(state, engine, "Ana", "apply") == 1

    def test_a_new_pull_starts_from_zero(self):
        state, engine = _state()
        _feed(state, engine, "Ana", "modify", n=4)
        state.reset()
        assert state._stacks == {}


# ------------------------------------------------------------------- loading
def _def(**counter):
    return {"id": "x", "name": "X", "boss_names": ["X"], "phases": [{"id": "main", "name": "Main"}],
            "counters": [{"id": "c", "name": "C", **counter}], "timers": []}


class TestLoading:
    def test_stack_counter_round_trips(self):
        d = _definition_from_dict(_def(track_effect_stacks={"effect_ids": [EFFECT], "aggregation": "max"}))
        spec = d.counters[0].track_effect_stacks
        assert spec.effect_ids == [str(EFFECT)] and spec.aggregation == "max"

    @pytest.mark.parametrize("bad", [
        {"effect_ids": [EFFECT], "aggregation": "avg"},
        {"effect_ids": [EFFECT], "target": "local_player"},
        {"effect_ids": []},
    ])
    def test_unsupported_stack_specs_are_rejected_not_ignored(self, bad):
        with pytest.raises(ValueError):
            _definition_from_dict(_def(track_effect_stacks=bad))

    def test_unknown_mitigation_word_is_rejected(self):
        data = _def()
        data["timers"] = [{"id": "t", "label": "T", "duration_seconds": 5, "trigger": {
            "type": "damage_taken", "ability_ids": ["1"], "any_source": True, "mitigation": ["bogus"]}}]
        with pytest.raises(ValueError):
            _definition_from_dict(data)

    def test_new_condition_fields_round_trip(self):
        data = _def()
        data["timers"] = [{"id": "t", "label": "T", "duration_seconds": 5, "trigger": {
            "type": "effect_applied", "effect_ids": [EFFECT], "any_source": True,
            "target_npc_ids": [4922389003501568]}}]
        trig = _definition_from_dict(data).timers[0].trigger
        assert trig.effect_ids == [str(EFFECT)] and trig.target_npc_ids == ["4922389003501568"]
        assert trig.any_source is True

    def test_retrigger_defaults_to_the_legacy_stacking_behaviour(self):
        data = _def()
        data["timers"] = [{"id": "t", "label": "T", "duration_seconds": 5, "trigger": {"type": "combat_start"}}]
        assert _definition_from_dict(data).timers[0].retrigger == "stack"

    def test_unknown_retrigger_mode_is_rejected(self):
        data = _def()
        data["timers"] = [{"id": "t", "label": "T", "duration_seconds": 5, "retrigger": "sometimes",
                           "trigger": {"type": "combat_start"}}]
        with pytest.raises(ValueError):
            _definition_from_dict(data)

    def test_no_pre_existing_definition_changed_its_retrigger_behaviour(self):
        root = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"
        opted_in = sorted(p.name for p in root.glob("*.json")
                          if '"retrigger"' in p.read_text(encoding="utf-8"))
        # The rest are Children of Nul and Uprising bosses, whose timers were written with it.
        assert opted_in == sorted([
            "force_experiment_v_0r.json", "kenox_oro.json",
            "engine_antechamber.json", "vunsilla_akossa.json",
            "captain_dakarus_garnik.json", "commander_tassar.json", "elarea_aldraste.json",
            "forgemaster_droub.json", "kt_55_and_pr_98.json", "lord_anril_and_major_korven.json",
            "major_nayva_isoder.json", "primal_gargantuan.json", "refactored_battle_droid.json",
            "scout_captain_sterla.json"])

