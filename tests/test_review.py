"""
analysis/review.py and patterns.match_pull: the post-wipe review's wording and
ordering, on hand-built survival reports so every sentence is checked against
numbers worked out in the test. No logs, no real data dir.
"""
import json

from analysis import patterns, review
from analysis.review import Aliaser, build_review


def verdict(kind="window", margin="savable", conf="high", last=3.0, need=30, earliest=3.0, start_need=None):
    v = {"kind": kind, "confidence": conf}
    if kind in ("window", "anticipatory"):
        v.update(last_viable_secs_before_death=last, earliest_viable_secs_before_death=earliest,
                 window_span_secs=round(earliest - last, 1), needed_avoidance_at_last_viable_pct=need,
                 needed_avoidance_at_window_start_pct=need if start_need is None else start_need, margin=margin)
    elif kind == "late":
        v["last_viable_secs_before_death"] = 1.0
    return v


def death(victim, t, cons="first", cause="Slam", cls="attrition", v=None, tools=None, share=0.8,
          blow=None, misleading=False):
    return {
        "victim": victim, "t": t, "class": cls, "consequence": cons, "verdict": v or verdict(),
        "evidence": {"dominant_ability": cause, "killing_blow": blow or cause,
                     "killing_blow_is_misleading": misleading,
                     "top_abilities": [{"ability": cause, "total": 1000, "share": share}]},
        "tools": tools,
    }


def report(deaths, outcome="wipe", collapse_at=None, pull_seconds=240.0, roster=8):
    firsts = [d for d in deaths if d["consequence"] == "first"]
    return {"outcome": outcome, "roster_size": roster, "pull_seconds": pull_seconds, "collapse_at": collapse_at,
            "deaths": deaths,
            "summary": {"first_death": {"victim": firsts[0]["victim"], "t": firsts[0]["t"]} if firsts else None}}


def tools(cls="Mercenary", tracked=True, available=(), unused=(), burned=()):
    return {"class": {"advanced_class": cls, "discipline": "X"}, "tracked": tracked,
            "available_at_last_window": [{"ability": a, "ownership": {"basis": "seen_cast", "evidence": f"cast 3x as {cls}"}}
                                         for a in available],
            "available_unused": list(unused), "burned": list(burned), "used_in_lookback": []}


def wipe_report():
    return report([
        death("Ana", 100.0, "first", "Swipe"),
        death("Bo", 110.0, "contributing", "Stomp", v=verdict(last=2.0, need=40, earliest=6.0, start_need=20)),
        death("Cy", 118.0, "cascade", "Stomp"),
        death("Di", 119.0, "cascade", "Stomp"),
    ], collapse_at=118.0)


class TestHeadline:
    def test_first_death_chain_and_collapse(self):
        rv = build_review(wipe_report())
        assert rv["headline"] == "Ana died first at 100.0 s to Swipe. 1 more decisive death followed over 10 s, then the raid collapsed."

    def test_several_follow_ups_are_pluralised(self):
        r = report([death("Ana", 100, "first"), death("Bo", 105, "chain"), death("Cy", 108, "contributing")], collapse_at=108)
        assert "2 more decisive deaths followed over 8 s" in build_review(r)["headline"]

    def test_a_lone_first_death_with_a_collapse_says_so(self):
        rv = build_review(report([death("Ana", 100, "first")], collapse_at=120))
        assert rv["headline"] == "Ana died first at 100.0 s to Slam. The raid collapsed soon after."

    def test_a_kill_is_labelled(self):
        rv = build_review(report([death("Ana", 100, "first")], outcome="kill"))
        assert rv["headline"].startswith("Kill. Ana died first")

    def test_no_deaths(self):
        rv = build_review(report([], outcome="kill"))
        assert rv["headline"] == "Nobody died in this pull."
        assert rv["strip"] is None and rv["decisive"] == [] and rv["detail"] == ""


class TestDetail:
    def test_counts_and_ranges_come_from_the_numbers(self):
        # decisive: Ana (3.0 s, 30%), Bo (2.0 s, 40%). Cascade: 2.
        d = build_review(wipe_report())["detail"]
        assert d == ("2 of 4 deaths were decisive. 2 had a realistic window in the numbers, needing 30% to 40% "
                     "of the incoming damage avoided, 2.0 to 3.0 s before death. 2 fell after the raid was already lost.")

    def test_a_single_figure_is_not_shown_as_a_range(self):
        r = report([death("Ana", 100, "first"), death("Bo", 105, "chain")])
        assert "needing 30% of the incoming damage avoided, 3.0 s before death" in build_review(r)["detail"]

    def test_deaths_after_the_kill_are_not_counted(self):
        r = report([death("Ana", 100, "first"), death("Bo", 110, "post_kill")], outcome="kill")
        rv = build_review(r)
        assert rv["detail"].startswith("1 of 1 deaths were decisive.")
        assert rv["after_kill"] == [{"victim": "Bo", "t": 110}] and rv["cascade"] == []


