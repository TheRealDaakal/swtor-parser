"""
analysis/survival.py

Survival analysis: not "you died at 3:25" and not only "what killed you", but
*could this death have been prevented, and what was the last realistic
window to do it?* -- plus which deaths actually decided the pull and which
were just the raid falling over afterwards.

What the log can and cannot say
-------------------------------
The log records what happened, never what would have happened, and it holds
no cooldown state. So nothing here is a verdict. Every number is an estimate
from the damage, healing and HP the log DOES record, labelled as such, with a
confidence grade. The one counterfactual used is deliberately simple and
checkable by hand:

    needed_avoidance(a) = 1 - (hp(a) + heals_after(a)) / damage_after(a)

i.e. "at moment `a`, what fraction of the damage still to come would have had
to be avoided (by a defensive, a cleanse, stepping out of it...) for the
player to have lived, given the healing they actually received". Early on
that fraction is small -- a modest defensive would have sufficed; close to the
death it climbs past anything a personal tool can do. The point where it
crosses REALISTIC_AVOIDANCE is the last realistic window. It ignores that
avoiding damage also changes threat, what healers do next, and so on; it is a
yardstick, not a simulation.

How HP is read (measured on this project's own corpus, not assumed)
------------------------------------------------------------------
Every timestamp carries exactly ONE HP reading per player (0 exceptions
across 60,150 timestamps), and it best matches the player's HP *after* that
tick's events (39% exact, 61% within 5k of a ~450k pool; the rest is
unlogged change such as absorbs). So HP is a per-tick snapshot, and all the
arithmetic below is done per tick, never per hit.

Two kinds of question, two layers
---------------------------------
1. Per death: how did it happen (burst / building / attrition / environment),
   and was there a realistic window (verdict).
2. Per pull: which deaths mattered. Wipes are mostly cascade -- on a real
   corpus, 3,386 player deaths over 533 boss pulls is ~8 per pull, and most
   of those come after the raid was already lost. A death is ranked by its
   consequence: the first death and the ones near it decided the pull; the
   rest are noise to anyone asking "why did we wipe?".
   Deaths AFTER the boss is dead are not part of the pull at all and are
   labelled post_kill: Tyth's arena drops ~7 s after the kill and takes most
   of the raid with it (11 of that pull's 14 deaths, 13 players falling for
   ~90k each), which would otherwise read as a near-total wipe on a kill.

Tool availability uses the cooldowns from cooldowns.py, and WHICH tools a
player has comes from loadouts.py: seen casting it (this pull or anywhere in
the corpus) or common to their exact class and discipline, each entry saying
which. A cast in the previous pull is carried over, so a re-pull one minute
after a wipe knows the Deflection is still spent. Classes the cooldown list
has no entry for (Sage, Sniper, Gunslinger, Scoundrel, Operative, Sorcerer)
are marked tracked=False: for them "no tools listed" means unknowable.
"""

import math
from collections import defaultdict
from functools import lru_cache
from typing import Dict, List, Optional

from analysis.events import load_encounter_events
from analysis.forensics import _CD_BY_NAME, _ENVIRONMENT_LABELS, _is_environmental_damage_to
from log_merger import _seconds_of_day

# How far back from a death to look for the HP/damage story.
LOOKBACK_SECONDS = 20.0
# HP at or above this counts as "healthy" -- the last such reading starts the
# clock on how fast the player was lost, and a moment below it is one where
# the player could SEE they were in trouble. 50, not higher: on this corpus
# raiders sit at 40-60% for long stretches under constant raid damage, and at
# 70 nearly half of all deaths had no "healthy" reading in the whole lookback.
HEALTHY_PCT = 50.0
# Healthy -> dead inside this long is a burst: there was barely a decision to make.
BURST_SECONDS = 3.0
# Longer than this (or never healthy at all in the lookback) is attrition: a slow
# bleed, where healing/defensives/positioning had time to matter. In between is
# "building".
ATTRITION_SECONDS = 8.0
# The largest share of the remaining damage a single personal defensive can
# plausibly absorb. 0.5 is a deliberately generous "typical defensive".
REALISTIC_AVOIDANCE = 0.5
# A press this close to the death is not a realistic reaction to anything.
MIN_REACTION_SECONDS = 1.5
# Needing to avoid no more than this share of what was still coming, at the
# last realistic moment, means the player died by a hair: a near miss.
NEAR_MISS_AVOIDANCE = 0.15
# The raid is considered lost when this fraction of the roster is dead at once.
COLLAPSE_FRACTION = 0.5
MIN_ROSTER = 2
# Deaths this soon after the first one are treated as its chain.
CHAIN_SECONDS = 10.0
# Fall damage etc. dominating the window means the killer was the environment.
ENVIRONMENT_SHARE = 0.5
# A "killing blow" that is under this share of the window's damage was just the
# last tick, not the cause.
KILLING_BLOW_MIN_SHARE = 0.30

