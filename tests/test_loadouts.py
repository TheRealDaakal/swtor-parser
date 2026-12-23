"""
analysis/loadouts.py: which personal defensives a player owns, and the
evidence for each claim. Also the survival `tools` output built on it.

Class/spec facts the thresholds rest on were measured on the real corpus
(see the module docstring); these tests use synthetic logs and hand-built
scans so they run anywhere and never touch the user's real logs or data dir.
"""
import pytest

from analysis import loadouts
from analysis.loadouts import CLASS_MIN_INSTANCES, Loadouts, _class_at, scan_file
from analysis.survival import _tools, analyze_survival_events
from log_parser import parse_line

CLASS_LINE = ("[{ts}] [@{p}#1|(0,0,0,0)|(1/400000)] [] [] "
              "[DisciplineChanged {{836045448953665}}: {ac} {{161}}/{disc} {{203}}]")
CAST_LINE = ("[{ts}] [@{p}#1|(0,0,0,0)|(400000/400000)] [=] [{ab} {{5}}] "
             "[Event {{836045448945472}}: AbilityActivate {{836045448945479}}]")
NPC_CAST = ("[{ts}] [Boss {{4001}}:5|(0,0,0,0)|(1000/1000)] [=] [{ab} {{5}}] "
            "[Event {{836045448945472}}: AbilityActivate {{836045448945479}}]")


def write(tmp_path, name, lines):
    p = tmp_path / name
    p.write_text("\n".join(lines) + "\n", encoding="cp1252")
    return str(p)


def rec(player, cls, casts):
    """A per-file scan record: one player, one class, casts = [(line, tod, label)]."""
    return {"disc": {player: [[1, cls[0], cls[1]]]}, "casts": {player: [list(c) for c in casts]}, "key": "k"}


def corpus_of(n_with, n_without, cls, label):
    """n_with players of `cls` who cast `label`, n_without who never did."""
    files = {}
    for i in range(n_with):
        files[f"f{i}"] = rec(f"With{i}", cls, [(5, 100.0, label)])
    for i in range(n_without):
        files[f"g{i}"] = rec(f"Without{i}", cls, [])
    return Loadouts(files)


class TestScan:
    def test_records_class_changes_and_tracked_casts_with_line_numbers(self, tmp_path):
        path = write(tmp_path, "combat_x.txt", [
            CLASS_LINE.format(ts="10:00:00.000", p="Ana", ac="Assassin", disc="Darkness"),
            CAST_LINE.format(ts="10:00:05.250", p="Ana", ab="Deflection"),
            CAST_LINE.format(ts="10:00:06.000", p="Ana", ab="Some Other Ability"),
        ])
        r = scan_file(path)
        assert r["disc"] == {"Ana": [[1, "Assassin", "Darkness"]]}
        assert r["casts"] == {"Ana": [[2, 36005.25, "Deflection"]]}

    def test_npc_casts_are_ignored(self, tmp_path):
        path = write(tmp_path, "combat_x.txt", [NPC_CAST.format(ts="10:00:00.000", ab="Deflection")])
        assert scan_file(path)["casts"] == {}

    def test_a_variant_name_still_matches_the_defensive(self, tmp_path):
        path = write(tmp_path, "combat_x.txt", [CAST_LINE.format(ts="10:00:00.000", p="Ana", ab="Force Shroud")])
        assert scan_file(path)["casts"]["Ana"][0][2] == "Force Shroud"


class TestClassAt:
    R = [[10, "Assassin", "Darkness"], [500, "Shadow", "Infiltration"]]

    def test_the_latest_broadcast_at_or_before_the_line(self):
        assert _class_at(self.R, 10) == ("Assassin", "Darkness")
        assert _class_at(self.R, 499) == ("Assassin", "Darkness")
        assert _class_at(self.R, 500) == ("Shadow", "Infiltration")
        assert _class_at(self.R, 99999) == ("Shadow", "Infiltration")

    def test_before_the_first_broadcast_uses_the_first_one(self):
        assert _class_at(self.R, 3) == ("Assassin", "Darkness")

    def test_no_broadcast_means_no_class(self):
        assert _class_at([], 5) is None