class TestCards:
    def test_only_decisive_deaths_get_cards_in_time_order(self):
        rv = build_review(wipe_report())
        assert [c["victim"] for c in rv["decisive"]] == ["Ana", "Bo"]
        assert [c["victim"] for c in rv["cascade"]] == ["Cy", "Di"]

    def test_window_wording_and_the_window_opening(self):
        bo = build_review(wipe_report())["decisive"][1]
        assert bo["lines"][0] == ("Last realistic moment: 2.0 s before death, when avoiding about 40% of the "
                                  "damage still to come would have been enough.")
        assert bo["lines"][1] == "The window opened 6.0 s out, at about 20%."
        assert bo["lines"][2] == "Stomp did 80% of the damage in the last 20 s."

    def test_a_short_window_does_not_claim_it_opened_earlier(self):
        assert not any("opened" in l for l in build_review(wipe_report())["decisive"][0]["lines"])

    def test_verdict_labels_and_tones(self):
        def label(v):
            return build_review(report([death("Ana", 100, "first", v=v)]))["decisive"][0]["verdict"]
        assert (label(verdict())["label"], label(verdict())["tone"]) == ("Savable", "warning")
        assert (label(verdict(margin="near_miss"))["label"], label(verdict(margin="near_miss"))["tone"]) == ("Near miss", "good")
        assert label(verdict("anticipatory"))["label"] == "Needed foresight"
        assert label(verdict("late"))["label"] == "Window closed"
        assert label(verdict("none"))["label"] == "No realistic window"
        assert label(verdict("insufficient_data"))["label"] == "Not enough data"
        assert label(verdict(conf="medium"))["confidence"] == "medium"

    def test_anticipatory_says_foresight_was_needed(self):
        lines = build_review(report([death("Ana", 100, "first", v=verdict("anticipatory"))]))["decisive"][0]["lines"]
        assert any("only knowing the mechanic was coming" in l for l in lines)

    def test_late_none_and_insufficient_have_honest_sentences(self):
        def lines(kind):
            return build_review(report([death("Ana", 100, "first", v=verdict(kind))]))["decisive"][0]["lines"][0]
        assert "closed 1.0 s before death" in lines("late")
        assert "more than a personal defensive can do" in lines("none")
        assert "Too few HP readings" in lines("insufficient_data")

    def test_a_misleading_killing_blow_is_called_out(self):
        r = report([death("Ana", 100, "first", cause="Beam", share=0.26, blow="Stomp", misleading=True)])
        assert "Beam did 26% of the damage in the last 20 s; the killing blow, Stomp, was only the last tick." in \
            build_review(r)["decisive"][0]["lines"]

    def test_the_class_label_and_death_kind(self):
        c = build_review(report([death("Ana", 100, "first", cls="burst", tools=tools("Sage", tracked=False))]))["decisive"][0]
        assert c["class"] == "Sage" and c["kind"] == "burst"


class TestTools:
    def card(self, tl):
        return build_review(report([death("Ana", 100, "first", tools=tl)]))["decisive"][0]["tools"]

    def test_unused_tools_are_named_with_their_evidence(self):
        t = self.card(tools(available=["Energy Shield", "Kolto Overload"], unused=["Energy Shield", "Kolto Overload"]))
        assert t["lines"] == ["Energy Shield and Kolto Overload were off cooldown and not pressed."]
        assert t["unused"][0] == {"ability": "Energy Shield", "basis": "seen_cast", "evidence": "cast 3x as Mercenary"}

    def test_one_unused_tool_reads_singular_and_never_says_should(self):
        t = self.card(tools(available=["Deflection"], unused=["Deflection"]))
        assert t["lines"] == ["Deflection was off cooldown and not pressed."]
        assert "should" not in " ".join(t["lines"])

    def test_burned_tools_are_listed(self):
        t = self.card(tools(burned=["Battle Readiness", "Deflection", "Resilience"]))
        assert t["lines"] == ["Already used: Battle Readiness, Deflection, and Resilience."]

    def test_an_untracked_class_is_unknowable_not_empty(self):
        t = self.card(tools("Scoundrel", tracked=False))
        assert t["untracked"] is True and "can't say what was available" in t["lines"][0]
        assert t["unused"] == []

    def test_a_tracked_class_with_nothing_known_says_so(self):
        assert self.card(tools())["lines"] == ["No tracked defensive was known to be available at that point."]

    def test_no_tools_block_means_no_tools_lines(self):
        assert self.card(None) == {"lines": [], "unused": [], "untracked": False}


