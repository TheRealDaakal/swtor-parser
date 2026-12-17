"""
Covers auto_profile.py -- applying an overlay profile when you zone into a
matching instance, driven by the log's own AreaEntered line (which carries
the group size and difficulty). Uses real parsed AreaEntered lines so the
size/difficulty extraction stays pinned to the actual log shape.
"""
import storage
from auto_profile import AreaProfileSwitcher, match_rule
from conftest import log_line
from log_parser import parse_line


def _area(name, tail=""):
    return parse_line(log_line("00:00:00.000", "@Me#1", effect_type="AreaEntered",
                               effect_name=f"{name} {{2}}{tail}"), line_number=1)


RAID_MASTER = " 8 Player Master {3}"
FP_VETERAN = " 4 Player Veteran {3}"


def _rules(monkeypatch, tmp_path, rules):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    storage.save_auto_profile_rules(rules)


class TestMatchRule:
    def test_first_matching_rule_wins(self):
        rules = [
            {"group_size": 8, "difficulty": "master", "profile": "Raid Hard"},
            {"group_size": 8, "difficulty": None, "profile": "Raid"},
        ]
        assert match_rule(rules, 8, "master") == "Raid Hard"
        assert match_rule(rules, 8, "story") == "Raid"

    def test_none_fields_are_wildcards_and_nothing_matching_returns_none(self):
        rules = [{"group_size": None, "difficulty": "master", "profile": "Any Master"}]
        assert match_rule(rules, 16, "master") == "Any Master"
        assert match_rule(rules, 16, "veteran") is None
        assert match_rule([], 8, "master") is None


class TestSwitcher:
    def test_zoning_into_a_matching_instance_queues_the_profile_once(self, monkeypatch, tmp_path):
        _rules(monkeypatch, tmp_path, [{"group_size": 8, "difficulty": "master", "profile": "Raid"}])
        sw = AreaProfileSwitcher()
        sw.feed(_area("The Dread Fortress", RAID_MASTER))
        assert sw.take() == "Raid"
        assert sw.take() is None, "a taken profile must not be applied twice"

    def test_a_repeated_area_entered_for_the_same_area_does_not_reapply(self, monkeypatch, tmp_path):
        _rules(monkeypatch, tmp_path, [{"group_size": 8, "difficulty": "master", "profile": "Raid"}])
        sw = AreaProfileSwitcher()
        sw.feed(_area("The Dread Fortress", RAID_MASTER))
        assert sw.take() == "Raid"
        sw.feed(_area("The Dread Fortress", RAID_MASTER))   # e.g. after a res
        assert sw.take() is None

    def test_leaving_and_re_entering_applies_again(self, monkeypatch, tmp_path):
        _rules(monkeypatch, tmp_path, [{"group_size": 8, "difficulty": "master", "profile": "Raid"}])
        sw = AreaProfileSwitcher()
        sw.feed(_area("The Dread Fortress", RAID_MASTER)); sw.take()
        sw.feed(_area("Republic Fleet"))
        sw.feed(_area("The Dread Fortress", RAID_MASTER))
        assert sw.take() == "Raid"

    def test_open_world_never_triggers_a_rule_even_a_catch_all(self, monkeypatch, tmp_path):
        _rules(monkeypatch, tmp_path, [{"group_size": None, "difficulty": None, "profile": "Everything"}])
        sw = AreaProfileSwitcher()
        sw.feed(_area("Republic Fleet"))
        assert sw.take() is None

    def test_instance_that_matches_no_rule_changes_nothing(self, monkeypatch, tmp_path):
        _rules(monkeypatch, tmp_path, [{"group_size": 8, "difficulty": "master", "profile": "Raid"}])
        sw = AreaProfileSwitcher()
        sw.feed(_area("Dantooine", FP_VETERAN))
        assert sw.take() is None

    def test_non_area_events_are_ignored(self, monkeypatch, tmp_path):
        _rules(monkeypatch, tmp_path, [{"group_size": None, "difficulty": None, "profile": "X"}])
        sw = AreaProfileSwitcher()
        sw.feed(parse_line(log_line("00:00:00.000", "@Me#1", target="Boss", ability="Hit {1}",
                                    effect_name="Damage {2}", amount="10"), line_number=1))
        assert sw.take() is None


class TestRuleStorage:
    def test_round_trip_preserves_order(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        rules = [{"group_size": 8, "difficulty": "master", "profile": "A"},
                 {"group_size": 16, "difficulty": None, "profile": "B"}]
        assert storage.save_auto_profile_rules(rules) == rules
        assert storage.load_auto_profile_rules() == rules

    def test_malformed_rows_are_dropped_not_fatal_and_values_normalized(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        saved = storage.save_auto_profile_rules([
            {"group_size": "8", "difficulty": "MASTER", "profile": " Raid "},   # normalized
            {"group_size": "eight", "profile": "X"},                              # bad size
            {"group_size": 8, "difficulty": "nightmare", "profile": "X"},        # unknown difficulty
            {"group_size": 8, "profile": ""},                                    # no profile
            {"group_size": -4, "profile": "X"},                                  # nonsense size
            "not a dict",
        ])
        assert saved == [{"group_size": 8, "difficulty": "master", "profile": "Raid"}]

    def test_rules_coexist_with_saved_profiles_and_layouts(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        storage.save_overlay_profile("Raid", {"locked": False, "frames": {}, "notes": "",
                                              "hot_grid_slots": []})
        storage.save_auto_profile_rules([{"group_size": 8, "profile": "Raid"}])
        assert storage.list_overlay_profiles() == ["Raid"]
        storage.save_overlay_profile("Other", {"locked": False, "frames": {}, "notes": "",
                                               "hot_grid_slots": []})
        assert storage.load_auto_profile_rules()[0]["profile"] == "Raid", "saving a profile kept the rules"