class TestOwnership:
    def test_a_player_seen_casting_it_owns_it_with_the_evidence(self):
        lo = Loadouts({"f": rec("Ana", ("Assassin", "Darkness"), [(5, 1.0, "Deflection"), (9, 2.0, "Deflection")])})
        o = lo.owned("Ana", "Assassin", "Darkness")
        assert o["Deflection"]["basis"] == "seen_cast"
        assert "2x" in o["Deflection"]["evidence"] and "Assassin" in o["Deflection"]["evidence"]

    def test_evidence_says_it_comes_from_the_users_log_folder(self):
        """"in your logs" read as the log owner's logs when reviewing a log
        someone else sent; the numbers come from the user's own folder."""
        lo = Loadouts({"f": rec("Ana", ("Assassin", "Darkness"), [(5, 1.0, "Deflection")])})
        assert lo.owned("Ana", "Assassin", "Darkness")["Deflection"]["evidence"] == \
            "cast 1x as Assassin in your log folder"
        lo = corpus_of(8, 4, ("Assassin", "Darkness"), "Overcharge Saber")
        ev = lo.owned("Newcomer", "Assassin", "Darkness")["Overcharge Saber"]["evidence"]
        assert ev.endswith("Assassin/Darkness players in your log folder")

    def test_history_belongs_to_the_class_it_was_cast_as(self):
        """An alt: the same name cast Deflection as a Shadow, so that is not
        evidence a Juggernaut owns it."""
        lo = Loadouts({"f": rec("Ana", ("Shadow", "Kinetic Combat"), [(5, 1.0, "Deflection")])})
        assert "Deflection" not in lo.owned("Ana", "Juggernaut", "Rage")

    def test_a_common_class_defensive_is_claimed_with_its_percentage(self):
        lo = corpus_of(8, 4, ("Assassin", "Darkness"), "Overcharge Saber")       # 8 of 12 = 67%
        o = lo.owned("Newcomer", "Assassin", "Darkness")
        assert o["Overcharge Saber"]["basis"] == "class_common"
        assert "67%" in o["Overcharge Saber"]["evidence"] and "12" in o["Overcharge Saber"]["evidence"]

    def test_ownership_is_per_discipline_not_per_class(self):
        files = {**corpus_of(10, 0, ("Assassin", "Darkness"), "Overcharge Saber").files,
                 **{f"h{i}": rec(f"H{i}", ("Assassin", "Hatred"), []) for i in range(10)}}
        lo = Loadouts(files)
        assert "Overcharge Saber" in lo.owned("X", "Assassin", "Darkness")
        assert "Overcharge Saber" not in lo.owned("X", "Assassin", "Hatred")

    def test_a_rare_defensive_below_the_share_is_not_claimed(self):
        lo = corpus_of(2, 10, ("Assassin", "Deception"), "Overcharge Saber")     # 17%
        assert lo.owned("X", "Assassin", "Deception") == {}

    def test_a_class_with_too_few_observed_players_is_not_believed(self):
        lo = corpus_of(CLASS_MIN_INSTANCES - 1, 0, ("Commando", "Assault Specialist"), "Reactive Shield")
        assert lo.owned("X", "Commando", "Assault Specialist") == {}

    def test_seen_cast_beats_class_common_for_the_same_tool(self):
        lo = corpus_of(10, 0, ("Assassin", "Darkness"), "Deflection")
        assert lo.owned("With0", "Assassin", "Darkness")["Deflection"]["basis"] == "seen_cast"

    def test_unknown_class_claims_nothing_but_history(self):
        lo = corpus_of(10, 0, ("Assassin", "Darkness"), "Deflection")
        assert lo.owned("Stranger", None, None) == {}


