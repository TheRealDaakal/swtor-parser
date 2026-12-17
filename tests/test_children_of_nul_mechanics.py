"""Regression tests for Children of Nul effect-ID mechanics and area disambiguation."""
from boss_definitions import (
    BossCounter, BossDefinition, BossPhase, Condition, EvalContext,
    _definition_from_dict, match_boss,
)
from boss_intelligence import BossEncounterState
from log_parser import CombatEvent, parse_line

AREA_ID = "945872057669684"
KENox_ID = "4922389003501568"


def _ctx(event, area_id=AREA_ID):
    return EvalContext(
        event=event, boss_names=["Kenox Oro"], local_player_name="Player",
        counters={}, seen_entities=set(), recently_expired_timer_ids=[],
        recently_ended_phase_ids=[], fired_hp_thresholds=set(),
        recently_entered_phase_ids=[], active_phase_id="main", area_id=area_id,
    )


def test_effect_id_and_stack_count_are_parsed():
    raw = (
        "[00:00:00.000] [@Player#1|(0,0,0,0)|(100/100)] [=] "
        "[Some Ability {11}] [ApplyEffect {22}: Radiance Claim {4968658686181674}] "
        "(3 stacks {33})"
    )
    event = parse_line(raw)
    assert event.effect_id == "4968658686181674"
    assert event.effect_stack_count == 3


def test_area_entered_captures_area_id_and_difficulty():
    raw = (
        "[00:00:00.000] [@Player#1|(0,0,0,0)|(100/100)] [] [] "
        "[AreaEntered {1}: Children of Nul {945872057669684} 8 Player Veteran {2}]"
    )
    event = parse_line(raw)
    assert event.is_area_entered
    assert event.effect_id == AREA_ID
    assert event.difficulty == "veteran"
    assert event.group_size == 8


def test_effect_condition_matches_numeric_id():
    raw = (
        "[00:00:00.000] [@Player#1|(0,0,0,0)|(100/100)] [=] "
        "[Some Ability {11}] [ApplyEffect {22}: Unfamiliar Name {777}]"
    )
    event = parse_line(raw)
    assert Condition(type="effect_applied", effect_ids=["777"]).matches(_ctx(event))
    assert not Condition(type="effect_applied", effect_ids=["778"]).matches(_ctx(event))


def test_damage_taken_separates_normal_and_avoided_hits():
    normal = parse_line(
        "[00:00:00.000] [Boss {1}:2|(0,0,0,0)|(100/100)] "
        "[@Player#1|(0,0,0,0)|(100/100)] [Crush {5007098643480576}] "
        "[ApplyEffect {3}: Damage {4}] (500 kinetic {5})"
    )
    avoided = parse_line(
        "[00:00:01.000] [Boss {1}:2|(0,0,0,0)|(100/100)] "
        "[@Player#1|(0,0,0,0)|(100/100)] [Crush {5007098643480576}] "
        "[ApplyEffect {3}: Damage {4}] (0 -dodge {5})"
    )
    regular = Condition(type="damage_taken", ability_ids=["5007098643480576"], source_any=True)
    dodge = Condition(
        type="damage_taken", ability_ids=["5007098643480576"],
        source_any=True, mitigation=["dodge"],
    )
    assert regular.matches(_ctx(normal))
    assert not regular.matches(_ctx(avoided))
    assert dodge.matches(_ctx(avoided))


def test_area_scoped_definition_wins_npc_id_collision():
    phase = [BossPhase(id="main", name="Main")]
    legacy = BossDefinition(
        id="legacy", name="Nul Acolyte", boss_names=["Nul Acolyte"],
        phases=phase, boss_npc_ids=[KENox_ID],
    )
    current = BossDefinition(
        id="kenox_oro", name="Kenox Oro", boss_names=["Kenox Oro"],
        phases=phase, boss_npc_ids=[KENox_ID], area_id=AREA_ID,
    )
    event = CombatEvent(
        raw="", timestamp="00:00:00.000", source="Kenox Oro", target="Player",
        ability="Slam", effect_type="ApplyEffect", effect_name="Damage",
        source_npc_id=KENox_ID,
    )
    assert match_boss({"legacy": legacy, "kenox_oro": current}, event, _ctx(event)) is current


def test_effect_stack_counter_tracks_max_and_removal():
    definition = BossDefinition(
        id="kenox_oro", name="Kenox Oro", boss_names=["Kenox Oro"],
        boss_npc_ids=[KENox_ID], phases=[BossPhase(id="main", name="Main")],
        counters=[BossCounter(
            id="radiance", name="Radiance stacks",
            track_effect_ids=["4968658686181674"],
            track_effect_aggregation="max",
        )],
    )
    state = BossEncounterState({"kenox_oro": definition})
    state.feed(CombatEvent(
        raw="", timestamp="00:00:00.000", source="Kenox Oro", target="Player",
        ability="Claim", effect_type="ApplyEffect", effect_name="Radiance",
        effect_id="4968658686181674", effect_stack_count=3,
        source_npc_id=KENox_ID,
    ))
    assert state.counters["radiance"] == 3
    state.feed(CombatEvent(
        raw="", timestamp="00:00:01.000", source="Kenox Oro", target="Player",
        ability="Claim", effect_type="RemoveEffect", effect_name="Radiance",
        effect_id="4968658686181674", is_effect_removed=True,
        source_npc_id=KENox_ID,
    ))
    assert state.counters["radiance"] == 0


def test_definition_loader_accepts_new_mechanic_fields():
    definition = _definition_from_dict({
        "id": "test", "name": "Test", "boss_names": ["Boss"],
        "boss_npc_ids": ["1"], "area_id": AREA_ID,
        "phases": [{"id": "main", "name": "Main"}],
        "counters": [{"id": "stacks", "name": "Stacks",
                      "track_effect_ids": ["9"], "track_effect_aggregation": "max"}],
        "timers": [{"id": "crush", "label": "Crush", "duration_seconds": 18.5,
                    "trigger": {"type": "damage_taken", "ability_ids": ["8"],
                                "source_any": True, "mitigation": ["dodge"]}}],
    })
    assert definition.area_id == AREA_ID
    assert definition.counters[0].track_effect_ids == ["9"]
    assert definition.timers[0].trigger.type == "damage_taken"
