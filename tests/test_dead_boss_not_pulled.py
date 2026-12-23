"""
A boss's body is not the boss being pulled again.

Found on a Dread Fortress 8-player Veteran log: after Gate Commander Draxus
and Grob'thok died, the group fought the adds beside their bodies. Players
targeted the bodies (0/22.5M) and Draxus's lingering poison kept ticking in
his name, so each became a 6-15 s "reset" of a boss already dead -- a fake
attempt in Deep Dive. A boss at 0 health no longer recognises a pull.
"""
from analysis.corpus import replay_pulls
from boss_definitions import _definition_from_dict
from conftest import log_line
from log_parser import parse_line

BOSS_ID = "3303392491339776"
BOSS = f"Gate Commander Draxus {{{BOSS_ID}}}:1"
FULL = "22504952/22504952"
DEAD = "0/22504952"


def _defs(with_ids=True):
    d = {"id": "draxus", "name": "Gate Commander Draxus", "boss_names": ["Gate Commander Draxus"],
         "phases": [{"id": "p1", "name": "Phase 1"}]}
    if with_ids:
        d["boss_npc_ids"] = [BOSS_ID]
    return _definition_from_dict(d)


def _ts(s: float) -> str:
    return f"00:{int(s) // 60:02d}:{s % 60:06.3f}"


def _trash_beside_the_body(t0):
    """The group fights an add next to the dead boss: targets the body, and
    the body's poison ticks on a player."""
    return [
        log_line(_ts(t0), "@P0#0", effect_type="Event", effect_name="EnterCombat {1}"),
        log_line(_ts(t0 + 0.5), "@P1#1", target=BOSS, effect_type="Event",
                 effect_name="TargetSet {1}", target_hp=DEAD),
        log_line(_ts(t0 + 1), BOSS, target="@P2#2", ability="Poisoned (Any)",
                 effect_name="Damage {2}", amount="3000", source_hp=DEAD),
    ] + [log_line(_ts(t0 + 2 + i), f"@P{i % 4}#{i % 4}", target="Enthralled Subteroth {77}:9",
                  ability="Strike", effect_name="Damage {2}", amount="1000") for i in range(8)] + [
        log_line(_ts(t0 + 11), "@P0#0", effect_type="Event", effect_name="ExitCombat {1}"),
    ]


class TestRecognition:
    def test_the_living_boss_is_recognised_as_source_or_target(self):
        for line in (log_line("00:00:01.000", "@P0#0", target=BOSS, ability="Strike",
                              effect_name="Damage {2}", amount="1", target_hp=FULL),
                     log_line("00:00:01.000", BOSS, target="@P0#0", ability="Smash",
                              effect_name="Damage {2}", amount="1", source_hp=FULL)):
            for with_ids in (True, False):
                assert _defs(with_ids).matches_event(parse_line(line))

    def test_its_body_is_not_as_target(self):
        line = log_line("00:00:01.000", "@P0#0", target=BOSS, effect_type="Event",
                        effect_name="TargetSet {1}", target_hp=DEAD)
        for with_ids in (True, False):
            assert not _defs(with_ids).matches_event(parse_line(line))

    def test_nor_as_the_source_of_a_lingering_poison(self):
        line = log_line("00:00:01.000", BOSS, target="@P0#0", ability="Poisoned (Any)",
                        effect_name="Damage {2}", amount="3000", source_hp=DEAD)
        for with_ids in (True, False):
            assert not _defs(with_ids).matches_event(parse_line(line))

    def test_the_parser_keeps_the_sources_health(self):
        e = parse_line(log_line("00:00:01.000", BOSS, target="@P0#0", ability="Smash",
                                effect_name="Damage {2}", amount="1", source_hp="1250/5000"))
        assert (e.source_hp_current, e.source_hp_max) == (1250, 5000)


class TestReplay:
    def test_trash_beside_a_dead_boss_is_not_a_reset_of_it(self, tmp_path):
        p = tmp_path / "combat_2024-08-08_22_42_05_1.txt"
        p.write_text("\n".join(_trash_beside_the_body(0)) + "\n", encoding="cp1252")
        pulls = replay_pulls(str(p), {"draxus": _defs()})
        assert [(r["boss_id"], r["outcome"]) for r in pulls] == [(None, "unknown")]
