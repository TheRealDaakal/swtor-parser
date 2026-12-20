"""
log_merger.py

Combines several people's *saved* SWTOR combat logs of the same fights into one
stream of events -- useful when your own log has a gap (something happened out
of your client's visibility range) and a teammate's log covers it.

Important: a single player's SWTOR combat log already records every raid
member's actions within the same instance, not just their own -- that's why
a lone parser can normally show whole-raid DPS/HPS from one file. Merging
multiple logs is for filling visibility gaps, not a requirement for basic
raid-wide numbers.

Because of that overlap, naively concatenating the logs would double-count
nearly every event. Removing the duplicates takes two steps:

1. Line the clocks up. Each log is stamped by that player's own PC, so the same
   hit is seconds apart in two logs, or hours apart across time zones. Hits
   that are unmistakably the same one in both (same source, target, ability and
   exact amount, seen once in each log) show the difference -- _clock_offset().
2. Drop an event when the other log has the same one at the same moment, one
   for one, so two identical ticks in a single log both survive.

merge_events() returns the stream; analysis.corpus.replay_events() splits it
into pulls by the same rules as everything else. (It used to be one Encounter
for everything, whose clock stopped at the first ExitCombat while damage kept
adding up: a whole night's damage over one pull's duration.)
"""

import collections
import os
import statistics
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Tuple

from log_parser import CombatEvent, parse_line

# After lining up, how far apart two logs may stamp the same event.
MATCH_TOLERANCE_SECONDS = 1.0
# Shared hits that must agree on one clock difference before it is believed.
# Coincidental matches between unrelated logs scatter over hours instead.
MIN_AGREEING_HITS = 10
MIN_AGREEING_FRACTION = 0.2


def _event_key(event: CombatEvent) -> Tuple:
    """Who did what to whom, for how much -- everything but when. Ids where the
    log has them: names are translated in other game languages."""
    return (
        event.source_npc_id or event.source,
        event.target_npc_id or event.target,
        event.ability_id or event.ability,
        event.effect_type if event.effect_id is None else None,
        event.effect_id or event.effect_name,
        event.is_effect_removed,
        event.amount,
        event.threat_delta,
        event.charges,
    )


def load_events(path: str) -> List[CombatEvent]:
    events = []
    with open(path, "r", encoding="cp1252", errors="replace") as f:
        for i, line in enumerate(f, 1):
            event = parse_line(line, line_number=i)
            if event is not None:
                events.append(event)
    return events


def _seconds_of_day(timestamp: str) -> float:
    """Converts 'HH:MM:SS(.mmm)' (optionally prefixed with a date) into
    seconds since midnight, for duration math on a replayed (not live) log.
    Falls back to 0.0 if it can't parse -- callers should still get a
    plausible relative ordering since we sort by the raw string first.

    Seconds-of-day alone is NOT safe to use as a clock across a whole file:
    it goes backwards at midnight, and (observed in a real log) whenever the
    system clock is adjusted mid-session. Use LogClock for that.
    """
    try:
        time_part = timestamp.split()[-1]  # drop a leading date if present
        h, m, s = time_part.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except (ValueError, IndexError, AttributeError):
        return 0.0


SECONDS_PER_DAY = 86400.0
# A backwards jump larger than this is read as a date rollover rather than a
# clock adjustment. Half a day is the natural split: a real midnight wrap
# looks like -86400+delta (nearly a full day back), while DST/NTP corrections
# are at most a few hours.
_ROLLOVER_THRESHOLD = SECONDS_PER_DAY / 2


class LogClock:
    """Turns a log's wall-clock timestamps into a monotonically
    non-decreasing seconds value, for replaying a file start to finish.

    Two things make raw seconds-of-day unusable here, both seen in this
    user's real corpus:
      - MIDNIGHT: 23:59:59 -> 00:00:00 reads as ~86400 seconds backwards.
      - CLOCK ADJUSTMENT: one real log jumps 18:23:34.684 -> 16:23:35.036
        mid-combat, same players, ~0.35s of actual elapsed time. A DST or
        NTP correction written straight into the log.

    Either one makes an encounter spanning the jump compute a NEGATIVE
    duration, which Encounter.duration() clamps to 0.001s, which
    replay_pulls() then silently discards for being under
    MIN_ENCOUNTER_SECONDS. A whole pull disappears with no error.

    A rollover adds a full day. An adjustment can't be recovered -- the real
    elapsed time simply isn't in the file -- so the clock holds still rather
    than running backwards: the pull survives with a slightly short duration
    instead of vanishing.
    """

    def __init__(self):
        self._prev_raw: Optional[float] = None
        self._offset = 0.0

    def __call__(self, timestamp: str) -> float:
        raw = _seconds_of_day(timestamp)
        if self._prev_raw is not None and raw < self._prev_raw:
            if self._prev_raw - raw > _ROLLOVER_THRESHOLD:
                self._offset += SECONDS_PER_DAY
            else:
                # Pin to the previous reading: never negative, never invented.
                self._offset += self._prev_raw - raw
        self._prev_raw = raw
        return raw + self._offset


