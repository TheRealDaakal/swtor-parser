"""
Uprisings: all 10, 34 bosses, recognised by NPC id.

Boss names and NPC ids come from BARAS's uprising files (v2026.12.22); they are
facts about the game, carried here without BARAS's timers. Checked against
real December 2026 runs: 52 pulls that were unrecognised trash became named
Uprising bosses (33 kills), all inside Uprising areas, and no existing boss
pull changed.
"""
import glob
import json
from collections import defaultdict
from pathlib import Path

from analysis.corpus import load_definitions, replay_pulls, BUNDLED_BOSS_DIR
from conftest import log_line

UPRISING_IDS = [
    "jor_oneshot_mesok", "kt_55_and_pr_98", "takkan_russco", "elarea_aldraste",          # Crimson Fang
    "chief_engineer_penzaren", "skurr_and_velloc", "jedi_master_adelade",
    "the_caller_in_the_dark",                                                          # Destroyer of Worlds
    "beta_cthon", "lieutenant_raena", "alpha_cthon", "commander_kallin",                # Divided We Fall
    "jai_quallo", "crack_shot_aggy", "viper_walker", "bel_nerodia_and_g9_rx",
    "rakesh_the_foul",                                                                 # Done and Dusted
    "refactored_battle_droid", "forgemaster_droub",                                    # Firefrost
    "lord_anril_and_major_korven",                                                     # Fractured
    "lord_wrad", "t4_9k_excavator", "lord_zanisk_and_lord_adacin",                      # Inferno
    "scout_captain_sterla", "skytrooper_ambush", "commander_tassar",
    "primal_gargantuan",                                                               # Landing Party
    "lieutenant_jom_shomo", "captain_dakarus_garnik", "major_nayva_isoder",
    "general_amos_rike",                                                               # Trench Runner
    "marlon_fenn", "icarr_and_nyris_ko", "alirra_semhess",                              # Trial and Error
]

DROUB = "Forgemaster Droub {3943892374257664}:14714000305547"
WALKER = "Autonomous Walker JS-MW1 {3943888079290368}:14714000305447"


def _ts(s: float) -> str:
    return f"16:{int(s) // 60:02d}:{s % 60:06.3f}"


def test_all_34_uprising_bosses_load():
    defs = load_definitions(BUNDLED_BOSS_DIR)
    missing = [i for i in UPRISING_IDS if i not in defs]
    assert missing == []
    for i in UPRISING_IDS:
        assert defs[i].boss_npc_ids and defs[i].kill_names() and defs[i].phases


def test_no_npc_id_belongs_to_two_definitions():
    """Recognition goes by NPC id; an id in two files would make the second
    boss unreachable."""
    owners = defaultdict(list)
    for f in glob.glob(str(Path(BUNDLED_BOSS_DIR) / "*.json")):
        d = json.loads(Path(f).read_text(encoding="utf-8"))
        for i in d.get("boss_npc_ids", []):
            owners[str(i)].append(d["id"])
    assert {k: v for k, v in owners.items() if len(v) > 1} == {}


def _fight(t0, target, die=False, hp="5945156/5945156"):
    lines = [log_line(_ts(t0), "@P0#0", effect_type="Event", effect_name="EnterCombat {1}")]
    lines += [log_line(_ts(t0 + 1 + i), f"@P{i % 4}#{i % 4}", target=target, ability="Strike",
                       effect_name="Damage {2}", amount="1000", target_hp=hp) for i in range(8)]
    if die:
        lines.append(log_line(_ts(t0 + 10), "@P0#0", target=target, effect_type="Event",
                              effect_name="Death {1}", target_hp="0/" + hp.split("/")[1]))
    lines.append(log_line(_ts(t0 + 11), "@P0#0", effect_type="Event", effect_name="ExitCombat {1}"))
    return lines


def test_droub_dying_is_the_kill_even_after_the_walker_phase_ended_a_pull(tmp_path):
    """Seen on a real run: the walker dies, combat drops for 2 s, then Droub is
    fought and dies. The walker can't be required in the same pull as Droub."""
    log = (_fight(0, WALKER, die=True, hp="3920928/3920928")
           + _fight(60, DROUB, die=True))
    p = tmp_path / "combat_2026-12-21_15_29_11_1.txt"
    p.write_text("\n".join(log) + "\n", encoding="cp1252")
    pulls = replay_pulls(str(p), load_definitions(BUNDLED_BOSS_DIR))
    assert [(r["boss_id"], r["outcome"]) for r in pulls][-1] == ("forgemaster_droub", "kill")


def test_an_uprising_boss_is_recognised_by_its_npc_id(tmp_path):
    p = tmp_path / "combat_2026-12-14_15_01_21_1.txt"
    p.write_text("\n".join(_fight(0, "Primal Gargantuan {3973205526052864}:77", die=True)) + "\n",
                 encoding="cp1252")
    defs = load_definitions(BUNDLED_BOSS_DIR)
    assert "3973205526052864" in defs["primal_gargantuan"].boss_npc_ids
    assert [(r["boss_id"], r["outcome"]) for r in replay_pulls(str(p), defs)] == [("primal_gargantuan", "kill")]
