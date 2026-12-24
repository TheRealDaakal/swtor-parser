"""
analysis/patterns.py

Which deaths keep happening, across pulls?

survival.py explains one pull. This module looks across all of them: the
causes that kill the raid again and again, the players who keep meeting the
same cause, the defensives that keep going unused, and the moments of a fight
where first deaths pile up. Every number carries its denominator ("died
decisively in 11 of the 24 wipes they were in"), because a bare count of 74
says nothing until you know it was out of 74 or out of 740.

Nothing here is a verdict. A repeated unused defensive is a fact about the log
(an owned tool was off cooldown and not pressed), not a judgement that it
should have been pressed -- a healer may reasonably hold Energy Shield for a
later mechanic, and the survival evidence says only that it was available.

How it works
------------
Running survival analysis over a whole corpus takes minutes, so each pull is
reduced to a small DIGEST (a few dozen bytes per death) cached per log file by
size+mtime, like the corpus and loadouts caches. Everything below is computed
from digests in milliseconds. Bump DIGEST_VERSION whenever survival.py changes
what a digest would contain. The unused-tool field depends on loadouts.py,
which learns from every log; a digest is not recomputed when OTHER logs are
added, so a rebuild (force=True) refreshes it.

Thresholds are deliberately low-key: a pattern needs MIN_COUNT occurrences, a
boss needs MIN_WIPES wipes, and a hot window needs both an absolute count and a
share of first deaths -- so small samples produce silence, not noise.
"""
import glob
import json
import os
import time
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from typing import Dict, List, Optional

import storage
from anonymize import is_anonymized_copy

# Also bump when the corpus index's outcomes change (see corpus.CACHE_VERSION):
# digests are keyed on file size+mtime, so a pull that has become a kill would
# otherwise never get its digest. 2: the same five bosses. 3: defensives for six
# more classes, which changes what each death says was available. 4: a pull
# that carries on a fight is joined to it, so pull boundaries moved. 5: no
# phantom resets on a dead boss's body. 6: Uprising bosses recognised.
DIGEST_VERSION = 6
DECISIVE = ("first", "chain", "contributing")

MIN_WIPES = 6              # a boss needs at least this many wipes to be analysed
MIN_COUNT = 3              # a cause / repeat / tool needs at least this many deaths
TOOL_MIN_SHARE = 0.5       # unused in at least this share of a player's decisive deaths
PLAYER_MIN_EXCESS = 0.10   # a player is listed only this far (absolute) above the raid's own rate
HOT_BIN_SECONDS = 10
HOT_MIN_COUNT = 4          # first deaths in one bin...
HOT_MIN_SHARE = 0.15       # ...and this share of all first deaths
UNKNOWN_CAUSE = "(no source logged)"


def _cache_path() -> Path:
    return Path(storage.data_dir()) / "survival_digests.json"


def _file_key(path: str) -> str:
    st = os.stat(path)
    return f"{int(st.st_size)}:{int(st.st_mtime)}"


# ---------------------------------------------------------------- digests
def cause_of(death: dict) -> str:
    """What to call the thing behind a death: the ability that did most of the
    damage in its window, else the last blow, else admit the log named nothing."""
    ev = death["evidence"]
    return ev.get("dominant_ability") or ev.get("killing_blow") or UNKNOWN_CAUSE


def digest(file: str, enc: dict, report: dict, date: Optional[str] = None) -> dict:
    """One pull, reduced to what pattern-finding needs."""
    deaths = []
    for d in report["deaths"]:
        ev = d["evidence"]
        tools = d.get("tools") or {}
        unused = []
        for e in tools.get("available_at_last_window", []):
            if e["ability"] in tools.get("available_unused", []):
                unused.append([e["ability"], e["ownership"]["basis"]])
        deaths.append({
            "v": d["victim"], "t": d["t"], "cls": d["class"], "cons": d.get("consequence"),
            "verdict": d["verdict"]["kind"], "margin": d["verdict"].get("margin"),
            "cause": cause_of(d),
            "blow": ev.get("killing_blow"), "misleading": bool(ev.get("killing_blow_is_misleading")),
            "unused": unused, "has_tools": bool(tools), "ac": (tools.get("class") or {}).get("advanced_class"),
        })
    return {
        "boss": enc.get("boss"), "outcome": enc.get("outcome"), "file": file,
        "line": enc.get("start_line"), "date": date, "seconds": report["pull_seconds"],
        "roster": [p["name"] for p in enc.get("players", [])],
        "collapse_at": report.get("collapse_at"), "deaths": deaths,
    }