ESTIMATE_NOTE = (
    "Estimates from logged damage, healing and HP; the log has no cooldown "
    "state and cannot show what would have happened. Use as evidence, not as a verdict."
)

HEURISTICS = {
    "lookback_seconds": LOOKBACK_SECONDS, "healthy_pct": HEALTHY_PCT,
    "burst_seconds": BURST_SECONDS, "attrition_seconds": ATTRITION_SECONDS,
    "realistic_avoidance": REALISTIC_AVOIDANCE, "near_miss_avoidance": NEAR_MISS_AVOIDANCE, "min_reaction_seconds": MIN_REACTION_SECONDS,
    "collapse_fraction": COLLAPSE_FRACTION, "chain_seconds": CHAIN_SECONDS,
}


class _Tick:
    """Everything one player received at one timestamp."""
    __slots__ = ("t", "hp", "hp_max", "dmg", "heal", "env", "abilities", "last_ability")

    def __init__(self, t: float):
        self.t = t
        self.hp: Optional[float] = None
        self.hp_max: Optional[float] = None
        self.dmg = 0.0
        self.heal = 0.0
        self.env = 0.0
        self.abilities: Dict[str, float] = {}
        self.last_ability: Optional[str] = None


def _times(events) -> List[float]:
    """Seconds since the first event, tolerant of the log rolling past midnight."""
    out, prev, day = [], None, 0.0
    for ev in events:
        s = _seconds_of_day(ev.timestamp or "")
        if prev is not None and s < prev - 43200:
            day += 86400.0
        prev = s
        out.append(s + day)
    base = out[0] if out else 0.0
    return [x - base for x in out]


def _is_revive(ev) -> bool:
    return (ev.effect_type or "").lower() == "event" and (ev.effect_name or "").lower() == "revived"


def _effective_heal(ev) -> float:
    return max(0.0, (ev.amount or 0.0) - (ev.overheal or 0.0))


# --------------------------------------------------------------------- per death
def _classify(window: List[_Tick], hp_ticks: List[_Tick], death_t: float) -> dict:
    total_dmg = sum(tk.dmg for tk in window)
    total_env = sum(tk.env for tk in window)
    pcts = [(tk, 100.0 * tk.hp / tk.hp_max) for tk in hp_ticks]
    healthy = [tk for tk, p in pcts if p >= HEALTHY_PCT]
    healthy_to_death = (death_t - healthy[-1].t) if healthy else None
    peak_tick = max((100.0 * tk.dmg / tk.hp_max for tk in hp_ticks if tk.hp_max), default=0.0)

    if len(hp_ticks) < 2 or total_dmg <= 0:
        cls = "no_data"
    elif total_env >= ENVIRONMENT_SHARE * total_dmg:
        cls = "environment"
    elif healthy_to_death is None:
        cls = "attrition"           # never healthy for the whole lookback: a long low-HP bleed
    elif healthy_to_death <= BURST_SECONDS:
        cls = "burst"
    elif healthy_to_death >= ATTRITION_SECONDS:
        cls = "attrition"
    else:
        cls = "building"
    return {"class": cls, "healthy_to_death_secs": None if healthy_to_death is None else round(healthy_to_death, 1),
            "peak_tick_damage_pct": round(peak_tick, 1)}


