"""
analysis/patterns.py: recurring deaths across pulls, on hand-made digests so
each expected number is worked out in the test. No logs, no real data dir.
"""
import json

import pytest

from analysis import patterns
from analysis.patterns import (HOT_MIN_COUNT, MIN_COUNT, MIN_WIPES, all_patterns, boss_patterns, digest,
                               render)

ROSTER = ["Ana", "Bo", "Cy", "Di"]


def death(v, t, cons="first", cause="Slam", cls="burst", unused=(), has_tools=True):
    return {"v": v, "t": t, "cls": cls, "cons": cons, "verdict": "window", "margin": "savable",
            "cause": cause, "blow": cause, "misleading": False,
            "unused": [list(u) for u in unused], "has_tools": has_tools, "ac": "Assassin"}


def pull(deaths, outcome="wipe", boss="Brontes", roster=ROSTER):
    return {"boss": boss, "outcome": outcome, "file": "f", "line": 1, "date": "2026-01-01",
            "seconds": 200.0, "roster": list(roster), "collapse_at": None, "deaths": deaths}


def wipes(n, maker):
    return [pull(maker(i)) for i in range(n)]


class TestGates:
    def test_too_few_wipes_says_nothing(self):
        ds = wipes(MIN_WIPES - 1, lambda i: [death("Ana", 50)])
        assert boss_patterns(ds, "Brontes") is None

    def test_kills_and_other_bosses_do_not_count(self):
        ds = wipes(MIN_WIPES, lambda i: [death("Ana", 50)])
        ds += [pull([death("Ana", 50)], "kill"), pull([death("Ana", 50)], boss="Other")]
        r = boss_patterns(ds, "Brontes")
        assert (r["wipes"], r["kills"], r["pulls"]) == (MIN_WIPES, 1, MIN_WIPES + 1)

    def test_a_wipe_with_no_deaths_is_ignored(self):
        ds = wipes(MIN_WIPES - 1, lambda i: [death("Ana", 50)]) + [pull([])]
        assert boss_patterns(ds, "Brontes") is None


class TestCauses:
    def ds(self):
        # 10 wipes: Slam kills first in 6 (3 more decisive deaths too), Beam first in 4.
        def make(i):
            if i < 6:
                out = [death("Ana", 60, "first", "Slam"), death("Bo", 63, "chain", "Slam" if i < 3 else "Beam")]
            else:
                out = [death("Cy", 120, "first", "Beam")]
            out.append(death("Di", 150, "cascade", "Enrage"))             # not decisive: never counted
            return out
        return wipes(10, make)

    def test_ranks_by_decisive_deaths_with_shares_against_the_right_denominators(self):
        r = boss_patterns(self.ds(), "Brontes")
        slam, beam = r["causes"][0], r["causes"][1]
        assert slam["ability"] == "Slam" and slam["decisive_deaths"] == 9      # 6 first + 3 chain
        assert slam["first_deaths"] == 6 and slam["pulls_affected"] == 6 and slam["of_wipes"] == 10
        assert slam["share_of_first_deaths"] == 0.6                              # 6 of 10 first deaths
        assert beam["decisive_deaths"] == 7 and beam["first_deaths"] == 4        # 3 chain + 4 first
        assert slam["share_of_decisive"] == round(9 / 16, 3)                     # 16 decisive deaths total
        assert slam["median_secs_into_pull"] == 60.0                             # six at 60s, three at 63s

    def test_cascade_deaths_never_make_a_cause(self):
        assert "Enrage" not in {c["ability"] for c in boss_patterns(self.ds(), "Brontes")["causes"]}

    def test_a_cause_below_the_floor_is_dropped(self):
        ds = wipes(8, lambda i: [death("Ana", 60, "first", "Slam" if i != 0 else "Rare")])
        assert "Rare" not in {c["ability"] for c in boss_patterns(ds, "Brontes")["causes"]}
        assert MIN_COUNT == 3

    def test_class_mix_is_kept(self):
        ds = wipes(6, lambda i: [death("Ana", 60, "first", "Slam", cls="burst" if i < 4 else "attrition")])
        assert boss_patterns(ds, "Brontes")["causes"][0]["classes"] == {"burst": 4, "attrition": 2}


