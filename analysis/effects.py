"""
analysis/effects.py

Buff/debuff uptime for one encounter: for every entity, which effects were on
it, how many times they were applied, and for how long. Answers "did my tank
keep the debuff up" / "what was on the boss" without scrolling the raw log.

Like the other Deep Dive views this is computed on demand from the pull's
(file, start_line, end_line) pointer -- deliberately NOT stored on
PlayerStats/history.json. Burst-DPS timestamps already made up 79% of a real
history file; per-effect interval data would be worse, and nothing here needs
to survive a restart because the log is still on disk.

How the log expresses it (checked against a real raid log): an effect lands
as an ApplyEffect line whose target is the holder, and leaves as a
RemoveEffect line whose target is also the holder (16,823 of 16,824
resolvable removes matched by target, vs 1 by source). SWTOR does not
reliably log a RemoveEffect when the holder dies, so a death closes that
entity's open effects, and anything still open at the end of the pull is
closed there.

Limits that are inherent to the log, not guessed around:
- An effect already active when the pull began and never refreshed or
  removed during it leaves no line at all, so it can't appear.
- An effect whose first line in range is a RemoveEffect WAS active from the
  start of the range, so that stretch is credited (but not counted as an
  application -- it wasn't applied in range).
- A re-application while the effect is still up counts as an application but
  doesn't restart the interval (SWTOR logs refreshes as plain ApplyEffects).
"""

import bisect
from typing import Dict, List, Optional, Tuple

from analysis.events import load_encounter_events
from log_merger import LogClock

# A boss pull has dozens of adds, each with its own handful of effects.
# Every real player is kept; NPCs are trimmed to the busiest few so the
# response (and the page) stay readable.
MAX_NPC_TARGETS = 20
MAX_EFFECTS_PER_TARGET = 80
# DPS with/without an effect is only reported when both sides have at least
# this much time behind them -- a 2-second sample of either is just noise.
MIN_COMPARE_SECONDS = 5.0
# ...and the effect must cover at least this share of the player's damage
# window, and no more than (1 - this): otherwise one side is too thin.
MIN_UPTIME_SHARE = 0.10
# ...and each side needs this many landed hits behind it, so a "DPS" built from
# two hits isn't reported as if it meant something.
MIN_COMPARE_HITS = 10


def _is_apply(ev) -> bool:
    return (
        (ev.effect_type or "").replace(" ", "").lower() == "applyeffect"
        and not ev.is_damage and not ev.is_heal and bool(ev.effect_name)
    )


