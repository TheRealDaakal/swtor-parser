"""
Defensives for the six advanced classes that used to have none tracked:
Sage, Sorcerer, Sniper, Gunslinger, Operative and Scoundrel.

Raised on Reddit: with about a quarter of players' classes uncovered, the
"was a defensive available?" part of the wipe review only ever spoke about
the other classes. Every name below was found being cast by players of that
class in the real log corpus, and every cooldown was checked against how
soon those players actually reused it (see cooldowns.py).
"""
import pytest

from analysis.loadouts import Loadouts, scan_file
from analysis.review import build_review
from conftest import log_line
from cooldowns import DEFENSIVE_COOLDOWNS, register_defensive_cooldowns
from log_parser import parse_line
from timers import TimerEngine

BY_LABEL = {d.label: d for d in DEFENSIVE_COOLDOWNS}

EXPECTED = {
    # label: (cooldown, buff, classes that cast it)
    "Force Barrier": (180.0, 8.0, ("Sage", "Sorcerer")),
    "Force Mend": (45.0, 0.0, ("Sage",)),
    "Unnatural Preservation": (45.0, 0.0, ("Sorcerer",)),
    "Ballistic Shield": (180.0, 20.0, ("Sniper",)),
    "Scrambling Field": (180.0, 20.0, ("Gunslinger",)),
    "Entrench": (60.0, 20.0, ("Sniper",)),
    "Hunker Down": (60.0, 20.0, ("Gunslinger",)),
    "Shield Probe": (30.0, 10.0, ("Sniper", "Operative")),
    "Defense Screen": (30.0, 10.0, ("Gunslinger", "Scoundrel")),
    "Evasion": (60.0, 6.0, ("Operative",)),
    "Dodge": (60.0, 6.0, ("Scoundrel",)),
}


@pytest.mark.parametrize("label", sorted(EXPECTED))
def test_each_defensive_is_defined_with_its_measured_timings(label):
    cd, buff, _ = EXPECTED[label]
    assert label in BY_LABEL, f"{label} is not tracked"
    assert (BY_LABEL[label].cooldown_seconds, BY_LABEL[label].buff_seconds) == (cd, buff)


@pytest.mark.parametrize("cls", ["Sage", "Sorcerer", "Sniper", "Gunslinger", "Operative", "Scoundrel"])
def test_every_one_of_the_six_classes_has_a_defensive(cls):
    assert any(cls in classes and label in BY_LABEL for label, (_, _, classes) in EXPECTED.items())


def test_the_old_fifteen_are_unchanged():
    old = {"Adrenaline Rush", "Battle Readiness", "Deflection", "Energy Shield", "Enraged Defense",
           "Focused Defense", "Force Shroud", "Invincible", "Kolto Overload", "Overcharge Saber",
           "Power Yield", "Reactive Shield", "Resilience", "Saber Ward", "Warding Call"}
    assert old <= set(BY_LABEL)
    assert BY_LABEL["Deflection"].cooldown_seconds == 120.0


def _cast(ts, player, ability):
    return parse_line(log_line(ts, f"@{player}#1", ability=f"{ability} {{5}}",
                               effect_type="Event", effect_name="AbilityActivate {836045448945479}"), line_number=1)


def _heal(ts, player, ability):
    return parse_line(log_line(ts, f"@{player}#1", target=f"@{player}#1", ability=f"{ability} {{5}}",
                               effect_name="Heal {2}", amount="5000"), line_number=2)


