"""
analysis/log_view.py

A searchable, paged view of one pull's raw events -- "what actually happened
at 3:25" without opening a multi-hundred-megabyte log in a text editor. Like
the other Deep Dive views it re-reads the pull's own (file, start_line,
end_line) range on demand and stores nothing.

Rows are parsed events (time since the pull started, who, to whom, which
ability, what effect, the damage/heal amount), not raw text, so they can be
filtered by kind and by every word of a free-text search.
"""
from typing import List, Optional

from analysis.events import load_encounter_events
from log_merger import LogClock

KINDS = ("damage", "heal", "cast", "effect", "death", "other")
MAX_LIMIT = 500


def event_kind(ev) -> str:
    if ev.is_death:
        return "death"
    if ev.is_damage:
        return "damage"
    if ev.is_heal:
        return "heal"
    if ev.is_ability_activate:
        return "cast"
    if (ev.effect_type or "").replace(" ", "").lower() in ("applyeffect", "removeeffect", "modifycharges"):
        return "effect"
    return "other"


def _haystack(ev) -> str:
    return " ".join(filter(None, [ev.source, ev.target, ev.ability, ev.effect_type,
                                  ev.effect_name])).lower()


def compute_log_page(events, q: str = "", kind: str = "", offset: int = 0, limit: int = 200) -> dict:
    """Pure core (takes parsed events). `q` is split on whitespace and EVERY
    term must appear somewhere in source/target/ability/effect, in any
    order; `kind` (one of KINDS, or '') narrows further."""
    terms = [t for t in (q or "").lower().split() if t]
    kind = kind if kind in KINDS else ""
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), MAX_LIMIT))

    clock = LogClock()
    t0: Optional[float] = None
    matched = 0
    rows: List[dict] = []
    for ev in events:
        t = clock(ev.timestamp or "")
        if t0 is None:
            t0 = t
        k = event_kind(ev)
        if kind and k != kind:
            continue
        if terms:
            hay = _haystack(ev)
            if not all(term in hay for term in terms):
                continue
        matched += 1
        if matched <= offset or len(rows) >= limit:
            continue
        has_amount = k in ("damage", "heal")
        rows.append({
            "t": round(t - t0, 2),
            "time": ev.timestamp,
            "kind": k,
            "source": ev.source,
            "target": ev.target,
            "ability": ev.ability,
            "effect": ev.effect_name or ev.effect_type,
            "amount": round(ev.amount) if has_amount and ev.amount else None,
            "crit": bool(has_amount and ev.is_critical),
            "line": ev.line_number,
        })
    return {"total": matched, "offset": offset, "limit": limit, "rows": rows}


def build_log_page(path: str, start_line: Optional[int], end_line: Optional[int],
                   q: str = "", kind: str = "", offset: int = 0, limit: int = 200) -> dict:
    return compute_log_page(load_encounter_events(path, start_line, end_line), q, kind, offset, limit)