def compute_effect_uptime(events, max_npc_targets: int = MAX_NPC_TARGETS) -> dict:
    """Pure core: takes already-parsed events (in log order) so it can be
    tested without a file."""
    clock = LogClock()
    t0: Optional[float] = None
    last_t = 0.0
    open_since: Dict[Tuple[str, str], float] = {}
    seen: set = set()
    # target -> effect -> [applications, seconds, longest_single]
    stats: Dict[str, Dict[str, List[float]]] = {}
    is_player: Dict[str, bool] = {}
    # (target, effect) -> [(start, end), ...], and each source's landed
    # damage as (time, amount) in log order -- for "DPS while it was up".
    intervals: Dict[Tuple[str, str], List[Tuple[float, float]]] = {}
    damage_by_source: Dict[str, List[Tuple[float, float]]] = {}

    def row(target: str, effect: str) -> List[float]:
        return stats.setdefault(target, {}).setdefault(effect, [0, 0.0, 0.0])

    def close(target: str, effect: str, at: float, since: float) -> None:
        r = row(target, effect)
        span = max(0.0, at - since)
        r[1] += span
        r[2] = max(r[2], span)
        intervals.setdefault((target, effect), []).append((since, at))

    for ev in events:
        t = clock(ev.timestamp or "")
        if t0 is None:
            t0 = t
        last_t = t

        if ev.is_death and ev.target:
            for key in [k for k in open_since if k[0] == ev.target]:
                close(key[0], key[1], t, open_since.pop(key))
            continue

        if ev.is_damage and ev.ability and ev.amount and ev.source:
            damage_by_source.setdefault(ev.source, []).append((t, ev.amount))

        if not ev.effect_name or not ev.target:
            continue

        if _is_apply(ev):
            key = (ev.target, ev.effect_name)
            is_player[ev.target] = is_player.get(ev.target, False) or ev.target_is_player
            row(*key)[0] += 1
            seen.add(key)
            open_since.setdefault(key, t)
        elif ev.is_effect_removed:
            key = (ev.target, ev.effect_name)
            is_player[ev.target] = is_player.get(ev.target, False) or ev.target_is_player
            if key in open_since:
                close(key[0], key[1], t, open_since.pop(key))
            elif key not in seen:
                # Removed with no apply in range: it was up since the start.
                close(key[0], key[1], t, t0)
            seen.add(key)

    for key, since in open_since.items():
        close(key[0], key[1], last_t, since)

    duration = max(0.0, last_t - (t0 if t0 is not None else last_t))

    # Per-source running totals so "damage inside [a, b]" is two bisects.
    cumulative: Dict[str, Tuple[List[float], List[float]]] = {}
    for src, hits in damage_by_source.items():
        times, running, total = [], [], 0.0
        for ht, amt in hits:
            total += amt
            times.append(ht)
            running.append(total)
        cumulative[src] = (times, running)

    def damage_between(src: str, a: float, b: float) -> Tuple[float, int]:
        """(damage, number of hits) in [a, b)."""
        times, running = cumulative[src]
        # Half-open [a, b): a hit logged at the very instant the effect ended
        # belongs to the time after it, not inside it.
        lo = bisect.bisect_left(times, a)
        hi = bisect.bisect_left(times, b)
        before = running[lo - 1] if lo > 0 else 0.0
        return (running[hi - 1] if hi > 0 else 0.0) - before, hi - lo

    def dps_split(target: str, effect: str):
        """(DPS while `effect` was up on `target`, DPS the rest of the time
        they were actually dealing damage), for a player; (None, None) when
        the comparison would be meaningless.

        Measured only over the player's own damage window -- first to last
        landed hit -- so time before the pull, after it, or spent dead isn't
        mistaken for "the effect was down". An effect up for nearly all of
        that window (or almost none of it) has no fair "without" side to
        compare against, so it gets nothing rather than a wild percentage.
        A comparison, not proof the effect caused the difference: buffs often
        line up with burst phases anyway."""
        if target not in cumulative:
            return None, None
        times, running = cumulative[target]
        w0, w1 = times[0], times[-1]
        window = w1 - w0
        clipped = []
        for a, b in intervals.get((target, effect), []):
            a, b = max(a, w0), min(b, w1 + 1e-6)
            if b > a:
                clipped.append((a, b))
        up_seconds = sum(b - a for a, b in clipped)
        down_seconds = window - up_seconds
        if up_seconds < MIN_COMPARE_SECONDS or down_seconds < MIN_COMPARE_SECONDS:
            return None, None
        if not (MIN_UPTIME_SHARE <= up_seconds / window <= 1.0 - MIN_UPTIME_SHARE):
            return None, None
        parts = [damage_between(target, a, b) for a, b in clipped]
        inside, hits_in = sum(d for d, _n in parts), sum(n for _d, n in parts)
        if hits_in < MIN_COMPARE_HITS or len(times) - hits_in < MIN_COMPARE_HITS:
            return None, None
        return round(inside / up_seconds), round((running[-1] - inside) / down_seconds)

    targets = []
    for name, effects in stats.items():
        rows = []
        for effect, r in effects.items():
            with_dps, without_dps = (dps_split(name, effect) if is_player.get(name)
                                     else (None, None))
            rows.append({
                "name": effect,
                "applications": int(r[0]),
                "uptime_seconds": round(r[1], 1),
                "uptime_pct": round(100.0 * r[1] / duration, 1) if duration > 0 else 0.0,
                "longest_seconds": round(r[2], 1),
                "dps_with": with_dps,
                "dps_without": without_dps,
            })
        rows.sort(key=lambda e: (-e["uptime_seconds"], -e["applications"], e["name"]))
        targets.append({
            "name": name,
            "is_player": bool(is_player.get(name)),
            "effects": rows[:MAX_EFFECTS_PER_TARGET],
            "_weight": sum(e["applications"] for e in rows),
        })

    players = sorted((t for t in targets if t["is_player"]), key=lambda t: t["name"].lower())
    npcs = sorted((t for t in targets if not t["is_player"]), key=lambda t: -t["_weight"])
    kept = players + npcs[:max_npc_targets]
    for t in kept:
        del t["_weight"]
    return {"duration": round(duration, 1), "targets": kept,
            "npc_targets_total": len(npcs)}


def build_effect_uptime(path: str, start_line: Optional[int], end_line: Optional[int]) -> dict:
    return compute_effect_uptime(load_encounter_events(path, start_line, end_line))
