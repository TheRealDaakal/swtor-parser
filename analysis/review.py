"""
analysis/review.py

The post-wipe review: one pull's survival report turned into what a player
wants to read in the minutes after a wipe -- a headline, the decisive deaths in
plain words, what was and wasn't available, and which of it keeps happening.

survival.py computes; this module phrases and orders. The wording lives here,
not in the web UI, so it is tested like any other logic and the UI only lays
out finished text. Names pass through `alias`, so the same review can be shown
with real names or anonymised for sharing, with no name leaking into a
sentence.

Nothing here is a verdict. Every sentence says what the log shows or what the
numbers allowed, and the ones about tools say "off cooldown and not pressed",
never "should have".
"""
from typing import Callable, List, Optional

from analysis import patterns
from analysis.survival import ESTIMATE_NOTE, NEAR_MISS_AVOIDANCE

DECISIVE = ("first", "chain", "contributing")
STRIP_LEAD_SECONDS = 15.0     # how much of the run-up to the first death the strip shows
STRIP_TAIL_SECONDS = 8.0
MAX_SEEN_BEFORE = 6
# The strip's drawing area and label size, in the SVG's own units (web_ui/app.js
# reviewStripSvg draws 640 wide, axis from 10 to 630, names at 10.5px). Widths
# are estimates, so labels keep a gap between them.
STRIP_LEFT, STRIP_RIGHT = 10.0, 630.0
STRIP_CHAR_WIDTH = 6.2
STRIP_LABEL_GAP = 8.0

GLOSS = (f"Savable means avoiding more than {NEAR_MISS_AVOIDANCE:.0%} of the damage still to come was "
         f"needed; near miss means {NEAR_MISS_AVOIDANCE:.0%} or less would have done. "
         "Either way the numbers allowed it, not that it was easy.")

CLASS_LABELS = {"burst": "burst", "building": "built up", "attrition": "attrition", "environment": "environment"}


class Aliaser:
    """Stable 'Player N' names, numbered in the order they are first asked for."""

    def __init__(self):
        self._names: dict = {}

    def __call__(self, name: str) -> str:
        return self._names.setdefault(name, f"Player {len(self._names) + 1}")


def _secs(x: float) -> str:
    return f"{x:.1f} s"


def _join(items: List[str]) -> str:
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + (" and " if len(items) == 2 else ", and ") + items[-1]


def _verdict(v: dict) -> dict:
    kind, margin, conf = v["kind"], v.get("margin"), v.get("confidence", "low")
    if kind == "window":
        label, tone = ("Near miss", "good") if margin == "near_miss" else ("Savable", "warning")
    elif kind == "anticipatory":
        label, tone = "Needed foresight", "neutral"
    elif kind == "late":
        label, tone = "Window closed", "neutral"
    elif kind == "none":
        label, tone = "No realistic window", "neutral"
    else:
        label, tone = "Not enough data", "neutral"
    return {"kind": kind, "margin": margin, "label": label, "tone": tone, "confidence": conf}


def _window_lines(v: dict) -> List[str]:
    kind = v["kind"]
    if kind in ("window", "anticipatory"):
        last, need = v["last_viable_secs_before_death"], v["needed_avoidance_at_last_viable_pct"]
        lines = [f"Last realistic moment: {_secs(last)} before death, when avoiding about {need}% "
                 "of the damage still to come would have been enough."]
        if v.get("window_span_secs", 0) >= 2:
            lines.append(f"The window opened {_secs(v['earliest_viable_secs_before_death'])} out, "
                         f"at about {v['needed_avoidance_at_window_start_pct']}%.")
        if kind == "anticipatory":
            lines.append("HP still looked healthy then, so only knowing the mechanic was coming would have used it.")
        return lines
    if kind == "late":
        return [f"A window existed but closed {_secs(v['last_viable_secs_before_death'])} before death, "
                "too late to react to."]
    if kind == "none":
        return ["Avoiding more than half of the damage still to come was needed at every point, "
                "more than a personal defensive can do."]
    return ["Too few HP readings in the lead-up to judge."]


def _cause_line(d: dict) -> Optional[str]:
    ev = d["evidence"]
    top = (ev.get("top_abilities") or [None])[0]
    if not top:
        return None
    share = f"{round(100 * top['share'])}% of the damage in the last 20 s"
    if ev.get("killing_blow_is_misleading") and ev.get("killing_blow"):
        return f"{top['ability']} did {share}; the killing blow, {ev['killing_blow']}, was only the last tick."
    return f"{top['ability']} did {share}."