class TestTracked:
    def test_a_class_that_never_casts_a_tracked_defensive_is_untracked(self):
        files = {f"s{i}": rec(f"S{i}", ("Sorcerer", "Madness"), []) for i in range(12)}
        assert Loadouts(files).tracked("Sorcerer") is False

    def test_a_class_with_casts_is_tracked(self):
        assert corpus_of(5, 5, ("Mercenary", "Arsenal"), "Energy Shield").tracked("Mercenary") is True

    def test_one_stray_record_does_not_make_a_class_tracked(self):
        """Real: one player's 2 Force Shroud casts under a stale 'Sorcerer' broadcast."""
        files = {f"s{i}": rec(f"S{i}", ("Sorcerer", "Madness"), []) for i in range(80)}
        files["odd"] = rec("Auroc", ("Sorcerer", "Madness"), [(5, 1.0, "Force Shroud")])
        assert Loadouts(files).tracked("Sorcerer") is False

    def test_too_little_data_is_unknown_not_false(self):
        assert corpus_of(0, 3, ("Sniper", "Engineering"), "x").tracked("Sniper") is None
        assert Loadouts({}).tracked(None) is None


class TestPriorCasts:
    def lo(self, tmp_path, casts):
        path = write(tmp_path, "combat_x.txt", ["x"])
        lo = Loadouts()
        import os
        lo.files["combat_x.txt"] = {"disc": {}, "casts": {"Ana": casts}, "key": loadouts._file_key(path)}
        return lo, path

    def test_a_cast_in_the_previous_pull_is_before_this_pull_by_the_gap(self, tmp_path):
        lo, path = self.lo(tmp_path, [[40, 1000.0, "Deflection"]])
        assert lo.prior_casts(path, "Ana", 100, 1060.0) == {"Deflection": [-60.0]}

    def test_a_cast_older_than_any_cooldown_is_dropped(self, tmp_path):
        lo, path = self.lo(tmp_path, [[40, 1000.0, "Deflection"]])
        assert lo.prior_casts(path, "Ana", 100, 1000.0 + 181) == {}

    def test_casts_inside_this_pull_are_not_prior(self, tmp_path):
        lo, path = self.lo(tmp_path, [[150, 1070.0, "Deflection"]])
        assert lo.prior_casts(path, "Ana", 100, 1060.0) == {}

    def test_it_survives_midnight(self, tmp_path):
        lo, path = self.lo(tmp_path, [[40, 86390.0, "Deflection"]])
        assert lo.prior_casts(path, "Ana", 100, 20.0) == {"Deflection": [-30.0]}

    def test_without_a_start_nothing_is_claimed(self, tmp_path):
        lo, path = self.lo(tmp_path, [[40, 1000.0, "Deflection"]])
        assert lo.prior_casts(path, "Ana", None, None) == {}


class TestBuildAndCache:
    def test_scans_a_directory_and_reuses_the_cache(self, tmp_path, monkeypatch):
        logs = tmp_path / "logs"
        logs.mkdir()
        write(logs, "combat_2026-01-01_10_00_00_1.txt", [
            CLASS_LINE.format(ts="10:00:00.000", p="Ana", ac="Assassin", disc="Darkness"),
            CAST_LINE.format(ts="10:00:05.000", p="Ana", ab="Deflection")])
        data = tmp_path / "data"
        data.mkdir()
        monkeypatch.setattr(loadouts.storage, "data_dir", lambda: str(data))
        scans = []
        real = loadouts.scan_file
        monkeypatch.setattr(loadouts, "scan_file", lambda p: scans.append(p) or real(p))

        first = Loadouts.build(str(logs))
        assert len(scans) == 1 and "Deflection" in first.owned("Ana", "Assassin", "Darkness")
        Loadouts.build(str(logs))
        assert len(scans) == 1                       # unchanged file: cache hit
        write(logs, "combat_2026-01-01_10_00_00_1.txt", ["# changed"])
        Loadouts.build(str(logs))
        assert len(scans) == 2                       # changed file: rescanned

    def test_a_file_the_corpus_has_not_seen_is_scanned_on_demand(self, tmp_path):
        path = write(tmp_path, "combat_new.txt", [
            CLASS_LINE.format(ts="10:00:00.000", p="Ana", ac="Shadow", disc="Infiltration"),
            CAST_LINE.format(ts="10:00:05.000", p="Ana", ab="Resilience")])
        lo = Loadouts()
        p = lo.profile(path, "Ana", 2, 36000.0)
        assert (p["advanced_class"], p["discipline"]) == ("Shadow", "Infiltration")