def build_digests(index: Optional[dict] = None, loadouts=None, progress=None,
                  force: bool = False) -> List[dict]:
    """Digests for every boss kill/wipe in the corpus, recomputing only files
    whose size/mtime changed since the last build."""
    from analysis import corpus, loadouts as _loadouts, survival
    index = index or corpus.load_index() or corpus.build_index()
    loadouts = loadouts or _loadouts.get()
    cache = {}
    cpath = _cache_path()
    if cpath.exists() and not force:
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8"))
            if raw.get("version") == DIGEST_VERSION:
                cache = raw.get("files", {})
        except (json.JSONDecodeError, OSError):
            cache = {}
    out_files: Dict[str, dict] = {}
    sessions = [s for s in index["sessions"] if s.get("path") and os.path.exists(s["path"])]
    for n, s in enumerate(sessions, 1):
        base = s["file"]
        if progress:
            progress(n, len(sessions), base)
        key = _file_key(s["path"])
        hit = cache.get(base)
        if hit and hit.get("key") == key:
            out_files[base] = hit
            continue
        pulls = []
        for e in s["encounters"]:
            if not e.get("boss") or e.get("outcome") not in ("kill", "wipe"):
                continue
            try:
                r = survival.analyze_survival(s["path"], e["start_line"], e["end_line"],
                                              e["outcome"], loadouts=loadouts)
            except Exception:                   # one bad pull must not lose the corpus
                continue
            pulls.append(digest(base, e, r, s.get("date")))
        out_files[base] = {"key": key, "pulls": pulls}
    try:
        cpath.write_text(json.dumps({"version": DIGEST_VERSION, "built_at": time.time(),
                                     "files": out_files}), encoding="utf-8")
    except OSError:
        pass
    return [p for f in out_files.values() for p in f["pulls"]]


