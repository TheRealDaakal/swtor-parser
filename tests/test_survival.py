"""
Survival analysis (analysis/survival.py), on synthetic pulls built from
real-shaped log lines. Expected values in the scenario comments were worked
out by hand first, so a failure means the model changed, not the test.

Real-log facts these scenarios encode (measured, see the module docstring):
the dead player is the TARGET of the Death line with HP 0; one HP reading per
timestamp; companions are not players; Revived is logged as an Event.
"""
import pytest

from analysis import survival
from analysis.survival import analyze_survival, analyze_survival_events, _times
from log_parser import parse_line

HPMAX = 400000
BOSS = "Boss {4001}:5|(0,0,0,0)|(1000000/1000000)"


def ts(sec):
    sec = float(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def dmg(sec, victim, ability, amount, hp, source=BOSS):
    return (f"[{ts(sec)}] [{source}] [@{victim}#1|(0,0,0,0)|({int(hp)}/{HPMAX})] [{ability} {{9}}] "
            f"[ApplyEffect {{836045448945477}}: Damage {{836045448945501}}] "
            f"({int(amount)} energy {{836045448940874}}) <{int(amount)}.0>")


def heal(sec, victim, amount, hp, overheal=0):
    return (f"[{ts(sec)}] [@Healer#2|(0,0,0,0)|(300000/300000)] [@{victim}#1|(0,0,0,0)|({int(hp)}/{HPMAX})] "
            f"[Kolto {{7}}] [ApplyEffect {{836045448945477}}: Heal {{836045448945500}}] ({int(amount)} ~{int(overheal)})")


def death(sec, victim):
    return (f"[{ts(sec)}] [{BOSS}] [@{victim}#1|(0,0,0,0)|(0/{HPMAX})] [] "
            f"[Event {{836045448945472}}: Death {{836045448945493}}]")


def revive(sec, victim):
    return (f"[{ts(sec)}] [@{victim}#1|(0,0,0,0)|(100000/{HPMAX})] [=] [] "
            f"[Event {{836045448945472}}: Revived {{836045448945494}}]")


def fall(sec, victim, amount):
    return (f"[{ts(sec)}] [@{victim}#1|(0,0,0,0)|({HPMAX}/{HPMAX})] [] [] "
            f"[Event {{836045448945472}}: FallingDamage {{836045448945495}}] ({int(amount)}.0)")


def cast(sec, victim, ability):
    return (f"[{ts(sec)}] [@{victim}#1|(0,0,0,0)|({HPMAX}/{HPMAX})] [=] [{ability} {{5}}] "
            f"[Event {{836045448945472}}: AbilityActivate {{836045448945479}}]")


def run(lines, outcome=None, kill_names=None):
    events = [parse_line(l, line_number=i) for i, l in enumerate(lines, 1)]
    assert all(e is not None for e in events)
    return analyze_survival_events(events, outcome, kill_names)


def boss_death(sec, name="Boss"):
    return (f"[{ts(sec)}] [@Ana#1|(0,0,0,0)|({HPMAX}/{HPMAX})] [{name} {{4001}}:5|(0,0,0,0)|(0/1000000)] [] "
            f"[Event {{836045448945472}}: Death {{836045448945493}}]")


def only_death(report, victim="Ana"):
    return next(d for d in report["deaths"] if d["victim"] == victim)


# -------------------------------------------------------------------- scenarios
def burst_lines(victim="Ana", base=0):
    # 98% -> 11% -> dead in 1.5s of the last healthy reading.
    lines = [dmg(base + k, victim, "Poke", 5000, HPMAX - 5000) for k in range(0, 9)]
    lines += [dmg(base + 9, victim, "Poke", 5000, 395000),
              dmg(base + 10, victim, "Obliterate", 350000, 45000),
              dmg(base + 10.5, victim, "Obliterate", 60000, 0),
              death(base + 10.5, victim)]
    return lines


def attrition_lines(victim="Ana", base=0.0):
    """-17k/s net for 24 ticks (25k damage, 8k healing each second)."""
    lines = []
    for k in range(24):
        hp = max(0, HPMAX - 17000 * (k + 1))
        lines.append(dmg(base + k, victim, "Suffering", 25000, hp))
        lines.append(heal(base + k, victim, 8000, hp))
    lines.append(death(base + 23, victim))
    return lines


class TestDeathClass:
    def test_burst(self):
        d = only_death(run(burst_lines()))
        assert d["class"] == "burst"
        assert d["healthy_to_death_secs"] == 1.5
        assert d["peak_tick_damage_pct"] == 87.5            # 350k of 400k in one tick

    def test_attrition(self):
        d = only_death(run(attrition_lines()))
        assert d["class"] == "attrition"
        assert d["healthy_to_death_secs"] >= 12             # last >=50% reading ~13s out

    def test_building_sits_between_burst_and_attrition(self):
        # healthy until t=10, then three ticks of 30% each: dead at t=15 (5s).
        lines = [dmg(k, "Ana", "Poke", 1000, 399000) for k in range(0, 11)]
        lines += [dmg(11, "Ana", "Hit", 120000, 279000 - 1), dmg(12, "Ana", "Hit", 120000, 100000),
                  dmg(13, "Ana", "Hit", 120000, 40000), dmg(14, "Ana", "Hit", 120000, 5000),
                  dmg(15, "Ana", "Hit", 120000, 0), death(15, "Ana")]
        d = only_death(run(lines))
        assert d["class"] == "building" and 3 < d["healthy_to_death_secs"] < 8

    def test_environment_when_a_fall_is_most_of_the_damage(self):
        lines = [dmg(0, "Ana", "Poke", 5000, 395000), dmg(1, "Ana", "Poke", 5000, 390000),
                 fall(5, "Ana", 400000), death(5, "Ana")]
        d = only_death(run(lines))
        assert d["class"] == "environment"
        assert d["evidence"]["killing_blow"] == "Falling damage"

    def test_never_healthy_inside_the_lookback_is_a_long_bleed_not_a_burst(self):
        lines = [dmg(k, "Ana", "Poke", 1000, 100000 - 500 * k) for k in range(0, 8)]
        lines += [dmg(8, "Ana", "Hit", 90000, 0), death(8, "Ana")]
        d = only_death(run(lines))
        assert d["class"] == "attrition" and d["healthy_to_death_secs"] is None

    def test_no_data_when_the_window_has_nothing_in_it(self):
        d = only_death(run([death(5, "Ana")]))
        assert d["class"] == "no_data" and d["verdict"]["kind"] == "insufficient_data"


class TestVerdict:
    def test_attrition_has_a_long_reactive_window(self):
        v = only_death(run(attrition_lines()))["verdict"]
        assert v["kind"] == "window"
        # needed avoidance is tiny early (overkill is small vs everything still to come)...
        assert v["last_viable_secs_before_death"] <= 3
        assert v["earliest_viable_secs_before_death"] >= 12
        assert v["window_span_secs"] >= 8
        assert v["confidence"] == "high"
        # When HP first fell below 50%, only a sliver of what followed had to be
        # avoided; even 2s before the end it was only ~16% -- a slow, recoverable bleed.
        assert v["needed_avoidance_at_window_start_pct"] <= 5
        assert v["needed_avoidance_at_last_viable_pct"] <= 20

    def test_the_window_ends_where_the_last_second_cannot_be_reacted_to(self):
        v = only_death(run(attrition_lines()))["verdict"]
        assert v["last_viable_secs_before_death"] >= survival.MIN_REACTION_SECONDS

    def test_burst_from_full_hp_is_anticipatory_not_reactive(self):
        # Only foreknowledge of the big hit could have saved them: HP looked fine until it landed.
        v = only_death(run(burst_lines()))["verdict"]
        assert v["kind"] == "anticipatory"
        assert v["last_viable_secs_before_death"] == 1.5

    def test_a_real_save_is_graded_savable_not_near_miss(self):
        # Overkill of ~200k on a final 400k hit: ~1/3 of what remained had to be avoided.
        lines = [dmg(0, "Ana", "Poke", 1000, 399000), dmg(6, "Ana", "Poke", 1000, 398000),
                 dmg(8, "Ana", "Hit", 200000, 198000), dmg(9, "Ana", "Hit", 400000, 0), death(9, "Ana")]
        v = only_death(run(lines))["verdict"]
        assert v["kind"] in ("window", "anticipatory")
        assert v["margin"] == "savable"
        assert 15 < v["needed_avoidance_at_last_viable_pct"] <= 50

    def test_a_hair_short_death_is_graded_near_miss(self):
        # 400k of HP, 410k of damage still to come at the last realistic moment: ~2% short.
        lines = [dmg(0, "Ana", "Poke", 1000, 399000), dmg(6, "Ana", "Poke", 1000, 398000),
                 dmg(8, "Ana", "Hit", 200000, 198000), dmg(9, "Ana", "Hit", 210000, 0), death(9, "Ana")]
        v = only_death(run(lines))["verdict"]
        assert v["margin"] == "near_miss"

    def test_no_window_when_the_overkill_dwarfs_what_is_left(self):
        lines = [dmg(0, "Ana", "Poke", 5000, 395000), dmg(1, "Ana", "Crush", 350000, 45000),
                 dmg(2, "Ana", "Crush", 600000, 0), death(2, "Ana")]
        assert only_death(run(lines))["verdict"]["kind"] == "none"

    def test_raised_and_killed_again_within_a_second_is_late_not_a_window(self):
        # The only readable moments are after the revive, inside the reaction floor.
        lines = [dmg(0, "Ana", "Old", 399000, 1000), death(1, "Ana"), revive(8.8, "Ana"),
                 dmg(9.0, "Ana", "Hit", 90000, 10000), dmg(9.5, "Ana", "Hit", 12000, 0), death(9.5, "Ana")]
        v = run(lines)["deaths"][1]["verdict"]
        assert v["kind"] == "late"
        assert v["last_viable_secs_before_death"] < survival.MIN_REACTION_SECONDS

    def test_healing_that_landed_counts_in_the_arithmetic(self):
        # Same damage, but a big heal after tick t=2 means less avoidance was needed.
        base = [dmg(0, "Ana", "Hit", 100000, 300000), dmg(2, "Ana", "Hit", 100000, 200000),
                dmg(4, "Ana", "Hit", 200000, 0)]
        without = run(base + [death(4, "Ana")])
        with_heal = run(base[:2] + [heal(3, "Ana", 60000, 260000)] + base[2:] + [death(4, "Ana")])
        n = lambda r: next(c for c in only_death(r)["verdict"]["needed_avoidance_curve"]
                           if c["secs_before_death"] == 4.0 or c["secs_before_death"] == 2.0)["needed_avoidance_pct"]
        assert n(with_heal) <= n(without)

    def test_the_curve_is_bounded_and_ordered(self):
        v = only_death(run(attrition_lines()))["verdict"]
        c = v["needed_avoidance_curve"]
        assert 2 <= len(c) <= 12
        assert all(0 <= x["needed_avoidance_pct"] <= 100 for x in c)
        assert [x["secs_before_death"] for x in c] == sorted((x["secs_before_death"] for x in c), reverse=True)

    def test_confidence_drops_with_sparse_readings(self):
        # Two readings in the last 10s (plus one far back) is thin evidence.
        lines = [dmg(0, "Ana", "Poke", 1000, 399000), dmg(11, "Ana", "Hit", 398000, 1000),
                 dmg(12, "Ana", "Hit", 5000, 0), death(12, "Ana")]
        assert only_death(run(lines))["verdict"]["confidence"] == "low"
        assert only_death(run(attrition_lines()))["verdict"]["confidence"] == "high"

    def test_everything_is_labelled_as_an_estimate(self):
        r = run(burst_lines())
        assert "not as a verdict" in r["note"]
        assert r["heuristics"]["realistic_avoidance"] == survival.REALISTIC_AVOIDANCE


class TestEvidence:
    def test_a_trailing_tick_is_flagged_as_not_the_cause(self):
        lines = [dmg(k, "Ana", "Suffering", 40000, HPMAX - 40000 * (k + 1)) for k in range(0, 9)]
        lines += [dmg(9, "Ana", "Slap", 2000, 0), death(9, "Ana")]
        e = only_death(run(lines))["evidence"]
        assert e["killing_blow"] == "Slap" and e["dominant_ability"] == "Suffering"
        assert e["killing_blow_is_misleading"] is True

    def test_a_real_killing_blow_is_not_flagged(self):
        e = only_death(run(burst_lines()))["evidence"]
        assert e["killing_blow"] == "Obliterate"
        assert e["killing_blow_is_misleading"] is False

    def test_top_abilities_carry_shares(self):
        top = only_death(run(burst_lines()))["evidence"]["top_abilities"]
        assert top[0]["ability"] == "Obliterate"
        assert abs(sum(t["share"] for t in top) - 1.0) < 0.05


class TestTools:
    def lines(self):
        base = 100.0
        return ([cast(0, "Ana", "Force Shroud"), cast(0.5, "Ana", "Invincible"),
                 cast(base + 10, "Ana", "Energy Shield")] + attrition_lines(base=base))

    def test_available_burned_and_used_are_told_apart(self):
        tools = only_death(run(self.lines()))["tools"]
        avail = {t["ability"] for t in tools["available_at_last_window"]}
        assert "Force Shroud" in avail                    # cast 120s ago, 60s cooldown
        assert "Invincible" not in avail                  # 180s cooldown, only ~120s ago
        assert "Energy Shield" not in avail                # cast inside the window, 120s cooldown
        assert "Energy Shield" in tools["used_in_lookback"]
        assert all(e["ownership"]["basis"] == "seen_cast" for e in tools["available_at_last_window"])
        assert tools["class"] is None and tools["tracked"] is None      # no profile: nothing else claimed

    def test_a_tool_never_seen_cast_is_not_claimed(self):
        tools = only_death(run(attrition_lines()))["tools"]
        assert tools["available_at_last_window"] == []

    def test_no_tools_block_without_a_window(self):
        lines = [dmg(0, "Ana", "Poke", 5000, 395000), dmg(1, "Ana", "Crush", 350000, 45000),
                 dmg(2, "Ana", "Crush", 600000, 0), death(2, "Ana")]
        assert "tools" not in only_death(run(lines))


# ------------------------------------------------------------- pull-level ranking
ROSTER = ["Ana", "Bo", "Cy", "Di", "Ed", "Fy", "Gus", "Hal"]


def pull(deaths, revives=(), extra=()):
    """8-player pull: one damage tick on everyone (so all are in the roster),
    then the given (sec, name) deaths and (sec, name) revives."""
    lines = [dmg(0, n, "Poke", 1000, HPMAX - 1000) for n in ROSTER]
    for sec, who in deaths:
        lines.append(dmg(sec, who, "Crush", HPMAX, 0))
        lines.append(death(sec, who))
    lines += [revive(sec, who) for sec, who in revives]
    lines += list(extra)
    return lines


class TestConsequences:
    SEQ = [(100, "Ana"), (103, "Bo"), (130, "Cy"), (140, "Di"), (150, "Ed"), (155, "Fy")]

    def labels(self, r):
        return [(d["victim"], d["consequence"]) for d in r["deaths"]]

    def test_wipe_ranks_first_chain_contributing_then_cascade(self):
        r = run(pull(self.SEQ), "wipe")
        assert r["roster_size"] == 8
        assert self.labels(r) == [("Ana", "first"), ("Bo", "chain"), ("Cy", "contributing"),
                                  ("Di", "contributing"), ("Ed", "cascade"), ("Fy", "cascade")]
        assert r["collapse_at"] == 140.0                      # 4th of 8 dead at once

    def test_summary_counts_only_the_deaths_that_mattered(self):
        s = run(pull(self.SEQ), "wipe")["summary"]
        assert s["total_deaths"] == 6 and s["decisive_deaths"] == 4
        assert s["by_consequence"]["cascade"] == 2
        assert s["first_death"]["victim"] == "Ana"

    def test_a_revive_delays_the_collapse(self):
        # Ana is raised at t=105, so Bo/Cy/Di/Ed (not Ana) are the four dead at t=150.
        r = run(pull(self.SEQ, revives=[(105, "Ana")]), "wipe")
        assert r["collapse_at"] == 150.0
        assert dict(self.labels(r))["Ed"] == "contributing"
        assert dict(self.labels(r))["Fy"] == "cascade"

    def test_a_kill_means_every_death_was_survived(self):
        r = run(pull(self.SEQ[:3]), "kill")
        assert {d["consequence"] for d in r["deaths"]} == {"survived_pull"}
        assert r["collapse_at"] is None

    def test_no_collapse_when_few_die(self):
        r = run(pull([(100, "Ana"), (160, "Bo")]), "wipe")
        assert r["collapse_at"] is None
        assert self.labels(r) == [("Ana", "first"), ("Bo", "contributing")]

    def test_a_death_after_a_revive_only_sees_damage_since_the_revive(self):
        lines = ([dmg(0, "Ana", "Old", 300000, 100000), dmg(1, "Ana", "Old", 100000, 0), death(1, "Ana"),
                  revive(20, "Ana")]
                 + [dmg(21 + k, "Ana", "New", 1000, 99000 - 1000 * k) for k in range(5)]
                 + [dmg(30, "Ana", "New", 99000, 0), death(30, "Ana")])
        second = run(lines)["deaths"][1]
        names = {t["ability"] for t in second["evidence"]["top_abilities"]}
        assert names == {"New"}

    def test_companions_and_npcs_are_not_counted_as_players(self):
        companion = ("[00:01:00.000] [Boss {4001}:5|(0,0,0,0)|(1000000/1000000)] "
                     "[@Ana#1/Amity {4676600910053376}:3879|(0,0,0,0)|(0/300000)] [] "
                     "[Event {836045448945472}: Death {836045448945493}]")
        npc = ("[00:01:00.000] [@Ana#1|(0,0,0,0)|(400000/400000)] "
               "[Grunt {4130}:77|(0,0,0,0)|(0/5000)] [] [Event {836045448945472}: Death {836045448945493}]")
        r = run(pull([]) + [companion, npc])
        assert r["deaths"] == []

    def test_no_events_is_an_empty_report(self):
        r = analyze_survival_events([], "wipe")
        assert r["deaths"] == [] and r["summary"]["total_deaths"] == 0


class TestPostKill:
    """Tyth's arena drops ~7s after the kill: 11 of 14 deaths on a kill, all falls."""

    def lines(self):
        # Ana dies mid-fight (t=20); the boss dies at t=60; five fall at t=67.
        mid = [dmg(0, n, "Poke", 1000, HPMAX - 1000) for n in ROSTER]
        mid += [dmg(20, "Ana", "Crush", HPMAX, 0), death(20, "Ana")]
        mid += [boss_death(60)]
        for n in ("Bo", "Cy", "Di", "Ed", "Fy"):
            mid += [fall(67, n, 400000), death(67, n)]
        return mid

    def test_deaths_after_the_boss_dies_are_post_kill(self):
        r = run(self.lines(), "kill", ["Boss"])
        by = {d["victim"]: d["consequence"] for d in r["deaths"]}
        assert by["Ana"] == "survived_pull"
        assert {by[n] for n in ("Bo", "Cy", "Di", "Ed", "Fy")} == {"post_kill"}
        assert r["kill_at"] == 60.0

    def test_post_kill_deaths_are_counted_apart_and_not_decisive(self):
        s = run(self.lines(), "kill", ["Boss"])["summary"]
        assert s["total_deaths"] == 6 and s["post_kill_deaths"] == 5
        assert s["by_consequence"] == {"survived_pull": 1, "post_kill": 5}
        assert s["decisive_deaths"] == 0
        assert s["first_death"]["victim"] == "Ana"

    def test_without_kill_names_nothing_is_tagged(self):
        r = run(self.lines(), "kill")
        assert r["kill_at"] is None
        assert {d["consequence"] for d in r["deaths"]} == {"survived_pull"}

    def test_a_boss_that_dies_more_than_once_is_killed_at_its_last_death(self):
        # Styrak dies in phases (real kills: 51s and 95s). A raid death between
        # the two is still part of the fight.
        lines = self.lines()[:-10] + [boss_death(30), dmg(40, "Gus", "Crush", HPMAX, 0), death(40, "Gus"),
                                      boss_death(60)]
        r = run(lines, "kill", ["Boss"])
        assert r["kill_at"] == 60.0
        assert {d["victim"]: d["consequence"] for d in r["deaths"]}["Gus"] == "survived_pull"

    def test_a_boss_that_never_dies_tags_nothing(self):
        lines = [l for l in self.lines() if "Boss {4001}:5|(0,0,0,0)|(0/1000000)" not in l or "Death" not in l]
        assert run(lines, "kill", ["Boss"])["kill_at"] is None

    def test_every_kill_entity_must_die(self):
        # A two-boss encounter: killing only one of them is not a kill yet.
        lines = self.lines() + [boss_death(70, "Other")]
        r = run(lines, "kill", ["Boss", "Other"])
        assert r["kill_at"] == 70.0                      # the LAST of them
        assert {d["victim"]: d["consequence"] for d in r["deaths"]}["Bo"] == "survived_pull"  # t=67 < 70

    def test_a_death_at_the_same_instant_as_the_kill_is_part_of_the_pull(self):
        lines = [dmg(0, n, "Poke", 1000, HPMAX - 1000) for n in ROSTER]
        lines += [dmg(60, "Ana", "Crush", HPMAX, 0), death(60, "Ana"), boss_death(60)]
        assert run(lines, "kill", ["Boss"])["deaths"][0]["consequence"] == "survived_pull"

    def test_a_wipe_ignores_kill_names(self):
        r = run(pull([(100, "Ana"), (103, "Bo")]), "wipe", ["Boss"])
        assert r["kill_at"] is None
        assert [d["consequence"] for d in r["deaths"]] == ["first", "chain"]

    def test_all_deaths_post_kill_leaves_no_first_death(self):
        lines = [dmg(0, n, "Poke", 1000, HPMAX - 1000) for n in ROSTER] + [boss_death(10),
                 fall(15, "Ana", 400000), death(15, "Ana")]
        s = run(lines, "kill", ["Boss"])["summary"]
        assert s["first_death"] is None and s["post_kill_deaths"] == 1


class TestPlumbing:
    def test_midnight_rollover_keeps_time_monotonic(self):
        ev = [parse_line(dmg(0, "Ana", "x", 1, 1).replace("00:00:00.000", "23:59:58.000")),
              parse_line(dmg(0, "Ana", "x", 1, 1).replace("00:00:00.000", "00:00:02.000"))]
        assert _times(ev) == [0.0, 4.0]

    def test_a_kill_from_a_log_file_resolves_the_boss_requirement_itself(self, tmp_path):
        """analyze_survival looks up what the recognised boss needs to die."""
        from analysis import survival as s
        calls = []
        orig = s._recognised_kill_names
        s._recognised_kill_names = lambda ev: calls.append(1) or (["Boss"], None)
        try:
            log = tmp_path / "combat_test.txt"
            log.write_text(chr(10).join(TestPostKill().lines()) + chr(10), encoding="utf-8")
            r = s.analyze_survival(str(log), None, None, "kill", loadouts=None)
            wipe = s.analyze_survival(str(log), None, None, "wipe", loadouts=None)
        finally:
            s._recognised_kill_names = orig
        assert r["kill_at"] == 60.0 and len(calls) == 1      # looked up for the kill only
        assert wipe["kill_at"] is None

    def test_reads_an_encounter_from_a_log_file(self, tmp_path):
        log = tmp_path / "combat_test.txt"
        log.write_text("\n".join(burst_lines()) + "\n", encoding="utf-8")
        r = analyze_survival(str(log), None, None, "wipe", loadouts=None)
        assert r["deaths"][0]["class"] == "burst"

    def test_output_is_json_serialisable(self):
        import json
        json.dumps(run(pull(TestConsequences.SEQ), "wipe"))
