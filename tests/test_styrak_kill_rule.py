"""
Styrak's name is shared by entities that are not the boss.

Measured on the real corpus plus one new log: "Dread Master Styrak" is also
the name of dozens of 155-227k-HP clones (hundreds of logged deaths) and of a
0.9M-3.7M mid-fight form that dies once, a minute after the first dragon,
right before the raid wipes. Counting a kill by NAME alone scored 134 of 154
Styrak "kills" on a clone and 13 of the other 20 on the mid-fight form; 7 are
real (two dragon deaths, the final Styrak at the dragon's own 15.4M/22.5M HP
dying at the very end, nobody dying afterwards). These tests pin the explicit
id list that replaced it.

Entities are written the way the game logs them: `Name {npc type id}:instance`.
"""
import json
from pathlib import Path

from analysis.corpus import replay_pulls
from analysis.fight_summary import build_fight_summary
from analysis.survival import analyze_survival_events
from boss_definitions import _definition_from_dict, load_definitions
from conftest import log_line
from log_parser import parse_line

REAL_ID = "3152407211016192"          # 22.5M-HP final Styrak
OTHER_REAL_ID = "3066945951760384"    # 15.4M-HP final Styrak (another difficulty)
MIDFIGHT_ID = "3147154466013184"      # 0.9-3.7M mid-fight form: recognised, never the kill
CLONE_ID = "3141665497808896"         # 227k-HP clone: not in the definition at all
BUNDLED = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"

REAL = f"Dread Master Styrak {{{REAL_ID}}}:100"
OTHER_REAL = f"Dread Master Styrak {{{OTHER_REAL_ID}}}:101"
MIDFIGHT = f"Dread Master Styrak {{{MIDFIGHT_ID}}}:102"
CLONE = f"Dread Master Styrak {{{CLONE_ID}}}:200"


def _defs(requires_ids=True):
    d = {
        "id": "styrak", "name": "Dread Master Styrak",
        "boss_names": ["Kell Dragon", "Dread Master Styrak"],
        "boss_npc_ids": [REAL_ID, OTHER_REAL_ID, MIDFIGHT_ID],
        "phases": [{"id": "p1", "name": "Phase 1"}],
    }
    if requires_ids:
        d["kill_npc_ids"] = [REAL_ID, OTHER_REAL_ID]
    return {"styrak": _definition_from_dict(d)}


def _log(tmp_path, dead, players_die=0):
    """A pull in which each entity in `dead` dies, then `players_die` players."""
    lines = [
        log_line("00:00:00.000", "@Dps#1", effect_type="Event", effect_name="EnterCombat {1}"),
        log_line("00:00:01.000", REAL, ability="Intro", effect_name="AbilityActivate {1}"),
        log_line("00:00:07.000", "@Dps#1", target=REAL, ability="Smash", effect_name="Damage {2}", amount="1000"),
    ]
    for i, who in enumerate(dead):
        lines.append(log_line(f"00:00:{10 + i:02d}.000", "@Dps#1", target=who, ability="Smash",
                              effect_type="Event", effect_name="Death"))
    # The whole group dies: @Dps#1 (already in the pull) plus players_die - 1 more.
    victims = ["@Dps#1"] + [f"@P{i}#{i}" for i in range(1, players_die)]
    for i, who in enumerate(victims[:players_die]):
        lines.append(log_line(f"00:00:{14 + i:02d}.000", REAL, target=who, ability="Crush",
                              effect_name="Damage {2}", amount="9999"))
        lines.append(log_line(f"00:00:{20 + i:02d}.000", REAL, target=who, ability="Crush",
                              effect_type="Event", effect_name="Death"))
    p = tmp_path / "combat_2026-08-06_20_00_00_1.txt"
    p.write_text("\n".join(lines) + "\n", encoding="cp1252")
    return str(p), len(lines)