TimedEvent = Tuple[float, CombatEvent]


@dataclass
class MergedLogs:
    events: List[TimedEvent]   # in time order, duplicates removed
    has_date: bool             # times are real epochs, not just relative
    used: int                  # how many logs went in
    left_out: List[str]        # names of logs sharing no fight with the rest
    duplicates: int


def _timed_events(path: str) -> Tuple[List[TimedEvent], bool]:
    from analysis.corpus import session_datetime  # corpus imports this module
    date_str, _time = session_datetime(os.path.basename(path))
    midnight = (time.mktime(datetime.strptime(date_str, "%Y-%m-%d").timetuple())
                if date_str else 0.0)
    clock = LogClock()
    events = [(midnight + clock(e.timestamp or ""), e) for e in load_events(path)]
    return events, bool(date_str)


def _single_hits(events: List[TimedEvent]) -> Dict[Tuple, float]:
    """Damage/heal events whose key occurs exactly once, with their time."""
    times: Dict[Tuple, Optional[float]] = {}
    for at, e in events:
        if e.amount and (e.is_damage or e.is_heal):
            key = _event_key(e)
            times[key] = None if key in times else at
    return {k: t for k, t in times.items() if t is not None}


def _clock_offset(events: List[TimedEvent], reference: List[TimedEvent]) -> Optional[float]:
    """How far ahead of `reference` this log's clock runs, or None if the two
    don't show the same fight."""
    ours, theirs = _single_hits(events), _single_hits(reference)
    diffs = sorted(ours[k] - theirs[k] for k in ours.keys() & theirs.keys())
    best_lo = best_hi = lo = 0
    for hi in range(len(diffs)):
        while diffs[hi] - diffs[lo] > MATCH_TOLERANCE_SECONDS:
            lo += 1
        if hi + 1 - lo > best_hi - best_lo:
            best_lo, best_hi = lo, hi + 1
    agreeing = diffs[best_lo:best_hi]
    if len(agreeing) < max(MIN_AGREEING_HITS, MIN_AGREEING_FRACTION * len(diffs)):
        return None
    return statistics.median(agreeing)


def _only_new(events: List[TimedEvent], known: List[TimedEvent]) -> List[TimedEvent]:
    """`events` minus those already in `known` at the same moment."""
    times = collections.defaultdict(list)
    for at, e in known:
        times[_event_key(e)].append(at)
    used: Dict[Tuple, int] = collections.defaultdict(int)
    new = []
    for at, e in events:
        key = _event_key(e)
        there, i = times.get(key, ()), used[key]
        while i < len(there) and there[i] < at - MATCH_TOLERANCE_SECONDS:
            i += 1
        if i < len(there) and there[i] <= at + MATCH_TOLERANCE_SECONDS:
            i += 1
        else:
            new.append((at, e))
        used[key] = i
    return new


def merge_events(paths: Iterable[str]) -> MergedLogs:
    logs = [(path, *_timed_events(path)) for path in paths]
    # Fullest log first: it sets the clock, the date and the pull boundaries.
    logs.sort(key=lambda log: len(log[1]), reverse=True)
    _path, merged, has_date = logs.pop(0)
    used, duplicates = 1, 0
    progress = True
    while logs and progress:  # again after each success: C may only overlap B
        progress = False
        for log in list(logs):
            _path, events, _dated = log
            offset = _clock_offset(events, merged)
            if offset is None:
                continue
            logs.remove(log)
            progress = True
            used += 1
            new = _only_new([(at - offset, e) for at, e in events], merged)
            duplicates += len(events) - len(new)
            # Entering/leaving combat is logged for that player only, so one who
            # died early would cut the pull short. Where this log is all there
            # is, its markers are the right ones.
            start, end = merged[0][0], merged[-1][0]
            new = [(at, e) for at, e in new
                   if not (e.is_combat_start or e.is_combat_end) or not start <= at <= end]
            merged = sorted(merged + new, key=lambda pair: pair[0])
    for _at, e in merged:
        # Each file numbers its own lines, so no line range fits the result.
        e.line_number = None
    return MergedLogs(merged, has_date, used, [os.path.basename(p) for p, _e, _d in logs], duplicates)