def _evidence(window: List[_Tick], hp_ticks: List[_Tick], death_t: float) -> dict:
    by_ability: Dict[str, float] = defaultdict(float)
    for tk in window:
        for name, amt in tk.abilities.items():
            by_ability[name] += amt
    total = sum(by_ability.values()) or 0.0
    top = sorted(by_ability.items(), key=lambda kv: -kv[1])[:4]
    last_ability = next((tk.last_ability for tk in reversed(window) if tk.last_ability), None)
    last_share = (by_ability.get(last_ability, 0.0) / total) if (last_ability and total) else 0.0
    misleading = bool(last_ability and top and last_ability != top[0][0]
                      and last_share < KILLING_BLOW_MIN_SHARE)
    recent = [tk for tk in window if tk.t >= death_t - 5.0]
    first_pct = (100.0 * hp_ticks[0].hp / hp_ticks[0].hp_max) if hp_ticks else None
    return {
        "damage_in_window": round(total),
        "top_abilities": [{"ability": n, "total": round(v), "share": round(v / total, 2) if total else 0.0}
                          for n, v in top],
        "killing_blow": last_ability,
        "killing_blow_is_misleading": misleading,
        "dominant_ability": top[0][0] if top else None,
        "damage_last_5s": round(sum(tk.dmg for tk in recent)),
        "healing_last_5s": round(sum(tk.heal for tk in recent)),
        "hp_pct_at_window_start": None if first_pct is None else round(first_pct, 1),
    }


def _verdict(window: List[_Tick], hp_ticks: List[_Tick], death_t: float) -> dict:
    curve = []
    for a in hp_ticks:
        dmg_after = sum(tk.dmg for tk in window if tk.t > a.t)
        if dmg_after <= 0:
            continue
        heal_after = sum(tk.heal for tk in window if tk.t > a.t)
        need = 1.0 - (a.hp + heal_after) / dmg_after
        curve.append({"secs_before_death": round(death_t - a.t, 2),
                      "hp_pct": round(100.0 * a.hp / a.hp_max, 1),
                      "needed_avoidance_pct": round(100.0 * min(1.0, max(0.0, need)))})
    recent_ticks = sum(1 for tk in hp_ticks if tk.t >= death_t - 10.0)
    confidence = "high" if recent_ticks >= 6 else "medium" if recent_ticks >= 3 else "low"

    if len(hp_ticks) < 2 or not curve:
        return {"kind": "insufficient_data", "confidence": "low", "needed_avoidance_curve": curve}

    viable = [c for c in curve if c["needed_avoidance_pct"] <= 100 * REALISTIC_AVOIDANCE]
    realistic = [c for c in viable if c["secs_before_death"] >= MIN_REACTION_SECONDS]
    # A reason to act: HP had visibly dropped. A viable moment while the
    # player still looked healthy (a big hit out of nowhere) could only have
    # been used with foreknowledge of the mechanic -- a different finding,
    # and the one recurring burst deaths are really about.
    reactive = [c for c in realistic if c["hp_pct"] < HEALTHY_PCT]
    if reactive or realistic:
        use = reactive or realistic
        last = min(c["secs_before_death"] for c in use)
        earliest = max(c["secs_before_death"] for c in use)
        kind = "window" if reactive else "anticipatory"
        at_last = next(c for c in use if c["secs_before_death"] == last)["needed_avoidance_pct"]
        extra = {"last_viable_secs_before_death": last, "earliest_viable_secs_before_death": earliest,
                 "window_span_secs": round(earliest - last, 1),
                 # How much still had to be avoided at the last realistic moment. A
                 # "window" that needed 5% is a near miss; one that needed 45% is
                 # a real save. Without this nearly every gradual death has a window.
                 "needed_avoidance_at_last_viable_pct": at_last,
                 # ...and at the START of the window (when the player first looked to
                 # be in trouble): how recoverable the situation really was.
                 "needed_avoidance_at_window_start_pct":
                     next(c for c in use if c["secs_before_death"] == earliest)["needed_avoidance_pct"],
                 "margin": "near_miss" if at_last <= 100 * NEAR_MISS_AVOIDANCE else "savable"}
    elif viable:
        kind, extra = "late", {"last_viable_secs_before_death": min(c["secs_before_death"] for c in viable)}
    else:
        kind, extra = "none", {}
    return {"kind": kind, "confidence": confidence, "needed_avoidance_curve": _downsample(curve), **extra}


def _downsample(curve: List[dict], limit: int = 12) -> List[dict]:
    curve = sorted(curve, key=lambda c: -c["secs_before_death"])
    if len(curve) <= limit:
        return curve
    step = (len(curve) - 1) / (limit - 1)
    return [curve[round(i * step)] for i in range(limit)]


