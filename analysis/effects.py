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

from typing import Dict, List, Optional, Tuple

from analysis.events import load_encounter_events
from log_merger import LogClock

# A boss pull has dozens of adds, each with its own handful of effects.
# Every real player is kept; NPCs are trimmed to the busiest few so the
# response (and the page) stay readable.
MAX_NPC_TARGETS = 20
MAX_EFFECTS_PER_TARGET = 80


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

    def row(target: str, effect: str) -> List[float]:
        return stats.setdefault(target, {}).setdefault(effect, [0, 0.0, 0.0])

    def close(target: str, effect: str, at: float, since: float) -> None:
        r = row(target, effect)
        span = max(0.0, at - since)
        r[1] += span
        r[2] = max(r[2], span)

    for ev in events:
        t = clock(ev.timestamp or "")
        if t0 is None:
            t0 = t
        last_t = t

        if ev.is_death and ev.target:
            for key in [k for k in open_since if k[0] == ev.target]:
                close(key[0], key[1], t, open_since.pop(key))
            continue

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

    targets = []
    for name, effects in stats.items():
        rows = [
            {
                "name": effect,
                "applications": int(r[0]),
                "uptime_seconds": round(r[1], 1),
                "uptime_pct": round(100.0 * r[1] / duration, 1) if duration > 0 else 0.0,
                "longest_seconds": round(r[2], 1),
            }
            for effect, r in effects.items()
        ]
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