def load_digests() -> Optional[List[dict]]:
    """Cached digests without building; None if never built."""
    cpath = _cache_path()
    if not cpath.exists():
        return None
    try:
        raw = json.loads(cpath.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if raw.get("version") != DIGEST_VERSION:
        return None
    return [p for name, f in raw.get("files", {}).items() if not is_anonymized_copy(name)
            for p in f["pulls"]]


# --------------------------------------------------------------- patterns
def _decisive(pull):
    return [d for d in pull["deaths"] if d["cons"] in DECISIVE]


def _causes(wipes: List[dict]) -> List[dict]:
    rows: Dict[str, dict] = {}
    n_first = sum(1 for w in wipes for d in w["deaths"] if d["cons"] == "first")
    total_dec = sum(len(_decisive(w)) for w in wipes)
    for i, w in enumerate(wipes):
        for d in _decisive(w):
            r = rows.setdefault(d["cause"], {"ability": d["cause"], "decisive_deaths": 0, "first_deaths": 0,
                                             "pulls": set(), "times": [], "classes": Counter()})
            r["decisive_deaths"] += 1
            r["first_deaths"] += d["cons"] == "first"
            r["pulls"].add(i)
            r["times"].append(d["t"])
            r["classes"][d["cls"]] += 1
    out = []
    for r in rows.values():
        if r["decisive_deaths"] < MIN_COUNT:
            continue
        out.append({
            "ability": r["ability"], "decisive_deaths": r["decisive_deaths"],
            "share_of_decisive": round(r["decisive_deaths"] / total_dec, 3) if total_dec else 0.0,
            "first_deaths": r["first_deaths"],
            "share_of_first_deaths": round(r["first_deaths"] / n_first, 3) if n_first else 0.0,
            "pulls_affected": len(r["pulls"]), "of_wipes": len(wipes),
            "median_secs_into_pull": round(median(r["times"]), 1),
            "classes": dict(r["classes"].most_common()),
        })
    out.sort(key=lambda r: (-r["decisive_deaths"], r["ability"]))
    return out[:10]


def _players(wipes: List[dict], raid_rate: float) -> List[dict]:
    """Players who die decisively noticeably MORE than the raid does. Without
    the baseline this is just a list of whoever attended the most wipes: on
    Styrak a typical raider dies decisively in 54% of the wipes they attend,
    so 50% is below average, not a pattern."""
    attended: Counter = Counter()
    rows: Dict[str, dict] = {}
    for w in wipes:
        for name in set(w["roster"]):
            attended[name] += 1
        seen = set()
        for d in _decisive(w):
            r = rows.setdefault(d["v"], {"decisive": 0, "pulls": set(), "first": 0, "causes": Counter()})
            r["decisive"] += 1
            r["first"] += d["cons"] == "first"
            r["causes"][d["cause"]] += 1
            r["pulls"].add(id(w))
    out = []
    for name, r in rows.items():
        n = attended.get(name) or len(r["pulls"])
        cause, k = r["causes"].most_common(1)[0]
        rate = len(r["pulls"]) / n
        if len(r["pulls"]) < MIN_COUNT or n < MIN_WIPES or rate < raid_rate + PLAYER_MIN_EXCESS:
            continue
        out.append({
            "player": name, "wipes_attended": n, "wipes_died_decisively": len(r["pulls"]),
            "rate": round(rate, 3), "above_raid": round(rate - raid_rate, 3), "first_deaths": r["first"],
            "top_cause": cause if k >= MIN_COUNT else None,
            "top_cause_deaths": k if k >= MIN_COUNT else None,
        })
    out.sort(key=lambda r: (-r["above_raid"], -r["wipes_died_decisively"], r["player"]))
    return out[:10]


def _raid_rate(wipes: List[dict]) -> float:
    """How often a typical raider dies decisively in a wipe they attend: the
    baseline that makes one player's rate readable."""
    died = sum(len({d["v"] for d in _decisive(w)}) for w in wipes)
    seats = sum(len(set(w["roster"])) for w in wipes)
    return round(died / seats, 3) if seats else 0.0


def _unused_tools(wipes: List[dict]) -> List[dict]:
    dec_with_tools: Counter = Counter()
    hits: Dict[tuple, dict] = {}
    for w in wipes:
        for d in _decisive(w):
            if not d["has_tools"]:
                continue
            dec_with_tools[d["v"]] += 1
            for tool, basis in d["unused"]:
                h = hits.setdefault((d["v"], tool), {"n": 0, "basis": Counter()})
                h["n"] += 1
                h["basis"][basis] += 1
    out = []
    for (player, tool), h in hits.items():
        of = dec_with_tools[player]
        if h["n"] >= MIN_COUNT + 1 and h["n"] / of >= TOOL_MIN_SHARE:
            out.append({"player": player, "tool": tool, "decisive_deaths_unused": h["n"],
                        "of_decisive_deaths": of, "share": round(h["n"] / of, 3),
                        "evidence": dict(h["basis"].most_common())})
    out.sort(key=lambda r: (-r["decisive_deaths_unused"], r["player"], r["tool"]))
    return out[:10]


def _hot_windows(wipes: List[dict]) -> List[dict]:
    firsts = [d for w in wipes for d in w["deaths"] if d["cons"] == "first"]
    if not firsts:
        return []
    bins: Dict[int, List[dict]] = defaultdict(list)
    for d in firsts:
        bins[int(d["t"] // HOT_BIN_SECONDS)].append(d)
    out = []
    for b, ds in bins.items():
        if len(ds) >= HOT_MIN_COUNT and len(ds) / len(firsts) >= HOT_MIN_SHARE:
            cause, k = Counter(d["cause"] for d in ds).most_common(1)[0]
            out.append({"from_secs": b * HOT_BIN_SECONDS, "to_secs": (b + 1) * HOT_BIN_SECONDS,
                        "first_deaths": len(ds), "share_of_first_deaths": round(len(ds) / len(firsts), 3),
                        "top_cause": cause, "top_cause_deaths": k})
    out.sort(key=lambda r: -r["first_deaths"])
    return out


def boss_patterns(digests: List[dict], boss: str, min_wipes: int = MIN_WIPES) -> Optional[dict]:
    """Everything recurring about how this boss wipes the raid, or None when
    there are too few wipes to say anything."""
    pulls = [p for p in digests if p["boss"] == boss]
    wipes = [p for p in pulls if p["outcome"] == "wipe" and p["deaths"]]
    if len(wipes) < min_wipes:
        return None
    raid_rate = _raid_rate(wipes)
    return {
        "boss": boss, "pulls": len(pulls), "wipes": len(wipes),
        "kills": sum(1 for p in pulls if p["outcome"] == "kill"),
        "causes": _causes(wipes), "players": _players(wipes, raid_rate), "raid_rate": raid_rate,
        "unused_tools": _unused_tools(wipes), "hot_windows": _hot_windows(wipes),
        "note": ("Counts of what the logs show, each against its denominator. An unused "
                 "defensive was owned and off cooldown, not necessarily one that should "
                 "have been pressed."),
    }


def match_pull(digests: List[dict], boss: str, report: dict, min_wipes: int = MIN_WIPES) -> List[dict]:
    """Which of this boss's recurring patterns THIS pull is an instance of.

    Returns structured items (kind: first_cause | player | tool), each with the
    counts and denominators behind it, for the review screen to word. Empty
    when the boss has too few wipes, or nothing in this pull is a pattern."""
    bp = boss_patterns(digests, boss, min_wipes) if digests else None
    if not bp:
        return []
    decisive = [d for d in report["deaths"] if d.get("consequence") in DECISIVE]
    out: List[dict] = []
    first = next((d for d in decisive if d["consequence"] == "first"), None)
    if first:
        cause = cause_of(first)
        c = next((c for c in bp["causes"] if c["ability"] == cause and c["first_deaths"] >= MIN_COUNT), None)
        if c:
            out.append({"kind": "first_cause", "ability": cause, "first_deaths": c["first_deaths"],
                        "of_wipes": bp["wipes"], "share": c["share_of_first_deaths"]})
    seen = set()
    for d in decisive:
        p = next((p for p in bp["players"] if p["player"] == d["victim"]), None)
        if p and p["player"] not in seen:
            seen.add(p["player"])
            out.append({"kind": "player", "player": p["player"], "died": p["wipes_died_decisively"],
                        "attended": p["wipes_attended"], "rate": p["rate"], "raid_rate": bp["raid_rate"],
                        "cause": p["top_cause"], "cause_deaths": p["top_cause_deaths"]})
    unused_now = {(d["victim"], tool) for d in decisive
                  for tool in ((d.get("tools") or {}).get("available_unused") or [])}
    for u in bp["unused_tools"]:
        if (u["player"], u["tool"]) in unused_now:
            out.append({"kind": "tool", "player": u["player"], "tool": u["tool"],
                        "unused": u["decisive_deaths_unused"], "of": u["of_decisive_deaths"]})
    return out


def alias_report(report: dict, alias) -> dict:
    """A copy of a boss_patterns report with every player name passed through
    `alias` (e.g. review.Aliaser), for sharing. Numbered in the order the
    names appear: the players standing out most come first."""
    out = dict(report)
    out["players"] = [dict(p, player=alias(p["player"])) for p in report["players"]]
    out["unused_tools"] = [dict(u, player=alias(u["player"])) for u in report["unused_tools"]]
    return out


def all_patterns(digests: List[dict], min_wipes: int = MIN_WIPES) -> List[dict]:
    """boss_patterns for every boss with enough wipes, most-wiped first."""
    by = Counter(p["boss"] for p in digests if p["outcome"] == "wipe")
    out = [boss_patterns(digests, b, min_wipes) for b, _ in by.most_common()]
    return [r for r in out if r]


# -------------------------------------------------------------- text report
def render(report: dict) -> str:
    L = [f"{report['boss']}: {report['wipes']} wipes, {report['kills']} kills"]
    if report["causes"]:
        L.append("  What keeps killing the raid (decisive deaths):")
        for c in report["causes"][:6]:
            L.append(f"    {c['ability']:<28} {c['decisive_deaths']:>3} deaths in {c['pulls_affected']}/{c['of_wipes']} wipes"
                     f"  | first death in {c['first_deaths']} ({c['share_of_first_deaths']:.0%}), usually ~{c['median_secs_into_pull']:.0f}s in")
    if report["hot_windows"]:
        L.append("  Moments where first deaths pile up:")
        for h in report["hot_windows"][:3]:
            L.append(f"    {h['from_secs']}-{h['to_secs']}s: {h['first_deaths']} first deaths "
                     f"({h['share_of_first_deaths']:.0%}), mostly {h['top_cause']} ({h['top_cause_deaths']})")
    if report["players"]:
        L.append(f"  Dying decisively more than the raid (a typical raider: {report['raid_rate']:.0%} of the wipes they attend):")
        for p in report["players"][:5]:
            cause = f", {p['top_cause_deaths']}x to {p['top_cause']}" if p["top_cause"] else ""
            L.append(f"    {p['player']:<22} {p['wipes_died_decisively']}/{p['wipes_attended']} wipes "
                     f"({p['rate']:.0%}), first {p['first_deaths']}x{cause}")
    if report["unused_tools"]:
        L.append("  Owned, available and unused at the last viable moment:")
        for u in report["unused_tools"][:5]:
            L.append(f"    {u['player']:<22} {u['tool']:<18} {u['decisive_deaths_unused']}/{u['of_decisive_deaths']} decisive deaths")
    return "\n".join(L)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Recurring death patterns across your logs.")
    ap.add_argument("boss", nargs="?", help="boss name (default: every boss with enough wipes)")
    ap.add_argument("--rebuild", action="store_true", help="recompute every digest")
    a = ap.parse_args(argv)
    digests = None if a.rebuild else load_digests()
    if digests is None:
        print("Building survival digests (a few minutes the first time)...", flush=True)
        digests = build_digests(force=a.rebuild)
    reports = [boss_patterns(digests, a.boss)] if a.boss else all_patterns(digests)
    reports = [r for r in reports if r]
    if not reports:
        print(f"Not enough wipes to find patterns (need {MIN_WIPES}).")
        return 1
    print("\n\n".join(render(r) for r in reports))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