class TestPlayers:
    def ds(self):
        # 10 wipes. Ana is in all of them and dies decisively in 6 (always to Slam); Bo in 8, dies in 2.
        def make(i):
            out = []
            if i < 6:
                out.append(death("Ana", 60, "first", "Slam"))
            if i in (6, 7):
                out.append(death("Bo", 60, "first", "Beam"))
            return out or [death("Cy", 5, "first", "Other")]
        out = wipes(10, make)
        for i, p in enumerate(out):
            p["roster"] = [n for n in ROSTER if not (n == "Bo" and i >= 8)]    # Bo missed the last 2 pulls
        return out

    def test_rate_uses_pulls_attended_as_denominator(self):
        r = boss_patterns(self.ds(), "Brontes")
        ana = next(p for p in r["players"] if p["player"] == "Ana")
        assert (ana["wipes_attended"], ana["wipes_died_decisively"], ana["rate"]) == (10, 6, 0.6)
        assert ana["top_cause"] == "Slam" and ana["top_cause_deaths"] == 6 and ana["first_deaths"] == 6

    def test_the_raid_baseline_is_decisive_deaths_per_seat(self):
        # 10 wipes, one decisive victim each; 8 pulls with a roster of 4 and 2 with 3: 10 / 38 seats.
        assert boss_patterns(self.ds(), "Brontes")["raid_rate"] == round(10 / 38, 3)

    def test_a_player_at_the_raid_rate_is_not_a_pattern(self):
        """Everyone dies decisively in half the wipes: nobody stands out."""
        ds = wipes(10, lambda i: [death("Ana" if i % 2 else "Bo", 60, "first", "Slam"),
                                  death("Cy" if i % 2 else "Di", 70, "chain", "Slam")])
        r = boss_patterns(ds, "Brontes")
        assert r["raid_rate"] == 0.5 and r["players"] == []

    def test_excess_over_the_raid_is_reported_and_sorts_the_list(self):
        r = boss_patterns(self.ds(), "Brontes")
        ana = r["players"][0]
        assert ana["player"] == "Ana" and ana["above_raid"] == round(0.6 - 10 / 38, 3)

    def test_a_player_with_too_few_attended_wipes_is_not_listed(self):
        def make(i):
            return [death("Ana", 60, "first", "Slam")] + ([death("Bo", 70, "chain", "Slam")] if i < 3 else [])
        ds = wipes(10, make)
        for i, p in enumerate(ds):
            p["roster"] = ["Ana", "Cy"] + (["Bo"] if i < 3 else [])             # Bo attended only 3, died in all 3
        assert "Bo" not in {p["player"] for p in boss_patterns(ds, "Brontes")["players"]}

    def test_a_player_below_the_count_floor_is_not_listed(self):
        r = boss_patterns(self.ds(), "Brontes")
        assert "Bo" not in {p["player"] for p in r["players"]}            # only 2 decisive wipes

    def test_a_cause_not_repeated_enough_is_not_named(self):
        ds = wipes(6, lambda i: [death("Ana", 60, "first", ["Slam", "Beam", "Fire"][i % 3])])
        ana = boss_patterns(ds, "Brontes")["players"][0]
        assert ana["wipes_died_decisively"] == 6 and ana["top_cause"] is None

    def test_one_pull_with_two_decisive_deaths_counts_once_for_the_rate(self):
        ds = wipes(6, lambda i: [death("Ana", 60, "first", "Slam"), death("Ana", 70, "chain", "Slam")])
        ana = boss_patterns(ds, "Brontes")["players"][0]
        assert ana["wipes_died_decisively"] == 6 and ana["rate"] == 1.0
        assert ana["top_cause_deaths"] == 12