def _tools(d: dict) -> dict:
    t = d.get("tools") or {}
    cls = (t.get("class") or {}).get("advanced_class")
    if not t or not cls:
        return {"lines": [], "unused": [], "untracked": False}
    if t.get("tracked") is False:
        return {"lines": [f"Defensives aren't tracked for {cls} yet, so this can't say what was available."],
                "unused": [], "untracked": True}
    if t.get("tracked") is None and not (t.get("available_at_last_window") or t.get("burned")):
        # Too few players of this class in the logs to judge -- not the same
        # as a class with no tracked defensives, which is what this used to say.
        return {"lines": [f"Not enough {cls} players in your log folder yet to say which defensives they have."],
                "unused": [], "untracked": True}
    lines, unused = [], []
    avail = {e["ability"]: e for e in t.get("available_at_last_window", [])}
    for name in t.get("available_unused", []):
        e = avail.get(name)
        unused.append({"ability": name, "basis": e["ownership"]["basis"] if e else None,
                       "evidence": e["ownership"]["evidence"] if e else None})
    if unused:
        lines.append(f"{_join([u['ability'] for u in unused])} {'was' if len(unused) == 1 else 'were'} "
                     "off cooldown and not pressed.")
    if t.get("burned"):
        lines.append(f"Already used: {_join(t['burned'])}.")
    if not lines:
        lines.append("No tracked defensive was known to be available at that point.")
    return {"lines": lines, "unused": unused, "untracked": False}


def _place_labels(strip: dict) -> int:
    """Gives each decisive death's name a row (`lane`, 0 nearest the axis) and
    an x (`label_x`) so no two names overlap and none runs off the edge.
    Deaths seconds apart used to alternate between two rows, which piled four
    names on top of each other when four players died within 5 s. Returns
    how many rows are used."""
    span = max(strip["to_secs"] - strip["from_secs"], 1.0)
    lane_ends: List[float] = []
    for m in strip["markers"]:
        if m["consequence"] not in DECISIVE:
            continue
        x = STRIP_LEFT + (m["t"] - strip["from_secs"]) / span * (STRIP_RIGHT - STRIP_LEFT)
        half = len(str(m["victim"])) * STRIP_CHAR_WIDTH / 2
        x = min(max(x, STRIP_LEFT + half), STRIP_RIGHT - half)
        lane = next((i for i, end in enumerate(lane_ends) if end + STRIP_LABEL_GAP <= x - half), len(lane_ends))
        if lane == len(lane_ends):
            lane_ends.append(x + half)
        else:
            lane_ends[lane] = x + half
        m["lane"], m["label_x"] = lane, round(x, 1)
    return len(lane_ends)


def _card(d: dict, alias: Callable[[str], str]) -> dict:
    v = d["verdict"]
    lines = _window_lines(v)
    cause = _cause_line(d)
    if cause:
        lines.append(cause)
    tools = _tools(d)
    return {
        "victim": alias(d["victim"]), "t": d["t"], "consequence": d["consequence"],
        "class": ((d.get("tools") or {}).get("class") or {}).get("advanced_class"),
        "kind": CLASS_LABELS.get(d["class"]), "verdict": _verdict(v), "lines": lines, "tools": tools,
        "cause": patterns.cause_of(d),
    }


def _headline(report: dict, decisive: List[dict], alias: Callable[[str], str]) -> str:
    first = report["summary"].get("first_death")
    outcome = report["outcome"]
    if not first:
        return "Nobody died in this pull." if not report["deaths"] else "No player deaths counted in this pull."
    d = next((x for x in report["deaths"] if x["victim"] == first["victim"] and x["t"] == first["t"]), None)
    what = f" to {patterns.cause_of(d)}" if d else ""
    s = f"{alias(first['victim'])} died first at {_secs(first['t'])}{what}."
    if outcome == "kill":
        s = f"Kill. {s}"
    later = [x for x in decisive if x["consequence"] != "first"]
    if later:
        span = max(x["t"] for x in later) - first["t"]
        s += f" {len(later)} more decisive death{'s' if len(later) != 1 else ''} followed over {span:.0f} s"
        s += ", then the raid collapsed." if report.get("collapse_at") else "."
    elif report.get("collapse_at"):
        s += " The raid collapsed soon after."
    return s