class TestLiveTimers:
    def test_an_instant_self_heal_starts_its_cooldown_on_the_cast(self, sim_clock):
        """Force Mend applies no buff, so a timer waiting for one never started."""
        engine = TimerEngine()
        register_defensive_cooldowns(engine)
        sim_clock(0.0)
        engine.feed(_cast("00:00:00.000", "Sage", "Force Mend"), local_player_name="Sage")
        rows = {r[0]: r for r in engine.snapshot("cooldown")}
        assert "Force Mend (cooldown)" in rows
        assert rows["Force Mend (cooldown)"][2] == 45.0
        assert "Force Mend" not in rows, "an instant heal has no buff to show"

    def test_its_heal_does_not_restart_the_cooldown(self, sim_clock):
        engine = TimerEngine()
        register_defensive_cooldowns(engine)
        sim_clock(0.0)
        engine.feed(_cast("00:00:00.000", "Sage", "Force Mend"), local_player_name="Sage")
        sim_clock(3.0)
        engine.feed(_heal("00:00:03.000", "Sage", "Force Mend"), local_player_name="Sage")
        row = [r for r in engine.snapshot("cooldown") if r[0] == "Force Mend (cooldown)"]
        assert len(row) == 1 and row[0][1] == pytest.approx(42.0, abs=0.01)

    def test_a_teammates_cast_does_not_start_yours(self, sim_clock):
        engine = TimerEngine()
        register_defensive_cooldowns(engine)
        sim_clock(0.0)
        engine.feed(_cast("00:00:00.000", "Other", "Force Mend"), local_player_name="Sage")
        assert engine.snapshot("cooldown") == []


CLASS_LINE = ("[{ts}] [@{p}#1|(0,0,0,0)|(1/400000)] [] [] "
              "[DisciplineChanged {{836045448953665}}: {ac} {{161}}/{disc} {{203}}]")
CAST_LINE = ("[{ts}] [@{p}#1|(0,0,0,0)|(400000/400000)] [=] [{ab} {{5}}] "
             "[Event {{836045448945472}}: AbilityActivate {{836045448945479}}]")


def test_the_corpus_scan_records_the_new_defensives(tmp_path):
    p = tmp_path / "combat_x.txt"
    p.write_text("\n".join([
        CLASS_LINE.format(ts="10:00:00.000", p="Ana", ac="Operative", disc="Medicine"),
        CAST_LINE.format(ts="10:00:05.000", p="Ana", ab="Evasion"),
        CAST_LINE.format(ts="10:00:09.000", p="Ana", ab="Shield Probe"),
    ]) + "\n", encoding="cp1252")
    assert [c[2] for c in scan_file(str(p))["casts"]["Ana"]] == ["Evasion", "Shield Probe"]


def test_a_class_that_casts_them_now_counts_as_tracked():
    files = {f"f{i}": {"disc": {f"S{i}": [[1, "Sorcerer", "Madness"]]},
                       "casts": {f"S{i}": [[5, 100.0, "Force Barrier"]] if i % 2 else []}, "key": "k"}
             for i in range(12)}
    assert Loadouts(files).tracked("Sorcerer") is True


def _review_with(tracked, **kw):
    tools = {"class": {"advanced_class": "Assassin", "discipline": "Darkness"}, "tracked": tracked,
             "available_at_last_window": [], "available_unused": [], "burned": [], "used_in_lookback": []}
    tools.update(kw)
    d = {"victim": "Ana", "t": 100.0, "class": "attrition", "consequence": "first",
         "verdict": {"kind": "late", "confidence": "high", "last_viable_secs_before_death": 1.0},
         "evidence": {"dominant_ability": "Slam", "killing_blow": "Slam", "killing_blow_is_misleading": False,
                      "top_abilities": [{"ability": "Slam", "total": 1000, "share": 0.8}]},
         "tools": tools}
    rep = {"outcome": "wipe", "roster_size": 8, "pull_seconds": 200.0, "collapse_at": None, "deaths": [d],
           "summary": {"first_death": {"victim": "Ana", "t": 100.0}}}
    return " ".join(build_review(rep)["decisive"][0]["tools"]["lines"])


class TestTooFewPlayersIsNotUntracked:
    """A class seen too rarely to judge used to read "aren't tracked yet",
    which is false for a class like Assassin that has tracked defensives."""

    def test_says_there_is_not_enough_data(self):
        text = _review_with(None)
        assert "aren't tracked" not in text
        assert "Not enough Assassin players in your log folder" in text

    def test_still_reports_what_was_seen_this_pull(self):
        text = _review_with(None, burned=["Deflection"])
        assert "Already used: Deflection." in text

    def test_a_truly_untracked_class_still_says_so(self):
        assert "aren't tracked for Assassin" in _review_with(False)