class TestUnusedTools:
    def ds(self, n_unused=5, n_total=6):
        def make(i):
            unused = [("Deflection", "seen_cast")] if i < n_unused else []
            return [death("Ana", 60, "first", "Slam", unused=unused)]
        return wipes(n_total, make)

    def test_reports_the_share_of_the_players_own_decisive_deaths(self):
        r = boss_patterns(self.ds(5, 6), "Brontes")
        u = r["unused_tools"][0]
        assert (u["player"], u["tool"], u["decisive_deaths_unused"], u["of_decisive_deaths"]) == ("Ana", "Deflection", 5, 6)
        assert u["share"] == round(5 / 6, 3) and u["evidence"] == {"seen_cast": 5}

    def test_below_half_of_their_deaths_it_is_not_a_pattern(self):
        ds = wipes(10, lambda i: [death("Ana", 60, unused=[("Deflection", "seen_cast")] if i < 4 else [])])
        assert boss_patterns(ds, "Brontes")["unused_tools"] == []

    def test_deaths_with_no_tools_block_are_not_in_the_denominator(self):
        # 4 deaths with a window, all unused; 6 with no tools block at all.
        ds = wipes(10, lambda i: [death("Ana", 60, unused=[("Deflection", "class_common")] if i < 4 else [],
                                        has_tools=i < 4)])
        u = boss_patterns(ds, "Brontes")["unused_tools"][0]
        assert (u["decisive_deaths_unused"], u["of_decisive_deaths"], u["share"]) == (4, 4, 1.0)

    def test_mixed_evidence_is_counted_by_kind(self):
        ds = wipes(6, lambda i: [death("Ana", 60, unused=[("Deflection", "seen_cast" if i < 2 else "class_common")])])
        assert boss_patterns(ds, "Brontes")["unused_tools"][0]["evidence"] == {"class_common": 4, "seen_cast": 2}


class TestHotWindows:
    def test_a_pile_up_of_first_deaths_in_one_bin_is_reported(self):
        # 10 wipes: 6 first deaths at 62-68s (Slam), the other 4 spread out.
        ts = [62, 63, 65, 66, 67, 68, 15, 95, 140, 200]
        ds = [pull([death("Ana", t, "first", "Slam" if 60 <= t < 70 else "Other")]) for t in ts]
        h = boss_patterns(ds, "Brontes")["hot_windows"]
        assert len(h) == 1
        assert (h[0]["from_secs"], h[0]["to_secs"], h[0]["first_deaths"]) == (60, 70, 6)
        assert h[0]["share_of_first_deaths"] == 0.6 and h[0]["top_cause"] == "Slam"

    def test_evenly_spread_first_deaths_have_no_hot_window(self):
        ds = [pull([death("Ana", 20 * i + 5, "first")]) for i in range(10)]
        assert boss_patterns(ds, "Brontes")["hot_windows"] == []

    def test_a_pile_up_needs_both_the_count_and_the_share(self):
        # 3 in one bin out of 30 first deaths: under the absolute floor and the share.
        ds = [pull([death("Ana", 61 if i < HOT_MIN_COUNT - 1 else 15 * i + 100, "first")]) for i in range(30)]
        assert boss_patterns(ds, "Brontes")["hot_windows"] == []


class TestAllAndRender:
    def test_all_patterns_lists_bosses_with_enough_wipes_most_first(self):
        ds = wipes(8, lambda i: [death("Ana", 60)]) + [pull([death("Ana", 60)], boss="Big") for _ in range(10)]
        assert [r["boss"] for r in all_patterns(ds)] == ["Big", "Brontes"]
        assert all_patterns(wipes(2, lambda i: [death("Ana", 60)])) == []

    def test_render_states_counts_against_denominators(self):
        ds = wipes(10, lambda i: [death("Ana", 60, "first", "Slam", unused=[("Deflection", "seen_cast")])])
        text = render(boss_patterns(ds, "Brontes"))
        assert "Brontes: 10 wipes" in text and "Slam" in text
        assert "10 deaths in 10/10 wipes" in text
        assert "Ana" in text and "10/10 wipes" in text and "Deflection" in text and "10/10 decisive deaths" in text


