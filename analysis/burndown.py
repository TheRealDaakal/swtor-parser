"""
analysis/burndown.py

Boss HP against time for one pull, so several pulls of the same boss can be
laid over each other: "this pull got it to 23% by 4:10, the last one only to
41%". The log records the target's HP on every line that names it, so the
curve falls straight out of events we already re-read for Deep Dive -- no new
data, nothing stored.

The "boss" is whichever non-player entity has the biggest HP pool in the pull
(at least MIN_BOSS_HP, so a trash pull yields no curve instead of a misleading
one for an add). Adds' own HP is ignored; only the boss entity is followed.
Series are sampled once per whole second (the last value seen in that second)
and runs of identical values are collapsed, so a 700 s pull is a few hundred
points, not one per log line.
"""
from typing import Dict, List, Optional

from analysis.events import load_encounter_events
from log_merger import LogClock

MIN_BOSS_HP = 1_000_000


def primary_entity(events) -> Optional[str]:
    biggest: Dict[str, float] = {}
    for ev in events:
        if ev.target and not ev.target_is_player and ev.hp_max and ev.hp_max >= MIN_BOSS_HP:
            if ev.hp_max > biggest.get(ev.target, 0.0):
                biggest[ev.target] = ev.hp_max
    if not biggest:
        return None
    return max(biggest.items(), key=lambda kv: (kv[1], kv[0]))[0]


def compute_burndown(events, entity: Optional[str] = None) -> dict:
    """Pure core. `entity` pins which enemy to follow (so every pull in an
    overlay follows the same boss); default is primary_entity()."""
    entity = entity or primary_entity(events)
    if not entity:
        return {"entity": None, "duration": 0.0, "end": 0.0, "series": [], "lowest_pct": None}
    clock = LogClock()
    t0: Optional[float] = None
    last_t = 0.0
    per_second: Dict[int, float] = {}
    for ev in events:
        t = clock(ev.timestamp or "")
        if t0 is None:
            t0 = t
        last_t = t
        if ev.target == entity and ev.hp_max and ev.hp_current is not None:
            per_second[int(t - t0)] = round(100.0 * ev.hp_current / ev.hp_max, 1)
    series: List[list] = []
    for sec in sorted(per_second):
        pct = per_second[sec]
        if series and series[-1][1] == pct:
            continue
        series.append([sec, pct])
    duration = round(last_t - (t0 if t0 is not None else last_t), 1)
    lowest = min((p for _s, p in series), default=None)
    end = duration
    if series:
        # A wipe makes the boss reset to full HP, which isn't part of the
        # fight and would draw a misleading spike back to 100%. Cut the curve
        # at the last point it sat at its lowest value; it ran flat there
        # until the next sample (the reset), or until the kill at 0%.
        last_low = max(i for i, (_s, p) in enumerate(series) if p == lowest)
        if last_low + 1 < len(series):
            end = float(series[last_low + 1][0])
        elif lowest == 0:
            end = float(series[last_low][0])
        series = series[: last_low + 1]
    return {
        "entity": entity,
        "duration": duration,
        "end": end,
        "series": series,
        "lowest_pct": lowest,
    }


def build_burndown(path: str, start_line: Optional[int], end_line: Optional[int],
                   entity: Optional[str] = None) -> dict:
    return compute_burndown(load_encounter_events(path, start_line, end_line), entity)
