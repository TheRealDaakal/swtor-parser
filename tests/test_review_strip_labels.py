"""
The names over the review's death timeline (analysis/review.py _place_labels).

Seen on a real Dread Master Brontes wipe: four players died within 5 s, and
names alternating between two rows piled on top of each other. Positions are
in the SVG's own units (web_ui/app.js reviewStripSvg).
"""
from analysis.review import STRIP_CHAR_WIDTH, STRIP_LABEL_GAP, STRIP_LEFT, STRIP_RIGHT, build_review


def death(victim, t, cons):
    return {"victim": victim, "t": t, "class": "burst", "consequence": cons,
            "verdict": {"kind": "late", "confidence": "high", "last_viable_secs_before_death": 1.0},
            "evidence": {"dominant_ability": "Slam", "killing_blow": "Slam", "killing_blow_is_misleading": False,
                         "top_abilities": [{"ability": "Slam", "total": 1000, "share": 0.8}]},
            "tools": None}


def strip_for(deaths, pull_seconds=400.0):
    rep = {"outcome": "wipe", "roster_size": 8, "pull_seconds": pull_seconds, "collapse_at": None, "deaths": deaths,
           "summary": {"first_death": {"victim": deaths[0]["victim"], "t": deaths[0]["t"]}}}
    return build_review(rep)["strip"]


def boxes(strip):
    out = []
    for m in strip["markers"]:
        if "lane" in m:
            half = len(m["victim"]) * STRIP_CHAR_WIDTH / 2
            out.append((m["lane"], m["label_x"] - half, m["label_x"] + half))
    return out


def assert_no_overlap(strip):
    b = boxes(strip)
    for i, (la, l1, r1) in enumerate(b):
        for lb, l2, r2 in b[i + 1:]:
            if la == lb:
                assert r1 + STRIP_LABEL_GAP <= l2 or r2 + STRIP_LABEL_GAP <= l1, b


def test_the_brontes_wipe_no_longer_stacks_names():
    """The real case: first death at 104 s, a second at 150.6 s, then four inside 5 s."""
    s = strip_for([death("Player 1", 104.0, "first"), death("Player 2", 150.6, "chain"),
                   death("Player 3", 306.6, "chain"), death("Player 4", 308.7, "chain"),
                   death("Player 5", 310.5, "chain"), death("Player 6", 311.8, "chain")])
    assert_no_overlap(s)
    assert s["label_lanes"] == 4


def test_spread_out_deaths_share_one_row():
    s = strip_for([death("Player 1", 100.0, "first"), death("Player 2", 140.0, "chain"),
                   death("Player 3", 180.0, "chain")], pull_seconds=200.0)
    assert {m["lane"] for m in s["markers"] if "lane" in m} == {0}
    assert s["label_lanes"] == 1


def test_names_stay_inside_the_strip():
    s = strip_for([death("A Very Long Character Name", 0.5, "first"),
                   death("Another Long Character Name", 30.0, "chain")], pull_seconds=31.0)
    for _lane, left, right in boxes(s):
        assert STRIP_LEFT - 0.1 <= left and right <= STRIP_RIGHT + 0.1


def test_only_decisive_deaths_get_names():
    s = strip_for([death("Player 1", 100.0, "first"), death("Player 2", 101.0, "cascade")])
    assert [m["victim"] for m in s["markers"] if "lane" in m] == ["Player 1"]


def test_long_real_names_get_more_rows_than_short_ones():
    close = [100.0, 104.0, 108.0]
    short = strip_for([death(f"P{i}", t, "first" if i == 0 else "chain") for i, t in enumerate(close)], 120.0)
    long_ = strip_for([death(f"Somebody Longname{i}", t, "first" if i == 0 else "chain")
                       for i, t in enumerate(close)], 120.0)
    assert_no_overlap(short); assert_no_overlap(long_)
    assert long_["label_lanes"] > short["label_lanes"]