def _detail(report: dict, decisive: List[dict]) -> str:
    total = len([d for d in report["deaths"] if d["consequence"] != "post_kill"])
    if not total:
        return ""
    parts = [f"{len(decisive)} of {total} deaths were decisive."]
    win = [d for d in decisive if d["verdict"]["kind"] in ("window", "anticipatory")]
    if win:
        needs = [d["verdict"]["needed_avoidance_at_last_viable_pct"] for d in win]
        lasts = [d["verdict"]["last_viable_secs_before_death"] for d in win]
        rng = lambda xs, f: f(min(xs)) if min(xs) == max(xs) else f"{f(min(xs))} to {f(max(xs))}"
        parts.append(f"{len(win)} had a realistic window in the numbers, needing {rng(needs, lambda x: f'{x}%')} "
                     f"of the incoming damage avoided, {rng(lasts, lambda x: f'{x:.1f}')} s before death.")
    cascade = sum(1 for d in report["deaths"] if d["consequence"] in ("cascade", "survived_pull"))
    if cascade:
        parts.append(f"{cascade} fell after the raid was already lost.")
    return " ".join(parts)


def _seen_before(items: List[dict], alias: Callable[[str], str]) -> List[dict]:
    out = []
    for it in items[:MAX_SEEN_BEFORE]:
        if it["kind"] == "first_cause":
            text = (f"{it['ability']} has been the first death in {it['first_deaths']} of "
                    f"{it['of_wipes']} wipes ({it['share']:.0%}).")
        elif it["kind"] == "player":
            text = (f"{alias(it['player'])} has died decisively in {it['died']} of {it['attended']} wipes "
                    f"attended ({it['rate']:.0%}; the raid averages {it['raid_rate']:.0%})")
            text += (f", {it['cause_deaths']} of them to {it['cause']}." if it["cause"] else ".")
        else:
            text = (f"{alias(it['player'])} had {it['tool']} owned and unused in {it['unused']} of "
                    f"{it['of']} decisive deaths.")
        out.append({"kind": it["kind"], "text": text})
    return out


def build_review(report: dict, boss: Optional[str] = None, digests: Optional[List[dict]] = None,
                 alias: Optional[Callable[[str], str]] = None) -> dict:
    """The review for one survival report.

    boss/digests are optional: with both, the pull is matched against the
    boss's recurring patterns; without, that section is simply empty.
    alias: maps a player name to what is shown (default: the name itself)."""
    alias = alias or (lambda n: n)
    deaths = sorted(report["deaths"], key=lambda d: d["t"])
    for d in deaths:                      # fix anonymous numbering to order of death
        alias(d["victim"])
    decisive = [d for d in deaths if d["consequence"] in DECISIVE]
    cards = [_card(d, alias) for d in decisive]

    markers = []
    for d in deaths:
        w = None
        if d["consequence"] in DECISIVE and "last_viable_secs_before_death" in d["verdict"]:
            w = [round(d["t"] - d["verdict"]["last_viable_secs_before_death"], 2), d["t"]]
        markers.append({"victim": alias(d["victim"]), "t": d["t"], "consequence": d["consequence"], "window": w})
    counted = [d for d in deaths if d["consequence"] != "post_kill"]
    if counted:
        lo = max(0.0, counted[0]["t"] - STRIP_LEAD_SECONDS)
        hi = min(report["pull_seconds"], counted[-1]["t"] + STRIP_TAIL_SECONDS)
        strip = {"from_secs": float(int(lo)), "to_secs": float(int(hi) + 1), "markers": markers,
                 "collapse_at": report.get("collapse_at")}
        strip["label_lanes"] = _place_labels(strip)
    else:
        strip = None

    matched = patterns.match_pull(digests, boss, report) if boss and digests else []
    return {
        "outcome": report["outcome"], "boss": boss, "pull_seconds": report["pull_seconds"],
        "roster_size": report["roster_size"], "collapse_at": report.get("collapse_at"),
        "headline": _headline(report, decisive, alias), "detail": _detail(report, decisive),
        "strip": strip, "decisive": cards,
        "cascade": [{"victim": alias(d["victim"]), "t": d["t"], "cause": patterns.cause_of(d)}
                    for d in deaths if d["consequence"] in ("cascade", "survived_pull")],
        "after_kill": [{"victim": alias(d["victim"]), "t": d["t"]} for d in deaths if d["consequence"] == "post_kill"],
        "seen_before": _seen_before(matched, alias),
        "patterns_ready": digests is not None,
        "gloss": GLOSS, "note": ESTIMATE_NOTE,
    }