class TestStrip:
    def test_bounds_markers_and_windows(self):
        s = build_review(wipe_report())["strip"]
        assert s["from_secs"] == 85.0                       # first death 100 s minus a 15 s lead
        assert s["to_secs"] == 128.0                        # last death 119 s plus 8 s, rounded up
        assert s["collapse_at"] == 118.0
        by = {m["victim"]: m for m in s["markers"]}
        assert by["Ana"]["window"] == [97.0, 100.0] and by["Bo"]["window"] == [108.0, 110.0]
        assert by["Cy"]["window"] is None                   # cascade deaths carry no window

    def test_the_strip_never_runs_past_the_pull_or_before_zero(self):
        s = build_review(report([death("Ana", 5, "first"), death("Bo", 30, "chain")], pull_seconds=31.0))["strip"]
        assert s["from_secs"] == 0.0 and s["to_secs"] <= 32.0

    def test_post_kill_deaths_do_not_stretch_the_strip(self):
        r = report([death("Ana", 100, "first"), death("Bo", 400, "post_kill")], outcome="kill", pull_seconds=410.0)
        assert build_review(r)["strip"]["to_secs"] < 120


class TestAnonymise:
    def test_numbered_in_order_of_death_and_no_real_name_survives(self):
        r = wipe_report()
        r["deaths"].reverse()                                # handed over out of order on purpose
        rv = build_review(r, "Boss", None, Aliaser())
        assert rv["headline"].startswith("Player 1 died first")
        assert [c["victim"] for c in rv["decisive"]] == ["Player 1", "Player 2"]
        text = json.dumps(rv)
        assert not any(n in text for n in ("Ana", "Bo\"", "Cy", "Di\""))

    def test_one_name_is_one_alias_everywhere(self):
        a = Aliaser()
        assert a("Ana") == a("Ana") == "Player 1" and a("Bo") == "Player 2"


def digests(n_wipes=10, boss="Brontes"):
    """n wipes where Ana dies first to Slam every time with Deflection unused, and Bo/Cy/Di fill the rest."""
    def pull(i):
        ds = [{"v": "Ana", "t": 60, "cls": "burst", "cons": "first", "verdict": "window", "margin": "savable",
               "cause": "Slam", "blow": "Slam", "misleading": False, "unused": [["Deflection", "seen_cast"]],
               "has_tools": True, "ac": "Guardian"}]
        return {"boss": boss, "outcome": "wipe", "file": "f", "line": i, "date": None, "seconds": 200.0,
                "roster": ["Ana", "Bo", "Cy", "Di"], "collapse_at": None, "deaths": ds}
    return [pull(i) for i in range(n_wipes)]


class TestSeenBefore:
    def this_pull(self):
        return report([death("Ana", 60, "first", "Slam",
                             tools=tools("Guardian", available=["Deflection"], unused=["Deflection"]))])

    def test_a_recurring_first_death_cause_a_repeat_victim_and_an_unused_tool(self):
        items = patterns.match_pull(digests(), "Brontes", self.this_pull())
        kinds = [i["kind"] for i in items]
        assert kinds == ["first_cause", "player", "tool"]
        fc, pl, tl = items
        assert (fc["ability"], fc["first_deaths"], fc["of_wipes"]) == ("Slam", 10, 10)
        assert (pl["player"], pl["died"], pl["attended"], pl["cause"], pl["cause_deaths"]) == ("Ana", 10, 10, "Slam", 10)
        assert (tl["player"], tl["tool"], tl["unused"], tl["of"]) == ("Ana", "Deflection", 10, 10)

    def test_too_few_wipes_or_no_digests_means_nothing_is_claimed(self):
        assert patterns.match_pull(digests(3), "Brontes", self.this_pull()) == []
        assert patterns.match_pull([], "Brontes", self.this_pull()) == []
        assert patterns.match_pull(digests(), "Other Boss", self.this_pull()) == []

    def test_a_pull_that_is_not_an_instance_of_a_pattern_matches_nothing(self):
        r = report([death("Zed", 60, "first", "Rare")])
        assert patterns.match_pull(digests(), "Brontes", r) == []

    def test_review_words_each_item_with_its_denominator(self):
        rv = build_review(self.this_pull(), "Brontes", digests())
        texts = [s["text"] for s in rv["seen_before"]]
        assert texts[0] == "Slam has been the first death in 10 of 10 wipes (100%)."
        assert texts[1].startswith("Ana has died decisively in 10 of 10 wipes attended (100%; the raid averages ")
        assert texts[1].endswith(", 10 of them to Slam.")
        assert texts[2] == "Ana had Deflection owned and unused in 10 of 10 decisive deaths."
        assert rv["patterns_ready"] is True

    def test_names_in_seen_before_are_anonymised_too(self):
        rv = build_review(self.this_pull(), "Brontes", digests(), Aliaser())
        assert all("Ana" not in s["text"] for s in rv["seen_before"])
        assert rv["seen_before"][1]["text"].startswith("Player 1 has died")

    def test_without_digests_the_section_is_empty_and_flagged_not_ready(self):
        rv = build_review(self.this_pull(), "Brontes", None)
        assert rv["seen_before"] == [] and rv["patterns_ready"] is False


class TestEnvelope:
    def test_always_carries_the_honesty_text(self):
        rv = build_review(wipe_report())
        assert "Estimates from logged damage" in rv["note"]
        assert "numbers allowed it, not that it was easy" in rv["gloss"]

    def test_the_review_is_json_serialisable(self):
        json.dumps(build_review(wipe_report(), "Boss", digests()))