# ------------------------------------------------------------ survival tools
class TestSurvivalTools:
    CASTS = {"Ana": {}}

    def profile(self, **kw):
        base = {"advanced_class": "Assassin", "discipline": "Darkness", "tracked": True,
                "owned": {"Deflection": {"basis": "class_common", "evidence": "cast by 92% of 103 ..."},
                          "Force Shroud": {"basis": "seen_cast", "evidence": "cast 4x as Assassin in your log folder"}},
                "prior_casts": {}}
        base.update(kw)
        return base

    def test_an_owned_tool_never_pressed_is_available_and_unused(self):
        t = _tools("Ana", 50.0, 60.0, {}, self.profile())
        assert {e["ability"] for e in t["available_at_last_window"]} == {"Deflection", "Force Shroud"}
        assert sorted(t["available_unused"]) == ["Deflection", "Force Shroud"]
        assert t["class"] == {"advanced_class": "Assassin", "discipline": "Darkness"}
        by = {e["ability"]: e["ownership"]["basis"] for e in t["available_at_last_window"]}
        assert by == {"Deflection": "class_common", "Force Shroud": "seen_cast"}

    def test_a_tool_pressed_after_the_window_is_available_but_not_unused(self):
        t = _tools("Ana", 50.0, 60.0, {"Ana": {"Deflection": [55.0]}}, self.profile())
        assert "Deflection" in [e["ability"] for e in t["available_at_last_window"]]
        assert "Deflection" not in t["available_unused"] and "Force Shroud" in t["available_unused"]
        assert t["used_in_lookback"] == ["Deflection"]

    def test_a_tool_spent_in_the_previous_pull_is_burned(self):
        # Deflection (120 s cooldown) cast 60 s before this pull started, window at 30 s in: 90 s ago.
        t = _tools("Ana", 30.0, 40.0, {}, self.profile(prior_casts={"Deflection": [-60.0]}))
        assert t["burned"] == ["Deflection"]
        assert "Deflection" not in [e["ability"] for e in t["available_at_last_window"]]

    def test_the_same_cast_is_available_once_the_cooldown_has_elapsed(self):
        t = _tools("Ana", 70.0, 80.0, {}, self.profile(prior_casts={"Deflection": [-60.0]}))   # 130 s ago
        assert "Deflection" in [e["ability"] for e in t["available_at_last_window"]]

    def test_an_untracked_class_is_reported_as_unknowable_not_empty(self):
        t = _tools("Sam", 50.0, 60.0, {}, {"advanced_class": "Sorcerer", "discipline": "Madness",
                                            "tracked": False, "owned": {}, "prior_casts": {}})
        assert t["tracked"] is False and t["available_at_last_window"] == []

    def test_nothing_is_claimed_beyond_the_evidence(self):
        t = _tools("Ana", 50.0, 60.0, {}, self.profile(owned={}))
        assert t["available_at_last_window"] == [] and t["available_unused"] == []

    def test_a_cast_seen_this_pull_overrides_class_evidence(self):
        # Invincible (180 s cooldown) cast at t=1; window at t=250, so it is back.
        t = _tools("Ana", 250.0, 260.0, {"Ana": {"Invincible": [1.0]}}, self.profile())
        inv = next(e for e in t["available_at_last_window"] if e["ability"] == "Invincible")
        assert inv["ownership"] == {"basis": "seen_cast", "evidence": "cast this pull"}

    def test_profiles_flow_through_the_pull_analysis(self):
        from test_survival import attrition_lines, parse_line as pl      # a real slow death
        events = [pl(l, line_number=i) for i, l in enumerate(attrition_lines(), 1)]
        report = analyze_survival_events(events, "wipe", profiles={"Ana": self.profile()})
        tools = report["deaths"][0]["tools"]
        assert tools["class"]["advanced_class"] == "Assassin"
        assert "Deflection" in tools["available_unused"]
