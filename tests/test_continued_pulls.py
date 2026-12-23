"""
A pull that picks up a boss at the health the last pull left it on is the
same fight.

Found in a real log (The Enigma, 8-player Story): combat dropped mid-fight
with Vunsilla Akossa at 61.7%, four players dead, and the group finished her
on the same spawn 81 s later. Replay split that into a "wipe" and a 232 s
"kill" -- a fake fast kill -- and, earlier the same night, a "reset" at 80.4%
plus the "wipe" that carried on from exactly 80.4%. A real wipe or reset puts
the boss back to full, so only a boss still below full, on the same spawn, at
the same health, joins two pulls.
"""
from analysis.corpus import replay_pulls
from boss_definitions import _definition_from_dict
from conftest import log_line

BOSS = "Gate Warden {900}:1"
RESPAWNED = "Gate Warden {900}:2"
FULL = 1_000_000


def _defs():
    return {"warden": _definition_from_dict({
        "id": "warden", "name": "Gate Warden", "boss_names": ["Gate Warden"],
        "phases": [{"id": "p1", "name": "Phase 1"}]})}


def _ts(s: float) -> str:
    return f"00:{int(s) // 60:02d}:{s % 60:06.3f}"


def _pull(t0, hp_from, hp_to, boss=BOSS, dead=0, boss_dies=False):
    """Four players fight the boss from hp_from to hp_to (fractions); `dead`
    of them die; then combat ends."""
    players = [f"@P{i}#{i}" for i in range(4)]
    lines = [log_line(_ts(t0), players[0], effect_type="Event", effect_name="EnterCombat {1}")]
    for i in range(10):
        hp = hp_from + (hp_to - hp_from) * i / 9     # starts at hp_from, ends at hp_to
        lines.append(log_line(_ts(t0 + 1 + i), players[i % 4], target=boss, ability="Strike",
                              effect_name="Damage {2}", amount="1000",
                              target_hp=f"{round(hp * FULL)}/{FULL}"))
    for i in range(dead):
        lines.append(log_line(_ts(t0 + 12 + i), boss, target=players[i], ability="Crush",
                              effect_name="Damage {2}", amount="9999"))
        lines.append(log_line(_ts(t0 + 12 + i), boss, target=players[i], ability="Crush",
                              effect_type="Event", effect_name="Death"))
    if boss_dies:
        lines.append(log_line(_ts(t0 + 17), players[0], target=boss, ability="Strike",
                              effect_type="Event", effect_name="Death", target_hp=f"0/{FULL}"))
    lines.append(log_line(_ts(t0 + 18), players[0], effect_type="Event", effect_name="ExitCombat {1}"))
    return lines


def _run(tmp_path, *chunks):
    p = tmp_path / "combat_2026-12-21_02_49_01_1.txt"
    p.write_text("\n".join(line for c in chunks for line in c) + "\n", encoding="cp1252")
    return [(r["outcome"], r["encounter"].start_line) for r in replay_pulls(str(p), _defs())]


class TestJoined:
    def test_a_wipe_the_group_then_finishes_is_one_kill(self, tmp_path):
        """The Vunsilla case: half the group dead, combat drops at 62%, the
        next pull starts on the same spawn at 62% and kills it."""
        got = _run(tmp_path, _pull(0, 1.0, 0.62, dead=2), _pull(100, 0.62, 0.0, boss_dies=True))
        assert got == [("kill", 1)]

    def test_a_reset_carried_on_into_a_wipe_is_one_wipe(self, tmp_path):
        got = _run(tmp_path, _pull(0, 1.0, 0.80), _pull(100, 0.80, 0.50, dead=4))
        assert got == [("wipe", 1)]

    def test_healing_between_the_halves_does_not_break_the_join(self, tmp_path):
        """In the real log 20 lines of healing sat between the halves and
        formed a pull of their own, too small to count."""
        heal = [log_line(_ts(60 + i), "@P1#1", target="@P0#0", ability="Mend",
                         effect_name="Heal {3}", amount="500") for i in range(3)]
        got = _run(tmp_path, _pull(0, 1.0, 0.62, dead=2), heal, _pull(100, 0.62, 0.0, boss_dies=True))
        assert got == [("kill", 1)]

    def test_the_joined_fight_keeps_every_line(self, tmp_path):
        p = tmp_path / "combat_2026-12-21_02_49_01_1.txt"
        lines = _pull(0, 1.0, 0.62, dead=2) + _pull(100, 0.62, 0.0, boss_dies=True)
        p.write_text("\n".join(lines) + "\n", encoding="cp1252")
        (pull,) = replay_pulls(str(p), _defs())
        assert (pull["encounter"].start_line, pull["encounter"].end_line) == (1, len(lines))


class TestKeptApart:
    def test_a_boss_back_at_full_is_a_new_pull(self, tmp_path):
        got = _run(tmp_path, _pull(0, 1.0, 0.62, dead=4), _pull(100, 1.0, 0.0, boss_dies=True))
        assert [o for o, _ in got] == ["wipe", "kill"]

    def test_a_respawned_boss_at_the_same_health_is_a_new_pull(self, tmp_path):
        got = _run(tmp_path, _pull(0, 1.0, 0.62, dead=4),
                   _pull(100, 0.62, 0.0, boss=RESPAWNED, boss_dies=True))
        assert [o for o, _ in got] == ["wipe", "kill"]

    def test_different_health_is_a_new_pull(self, tmp_path):
        got = _run(tmp_path, _pull(0, 1.0, 0.62, dead=4), _pull(100, 0.70, 0.0, boss_dies=True))
        assert [o for o, _ in got] == ["wipe", "kill"]

    def test_a_kill_is_never_carried_on(self, tmp_path):
        got = _run(tmp_path, _pull(0, 1.0, 0.0, boss_dies=True), _pull(100, 0.0, 0.0))
        assert got[0] == ("kill", 1) and len(got) == 2

    def test_looting_a_corpse_at_zero_is_not_the_fight_carrying_on(self, tmp_path):
        """Seen on Thrasher: the body sits at 0/1.7M while the group loots
        it, and those lines must not stretch the pull they follow."""
        loot = [log_line(_ts(40 + i), "@P1#1", target=BOSS, ability="Slicing",
                         effect_name="Damage {2}", amount="1", target_hp=f"0/{FULL}") for i in range(8)]
        fight = _pull(0, 1.0, 0.0, dead=4)
        got = _run(tmp_path, fight, loot)
        assert got[0][0] == "wipe" and len(got[0]) == 2
        p = tmp_path / "combat_2026-12-21_02_49_01_1.txt"
        (first, *_) = replay_pulls(str(p), _defs())
        assert first["encounter"].end_line == len(fight)

    def test_a_trash_pull_in_between_keeps_the_order(self, tmp_path):
        trash = _pull(60, 1.0, 0.0, boss="Droid {901}:5", boss_dies=True)
        got = _run(tmp_path, _pull(0, 1.0, 0.62, dead=4), trash, _pull(100, 1.0, 0.5, dead=4))
        assert [o for o, _ in got] == ["wipe", "unknown", "wipe"]
        assert [s for _, s in got] == sorted(s for _, s in got)