def _tools(victim: str, at_t: float, death_t: float, casts: Dict[str, Dict[str, List[float]]],
           profile: Optional[dict] = None) -> dict:
    """Which tracked defensives this player had, and what became of them.

    A tool is claimed only with evidence, and each entry says which kind (see
    loadouts.py): seen_cast (this player cast it, this pull or in the corpus)
    or class_common (a stated share of their exact class/discipline cast it).
    Without a profile only what was seen cast this pull is claimed.

      available_at_last_window  off cooldown at the last viable moment
      available_unused          ...and not pressed between then and the death:
                                the "tool you owned and never used" list
      burned                    owned but still on cooldown at that moment
      used_in_lookback          cast in the lookback before the death

    `tracked` is False for a class the cooldown list has no entry for -- an
    empty list there means "unknowable", not "had nothing"."""
    profile = profile or {}
    owned = dict(profile.get("owned") or {})
    seen_now = casts.get(victim, {})
    for label in seen_now:
        # Cast this very pull: stronger than any corpus evidence.
        owned[label] = {"basis": "seen_cast", "evidence": "cast this pull"}
    prior = profile.get("prior_casts") or {}

    available, burned, used_in_lookback = [], [], []
    for label, d in _CD_BY_NAME.items():
        if label not in owned:
            continue
        times = sorted(list(seen_now.get(label, [])) + list(prior.get(label, [])))
        if any(death_t - LOOKBACK_SECONDS <= u <= death_t for u in seen_now.get(label, [])):
            used_in_lookback.append(label)
        before = [u for u in times if u < at_t]
        since = (at_t - before[-1]) if before else None
        entry = {"ability": label, "ownership": owned[label], "buff_seconds": d.buff_seconds,
                 "cooldown_seconds": d.cooldown_seconds,
                 "last_used_secs_before_window": None if since is None else round(since, 1)}
        if since is None or since >= d.cooldown_seconds:
            entry["used_after_window"] = any(at_t <= u <= death_t for u in times)
            available.append(entry)
        else:
            burned.append(entry)
    out = {
        "class": ({"advanced_class": profile.get("advanced_class"), "discipline": profile.get("discipline")}
                  if profile.get("advanced_class") else None),
        "tracked": profile.get("tracked"),
        "available_at_last_window": available,
        "available_unused": [e["ability"] for e in available if not e["used_after_window"]],
        "burned": [e["ability"] for e in burned],
        "used_in_lookback": used_in_lookback,
    }
    return out


# ---------------------------------------------------------------- per pull
def _kill_time(events, times, kill_names, kill_npc_ids=None) -> Optional[float]:
    """When the kill completed (seconds into the pull), or None if there are no
    names or any of them never died. That is the LAST death of the last
    required entity to die: Styrak, for one, dies several times in a single
    kill (phase deaths 51 s, 95 s ...), so the first death is not the kill.
    Matched by name, as fight_summary does: a death line always carries the
    entity's name, and npc ids can't be mapped back to a name. kill_npc_ids,
    when given, additionally restricts WHICH entities of that name count (see
    BossDefinition.kill_npc_ids: Styrak's name is shared by clones)."""
    if not kill_names:
        return None
    last: Dict[str, float] = {}
    wanted = set(kill_names)
    for ev, t in zip(events, times):
        if ev.is_death and ev.target in wanted and (
                kill_npc_ids is None or str(ev.target_npc_id) in kill_npc_ids):
            last[ev.target] = t
    return max(last.values()) if len(last) == len(wanted) else None