class TestKillRule:
    def test_a_boss_entity_dying_is_a_kill(self, tmp_path):
        path, _ = _log(tmp_path, [REAL])
        assert [p["outcome"] for p in replay_pulls(path, _defs())] == ["kill"]

    def test_the_final_boss_at_another_difficulty_is_also_a_kill(self, tmp_path):
        path, _ = _log(tmp_path, [OTHER_REAL])
        assert [p["outcome"] for p in replay_pulls(path, _defs())] == ["kill"]

    def test_the_midfight_form_dying_is_not_a_kill(self, tmp_path):
        """In the real corpus: first dragon dies, this form dies ~60s later,
        then the whole raid dies. It is in boss_npc_ids (so it still
        RECOGNISES the fight) but is not the final boss."""
        path, _ = _log(tmp_path, [MIDFIGHT])
        assert [p["outcome"] for p in replay_pulls(path, _defs())] == ["reset"]
        path, _ = _log(tmp_path, [MIDFIGHT], players_die=4)
        assert [p["outcome"] for p in replay_pulls(path, _defs())] == ["wipe"]

    def test_clones_dying_is_not_a_kill(self, tmp_path):
        path, _ = _log(tmp_path, [CLONE] * 5)
        assert [p["outcome"] for p in replay_pulls(path, _defs())] == ["reset"]

    def test_clones_dying_then_the_raid_dying_is_a_wipe_not_a_kill(self, tmp_path):
        """The real shape: Styrak-named clones die, then everyone dies."""
        path, _ = _log(tmp_path, [CLONE] * 3, players_die=4)
        assert [p["outcome"] for p in replay_pulls(path, _defs())] == ["wipe"]

    def test_a_clone_dying_first_does_not_stop_the_real_boss_counting(self, tmp_path):
        path, _ = _log(tmp_path, [CLONE, CLONE, REAL])
        assert [p["outcome"] for p in replay_pulls(path, _defs())] == ["kill"]

    def test_without_the_flag_the_old_name_rule_still_applies(self, tmp_path):
        """Opt-in: with no kill_npc_ids a definition keeps the name rule, so an
        incomplete id list can never stop kills registering."""
        path, _ = _log(tmp_path, [CLONE])
        assert [p["outcome"] for p in replay_pulls(path, _defs(requires_ids=False))] == ["kill"]

    def test_fight_summary_agrees_with_the_corpus(self, tmp_path):
        for dead, want in (([CLONE] * 3, "reset"), ([CLONE, REAL], "kill")):
            path, n = _log(tmp_path, dead)
            assert build_fight_summary(path, 1, n, _defs())["outcome"] == want

    def test_counts_toward_kill_directly(self):
        d = _defs()["styrak"]
        assert d.counts_toward_kill("Dread Master Styrak", REAL_ID)
        assert d.counts_toward_kill("Dread Master Styrak", OTHER_REAL_ID)
        assert not d.counts_toward_kill("Dread Master Styrak", CLONE_ID)
        assert not d.counts_toward_kill("Dread Master Styrak", MIDFIGHT_ID)
        assert not d.counts_toward_kill("Dread Master Styrak", None)
        assert not d.counts_toward_kill("Kell Dragon", REAL_ID)       # an add, by name
        assert not d.counts_toward_kill(None, REAL_ID)


class TestBundledDefinition:
    def test_styrak_lists_only_the_final_boss_ids(self):
        s = load_definitions(BUNDLED)["Styrak_k"]
        assert s.kill_npc_ids == [OTHER_REAL_ID, REAL_ID]
        # ...and every one of them still RECOGNISES the fight.
        assert set(s.kill_npc_ids) <= set(s.boss_npc_ids)
        assert MIDFIGHT_ID in s.boss_npc_ids and MIDFIGHT_ID not in s.kill_npc_ids
        assert CLONE_ID not in s.boss_npc_ids

    def test_it_is_set_for_no_other_bundled_definition(self):
        on = [k for k, d in load_definitions(BUNDLED).items() if d.kill_npc_ids]
        assert on == ["Styrak_k"]

    def test_the_list_defaults_empty(self):
        assert _definition_from_dict({"id": "x", "name": "X"}).kill_npc_ids == []


class TestSurvivalUsesTheSameRule:
    def _events(self):
        def ln(ts, src, tgt, effect, name, hp="1000000/1000000"):
            return (f"[{ts}] [{src}|(0,0,0,0)|(1/1)] [{tgt}|(0,0,0,0)|({hp})] [] "
                    f"[Event {{836045448945472}}: {name} {{836045448945493}}]")
        player = "@Ana#1"
        return [parse_line(l, line_number=i) for i, l in enumerate([
            ln("00:00:00.000", player, player, "x", "EnterCombat"),
            ln("00:00:20.000", player, CLONE, "x", "Death", "0/227000"),
            ln("00:00:40.000", player, REAL, "x", "Death", "0/22504952"),
            ln("00:00:50.000", player, player, "x", "Death", "0/400000"),
        ], 1)]

    def test_a_clone_death_is_not_the_kill(self):
        ev = self._events()
        # By name alone the first Styrak-named death is a candidate; with the
        # id list only the real entity counts, so the kill is at 40 s.
        r = analyze_survival_events(ev, "kill", ["Dread Master Styrak"], {REAL_ID})
        assert r["kill_at"] == 40.0
        # And a log with only the clone dying has no kill time at all.
        only_clone = [e for e in ev if e.target_npc_id != REAL_ID]
        assert analyze_survival_events(only_clone, "kill", ["Dread Master Styrak"], {REAL_ID})["kill_at"] is None
        assert analyze_survival_events(only_clone, "kill", ["Dread Master Styrak"])["kill_at"] == 20.0

    def test_the_json_flag_reaches_the_json_file_unchanged(self):
        data = json.loads((BUNDLED / "styrak_k.json").read_text(encoding="utf-8"))
        assert data["kill_npc_ids"] == [OTHER_REAL_ID, REAL_ID]