class TestDigestAndCache:
    REPORT = {
        "pull_seconds": 120.5, "collapse_at": 90.0,
        "deaths": [{"victim": "Ana", "t": 50.0, "class": "burst", "consequence": "first",
                    "verdict": {"kind": "window", "margin": "near_miss"},
                    "evidence": {"dominant_ability": "Slam", "killing_blow": "Poke", "killing_blow_is_misleading": True},
                    "tools": {"class": {"advanced_class": "Assassin"}, "available_unused": ["Deflection"],
                              "available_at_last_window": [
                                  {"ability": "Deflection", "ownership": {"basis": "seen_cast", "evidence": "x"}},
                                  {"ability": "Force Shroud", "ownership": {"basis": "class_common", "evidence": "y"}}]}},
                   {"victim": "Bo", "t": 70.0, "class": "no_data", "consequence": "chain",
                    "verdict": {"kind": "insufficient_data"},
                    "evidence": {"dominant_ability": None, "killing_blow": None}}],
    }
    ENC = {"boss": "Brontes", "outcome": "wipe", "start_line": 10, "players": [{"name": "Ana"}, {"name": "Bo"}]}

    def test_a_digest_keeps_what_patterns_need_and_only_unused_tools(self):
        d = digest("f.txt", self.ENC, self.REPORT, "2026-01-01")
        assert d["roster"] == ["Ana", "Bo"] and d["seconds"] == 120.5 and d["line"] == 10
        a, b = d["deaths"]
        assert a["cause"] == "Slam" and a["blow"] == "Poke" and a["misleading"] is True
        assert a["unused"] == [["Deflection", "seen_cast"]] and a["has_tools"] and a["ac"] == "Assassin"
        assert b["cause"] == patterns.UNKNOWN_CAUSE and b["unused"] == [] and not b["has_tools"]

    def test_a_digest_is_json_serialisable(self):
        json.dumps(digest("f.txt", self.ENC, self.REPORT))

    def test_load_digests_is_none_until_built_and_ignores_a_stale_version(self, tmp_path, monkeypatch):
        monkeypatch.setattr(patterns.storage, "data_dir", lambda: str(tmp_path))
        assert patterns.load_digests() is None
        (tmp_path / "survival_digests.json").write_text(json.dumps(
            {"version": patterns.DIGEST_VERSION, "files": {"a": {"key": "1", "pulls": [pull([])]}}}))
        assert len(patterns.load_digests()) == 1
        (tmp_path / "survival_digests.json").write_text(json.dumps(
            {"version": patterns.DIGEST_VERSION + 1, "files": {"a": {"key": "1", "pulls": [pull([])]}}}))
        assert patterns.load_digests() is None
        (tmp_path / "survival_digests.json").write_text("not json")
        assert patterns.load_digests() is None

    def test_main_reports_silence_instead_of_noise(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(patterns.storage, "data_dir", lambda: str(tmp_path))
        (tmp_path / "survival_digests.json").write_text(json.dumps(
            {"version": patterns.DIGEST_VERSION, "files": {"a": {"key": "1", "pulls": wipes(2, lambda i: [death("Ana", 5)])}}}))
        assert patterns.main([]) == 1
        assert "Not enough wipes" in capsys.readouterr().out


class TestAliasReport:
    def report(self):
        def make(i):
            return [death("Ana", 60, "first", "Slam", unused=[("Deflection", "seen_cast")]),
                    death("Bo", 70, "chain", "Slam") if i < 2 else death("Cy", 75, "cascade")]
        return boss_patterns(wipes(10, make), "Brontes")

    def test_players_and_tool_owners_are_renamed_in_order_of_appearance(self):
        from analysis.review import Aliaser
        r = self.report()
        a = patterns.alias_report(r, Aliaser())
        assert [p["player"] for p in a["players"]] == ["Player 1"]            # Ana: the only one listed
        assert a["unused_tools"][0]["player"] == "Player 1" and a["unused_tools"][0]["tool"] == "Deflection"

    def test_nothing_else_changes_and_the_original_is_untouched(self):
        from analysis.review import Aliaser
        r = self.report()
        a = patterns.alias_report(r, Aliaser())
        assert a["causes"] == r["causes"] and a["hot_windows"] == r["hot_windows"] and a["wipes"] == r["wipes"]
        assert r["players"][0]["player"] == "Ana"
        assert "Ana" not in json.dumps({k: v for k, v in a.items() if k in ("players", "unused_tools")})