def analyze_survival_events(events, outcome: Optional[str] = None,
                            kill_names=None, kill_npc_ids=None, profiles=None) -> dict:
    """Survival report for one pull's events (see module docstring).

    kill_names: the entities that must all die for this to be a kill (see
    BossDefinition.kill_names). When given and they all die, player deaths
    after that moment are labelled post_kill and take no part in the ranking.

    profiles: {player: profile} from loadouts.Loadouts.profile(), giving each
    victim's class, owned tools and recent casts. Without it only defensives
    seen cast this pull are claimed."""
    if not events:
        return _empty(outcome)
    times = _times(events)
    kill_at = _kill_time(events, times, kill_names, kill_npc_ids)

    roster, deaths, revives = set(), [], defaultdict(list)
    casts: Dict[str, Dict[str, List[float]]] = {}
    for ev, t in zip(events, times):
        if (ev.is_damage or ev.is_heal) and ev.amount:
            if ev.source_is_player and ev.source:
                roster.add(ev.source)
            if ev.target_is_player and ev.target:
                roster.add(ev.target)
        if ev.is_death and ev.target and ev.target_is_player:
            deaths.append((t, ev.target))
            roster.add(ev.target)
        elif _is_revive(ev):
            who = ev.target or ev.source
            if who:
                revives[who].append(t)
        if ev.is_ability_activate and ev.source and ev.source_is_player:
            name = (ev.ability or "").lower()
            for label in _CD_BY_NAME:
                if label.lower() in name:
                    casts.setdefault(ev.source, {}).setdefault(label, []).append(t)

    victims = {v for _, v in deaths}
    ticks: Dict[str, Dict[float, _Tick]] = {v: {} for v in victims}
    for ev, t in zip(events, times):
        if ev.target in victims and ev.target_is_player:
            v = ev.target
            tk = ticks[v].setdefault(t, _Tick(t))
            if ev.hp_current is not None and ev.hp_max:
                tk.hp, tk.hp_max = ev.hp_current, ev.hp_max
            if ev.is_damage and ev.amount:
                tk.dmg += ev.amount
                name = ev.ability or ev.effect_name or "Unknown"
                tk.abilities[name] = tk.abilities.get(name, 0.0) + ev.amount
                tk.last_ability = name
            elif ev.is_heal and ev.amount:
                tk.heal += _effective_heal(ev)
        elif ev.source in victims and ev.source_is_player and _is_environmental_damage_to(ev, ev.source):
            tk = ticks[ev.source].setdefault(t, _Tick(t))
            tk.dmg += ev.amount
            tk.env += ev.amount
            name = _ENVIRONMENT_LABELS.get(ev.effect_name, ev.effect_name or "Environment")
            tk.abilities[name] = tk.abilities.get(name, 0.0) + ev.amount
            tk.last_ability = name

    reports = []
    for death_t, victim in deaths:
        floor = max([death_t - LOOKBACK_SECONDS] + [r for r in revives.get(victim, []) if r < death_t])
        window = sorted((tk for tk in ticks[victim].values() if floor <= tk.t <= death_t), key=lambda x: x.t)
        hp_ticks = [tk for tk in window if tk.hp is not None and tk.hp_max]
        report = {"victim": victim, "t": round(death_t, 1)}
        report.update(_classify(window, hp_ticks, death_t))
        report["verdict"] = _verdict(window, hp_ticks, death_t)
        report["evidence"] = _evidence(window, hp_ticks, death_t)
        v = report["verdict"]
        if v["kind"] in ("window", "anticipatory", "late"):
            report["tools"] = _tools(victim, death_t - v["last_viable_secs_before_death"], death_t, casts,
                                     (profiles or {}).get(victim))
        reports.append(report)

    roster_size = len(roster)
    revive_log = [(rt, who) for who, rts in revives.items() for rt in rts]
    collapse_at = _assign_consequences(reports, roster_size, outcome, revive_log, kill_at)
    return {
        "outcome": outcome, "roster_size": roster_size, "pull_seconds": round(times[-1], 1),
        "kill_at": None if kill_at is None else round(kill_at, 1),
        "collapse_at": collapse_at, "deaths": reports,
        "summary": _summarise(reports), "heuristics": HEURISTICS, "note": ESTIMATE_NOTE,
    }


def _assign_consequences(reports: List[dict], roster_size: int, outcome: Optional[str],
                         revive_log: Optional[List[tuple]] = None,
                         kill_at: Optional[float] = None) -> Optional[float]:
    """Labels each death: first / chain / contributing / cascade, or
    survived_pull when the raid killed the boss anyway. Returns when the raid
    collapsed (a wipe), or None. A raid is collapsed once COLLAPSE_FRACTION of
    the roster is dead AT THE SAME TIME -- a revive brings someone back, so a
    raid that battle-rezzes its way out of a bad moment has not collapsed.

    Deaths after kill_at (the boss already dead) are post_kill and are taken
    out before anything is ranked or counted."""
    reports.sort(key=lambda r: r["t"])
    if kill_at is not None:
        for r in reports:
            if r["t"] > kill_at:
                r["consequence"] = "post_kill"
        in_pull = [r for r in reports if r.get("consequence") != "post_kill"]
        revive_log = [(rt, who) for rt, who in (revive_log or []) if rt <= kill_at]
        collapse = _assign_consequences(in_pull, roster_size, outcome, revive_log)
        reports[:] = in_pull + [r for r in reports if r.get("consequence") == "post_kill"]
        return collapse
    if outcome == "kill":
        for r in reports:
            r["consequence"] = "survived_pull"
        return None

    threshold = max(MIN_ROSTER, math.ceil(roster_size * COLLAPSE_FRACTION)) if roster_size >= MIN_ROSTER else None
    collapse_idx = None
    if threshold:
        steps = [(r["t"], 1, i) for i, r in enumerate(reports)]
        steps += [(rt, 0, who) for rt, who in (revive_log or [])]
        dead: set = set()
        for _, is_death, ref in sorted(steps, key=lambda s: (s[0], s[1])):
            if is_death:
                dead.add(reports[ref]["victim"])
                if collapse_idx is None and len(dead) >= threshold:
                    collapse_idx = ref
                    break
            else:
                dead.discard(ref)
    first_t = reports[0]["t"] if reports else 0.0
    for i, r in enumerate(reports):
        if collapse_idx is not None and i > collapse_idx:
            r["consequence"] = "cascade"
        elif i == 0:
            r["consequence"] = "first"
        elif r["t"] - first_t <= CHAIN_SECONDS:
            r["consequence"] = "chain"
        else:
            r["consequence"] = "contributing"
    return reports[collapse_idx]["t"] if collapse_idx is not None else None


def _summarise(reports: List[dict]) -> dict:
    by_consequence: Dict[str, int] = defaultdict(int)
    by_class: Dict[str, int] = defaultdict(int)
    by_verdict: Dict[str, int] = defaultdict(int)
    decisive = [r for r in reports if r.get("consequence") in ("first", "chain", "contributing")]
    for r in reports:
        by_consequence[r.get("consequence", "?")] += 1
    in_pull = [r for r in reports if r.get("consequence") != "post_kill"]
    for r in decisive:
        by_class[r["class"]] += 1
        by_verdict[r["verdict"]["kind"]] += 1
    first = in_pull[0] if in_pull else None
    return {
        "total_deaths": len(reports), "post_kill_deaths": len(reports) - len(in_pull),
        "by_consequence": dict(by_consequence),
        "decisive_deaths": len(decisive), "decisive_by_class": dict(by_class),
        "decisive_by_verdict": dict(by_verdict),
        "first_death": None if not first else {
            "victim": first["victim"], "t": first["t"], "class": first["class"],
            "verdict": first["verdict"]["kind"]},
    }


def _empty(outcome: Optional[str]) -> dict:
    return {"outcome": outcome, "roster_size": 0, "pull_seconds": 0.0, "kill_at": None, "collapse_at": None,
            "deaths": [], "summary": _summarise([]), "heuristics": HEURISTICS, "note": ESTIMATE_NOTE}


@lru_cache(maxsize=1)
def _definitions():
    from boss_definitions import load_definitions
    from analysis.fight_summary import BUNDLED_BOSS_DIR
    return load_definitions(BUNDLED_BOSS_DIR)


def _recognised_kill_names(events):
    """The kill requirement of whichever boss these events recognise as:
    (names, npc ids or None), or None if no boss is recognised (trash,
    unknown content). npc ids is set only for definitions that need it."""
    from boss_intelligence import BossEncounterState
    state = BossEncounterState(_definitions())
    for ev in events:
        state.feed(ev, timer_engine=None)
        if state.active_boss is not None:
            boss = state.active_boss
            ids = set(boss.kill_npc_ids) or None
            return list(boss.kill_names()), ids
    return None


def _profiles_for(path: str, events, start_line: Optional[int], loadouts) -> dict:
    """A toolkit profile for every player who dies in these events."""
    if loadouts is None or not events:
        return {}
    start_tod = _seconds_of_day(events[0].timestamp)
    victims = {e.target for e in events if e.is_death and e.target and e.target_is_player}
    return {v: loadouts.profile(path, v, start_line, start_tod) for v in victims}


def analyze_survival(path: str, start_line: Optional[int], end_line: Optional[int],
                     outcome: Optional[str] = None, kill_names=None, kill_npc_ids=None,
                     loadouts="auto") -> dict:
    """Survival report for one encounter in a log file. On a kill, what the
    kill required is looked up from the recognised boss unless given.

    loadouts: a loadouts.Loadouts, "auto" (the corpus-wide one, built or loaded
    from cache on first use), or None to claim only what this pull shows."""
    events = load_encounter_events(path, start_line, end_line)
    if kill_names is None and outcome == "kill":
        kill_names, kill_npc_ids = _recognised_kill_names(events) or (None, None)
    if loadouts == "auto":
        from analysis import loadouts as _loadouts
        loadouts = _loadouts.get()
    return analyze_survival_events(events, outcome, kill_names, kill_npc_ids,
                                   _profiles_for(path, events, start_line, loadouts))
