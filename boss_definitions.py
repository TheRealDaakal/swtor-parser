"""
boss_definitions.py

Data-driven boss/encounter definitions, in the same spirit as BARAS's own
approach (per their docs: boss fights are configured via definition files,
not hardcoded in the app, so new bosses don't need a code change).

Everything a boss can react to -- phase transitions, timer triggers, and
counter increments -- is expressed as a `Condition`. A Condition can be:

  {"type": "combat_start"}
  {"type": "combat_end"}
  {"type": "hp_below", "percent": 50, "selector": ["Boss Name"]}
  {"type": "ability_cast", "keyword": "X", "selector": ["Boss Name"]}
  {"type": "effect_applied", "keyword": "X", "target": "local_player"}
  {"type": "effect_removed", "keyword": "X"}
  {"type": "npc_appears", "selector": ["Entity Name"]}
  {"type": "entity_death", "selector": ["Entity Name", 3025258999185408]}

For npc_appears / entity_death a selector entry that is a number (or an
all-digit string) is an NPC *type id*, the `{...}` id in the log's entity
bracket, not a display name. BARAS writes most of its selectors that way.
  {"type": "timer_expires", "timer_id": "some_timer_id"}
  {"type": "timer_started", "timer_id": "some_timer_id"}
  {"type": "timer_time_remaining", "timer_id": "x", "operator": "gte", "value": 9.0}
  {"type": "phase_ended", "phase_id": "some_phase_id"}
  {"type": "phase_entered", "phase_id": "some_phase_id"}
  {"type": "phase_active", "phase_ids": ["a", "b"]}
  {"type": "any_phase_change"}
  {"type": "counter_compare", "counter_id": "x", "operator": "gte", "value": 1}
  {"type": "counter_reaches", "counter_id": "x", "value": 3}
  {"type": "counter_changes", "counter_id": "x"}
  {"type": "any_of", "conditions": [ ...nested Conditions... ]}
  {"type": "all_of", "conditions": [ ...nested Conditions... ]}
  {"type": "not", "condition": { ...nested Condition... }}

`selector` defaults to the boss's own boss_names when omitted for
hp_below/ability_cast, so most definitions don't need to repeat it.

A boss definition:

{
  "id": "example", "name": "Example Boss", "boss_names": ["Example"],
  "phases": [
    {"id": "p1", "name": "Phase 1"},                    -- no start_trigger = initial
    {"id": "p2", "name": "Phase 2", "start_trigger": {...}, "conditions": [...]}
  ],
  "counters": [
    {"id": "c1", "name": "...", "increment_on": {...}, "decrement_on": {...},
     "reset_on": {...}, "initial_value": 0}
  ],
  "timers": [
    {"id": "t1", "label": "...", "duration_seconds": N, "trigger": {...},
     "conditions": [...], "phases": [...], "repeat_interval_seconds": N,
     "repeat_count": N, "warn_seconds_before": N, "voice_alert": true}
  ]
}

Unlike the earlier linear-only phase model, phases here form a general
state machine: any defined phase can become active whenever its
start_trigger (+ conditions) matches, as long as it isn't already the
active phase -- this supports fights that cycle between phases (e.g.
alternating "boss" and "add" phases) rather than only ever moving forward.

Definitions load from a bundled directory and an optional user directory
(user files override bundled ones with the same id) -- same pattern BARAS
uses for its own encounter definitions.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from log_parser import CombatEvent

LOCAL_PLAYER = "local_player"


class EvalContext:
    """Everything a Condition might need to evaluate against, for one event."""

    def __init__(self, event: CombatEvent, boss_names: List[str], local_player_name: Optional[str],
                 counters: Dict[str, float], seen_entities: set,
                 recently_expired_timer_ids: List[str], recently_ended_phase_ids: List[str],
                 fired_hp_thresholds: set, recently_entered_phase_ids: List[str],
                 active_phase_id: Optional[str] = None,
                 fired_counter_reaches: Optional[set] = None,
                 recently_started_timer_ids: Optional[List[str]] = None,
                 changed_counter_ids: Optional[set] = None,
                 timer_engine=None):
        self.event = event
        self.boss_names = boss_names
        self.local_player_name = local_player_name
        self.counters = counters
        self.seen_entities = seen_entities
        self.recently_expired_timer_ids = recently_expired_timer_ids
        self.recently_ended_phase_ids = recently_ended_phase_ids
        # hp_below is otherwise continuously true for the rest of the fight
        # once HP drops past the threshold -- this set makes it edge-
        # triggered (fires once per threshold per pull), same problem BARAS
        # itself works around with counter-gating on HP markers.
        self.fired_hp_thresholds = fired_hp_thresholds
        self.recently_entered_phase_ids = recently_entered_phase_ids
        # The phase active BEFORE this event's transition is considered --
        # lets a "conditions" AND-gate restrict a trigger to only fire from
        # a specific phase, disambiguating two phases that share the same
        # (or an unavoidably guessed) trigger condition.
        self.active_phase_id = active_phase_id
        # Same edge-trigger problem as fired_hp_thresholds, for
        # counter_reaches: BARAS's semantics are "fires once, at the moment
        # the counter REACHES this value", but a plain `current >= value`
        # comparison stays true for the rest of the pull and re-fires the
        # timer on every single subsequent event. This set makes it fire
        # once per (counter, value) per pull.
        self.fired_counter_reaches = (
            fired_counter_reaches if fired_counter_reaches is not None else set()
        )
        # Boss timers that STARTED while processing this event (timer_started).
        self.recently_started_timer_ids = recently_started_timer_ids or []
        # Counters whose value changed while processing this event
        # (counter_changes) -- "it moved", regardless of direction or value.
        self.changed_counter_ids = (
            changed_counter_ids if changed_counter_ids is not None else set()
        )
        # Needed by timer_time_remaining, which has to ask how much time is
        # left on a *currently running* timer rather than reasoning purely
        # from the event stream.
        self.timer_engine = timer_engine


# Defence outcomes that mean the attack did NOT land. "shield" is absent on
# purpose: a shield-mitigated hit still landed for the post-mitigation amount.
_AVOIDED = frozenset({"miss", "dodge", "parry", "deflect", "resist", "immune"})

# Everything a damage_taken `mitigation` list may name. "reflected" is part of
# BARAS's vocabulary but its log syntax has never been observed here, so it is
# accepted (definitions that list it still load) but can never match yet.
MITIGATION_KINDS = frozenset(_AVOIDED | {"shield", "cover", "reflected"})

_OPERATORS = {
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
    "gte": lambda a, b: a >= b,
    "lte": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "lt": lambda a, b: a < b,
}


@dataclass
class Condition:
    type: str
    percent: Optional[float] = None
    keyword: Optional[str] = None
    target: Optional[str] = None
    selector: List[str] = field(default_factory=list)
    # npc_appears / entity_death only: NPC type ids from a numeric selector
    # (see _split_selector). Matched against the event's source/target npc id.
    selector_npc_ids: List[str] = field(default_factory=list)
    timer_id: Optional[str] = None
    phase_id: Optional[str] = None
    phase_ids: List[str] = field(default_factory=list)
    counter_id: Optional[str] = None
    operator: Optional[str] = None
    value: Optional[float] = None
    conditions: List["Condition"] = field(default_factory=list)  # for any_of / all_of
    condition: Optional["Condition"] = None  # for `not` (single nested condition)
    # Match the ability's numeric {id} instead of its name. SWTOR logs some
    # abilities with NO name at all -- a real line from this user's logs
    # reads "[ {3016484380999680}]" (The Writhing Horror's Burrow) -- so
    # keyword matching can never reach them. BARAS's own definitions are
    # id-based throughout; this project translates them to keywords, and any
    # id whose name was never observed became an inert
    # REPLACE_WITH_REAL_ABILITY_NAME_<id> placeholder that could never fire.
    # Matching the id directly makes those work without needing a name.
    ability_ids: List[str] = field(default_factory=list)
    # Match an effect by its numeric id (CombatEvent.effect_id) instead of by
    # name, for effect_applied / effect_removed. Same reason as ability_ids:
    # the game logs some effects with no usable name, and ids don't drift
    # when a patch renames something.
    effect_ids: List[str] = field(default_factory=list)
    # Restrict an effect to a target whose NPC type id is in this list (a
    # specific boss/add as the recipient, as opposed to a player). The `target`
    # field above only knows "local_player".
    target_npc_ids: List[str] = field(default_factory=list)
    # Explicit "any source". An omitted selector is NOT the same thing: for
    # ability_cast / damage_taken it defaults to the boss's own names, so a
    # mechanic cast by an add, or damage dealt by an environment object,
    # would silently never match. Set this when the source data says "any".
    any_source: bool = False
    # damage_taken only: which defence outcomes count. Empty = the hit
    # LANDED (it did damage; a partly shielded hit still landed). Non-empty
    # = the hit was defended in one of these ways. Valid words:
    # MITIGATION_KINDS below.
    mitigation: List[str] = field(default_factory=list)

    def _source_ok(self, ctx: EvalContext, event: CombatEvent) -> bool:
        if self.any_source:
            return not self.selector or event.source in self.selector
        sel = self.selector or ctx.boss_names
        return not sel or event.source in sel

    def matches(self, ctx: EvalContext, commit: bool = True) -> bool:
        """commit=False performs a read-only check: it evaluates whether
        this condition currently matches without applying any of the
        one-shot edge-trigger side effects (hp_below's fired-threshold set,
        npc_appears' seen-entities set). Used by callers that AND this
        condition together with extra `conditions` -- the side effect must
        only be applied once the WHOLE gate is confirmed to pass, otherwise
        an edge trigger can be silently "used up" by an event that ends up
        not actually causing the phase/timer to fire (see
        _evaluate_and_commit)."""
        event = ctx.event

        if self.target == LOCAL_PLAYER:
            if ctx.local_player_name is None or event.target != ctx.local_player_name:
                return False

        if self.type == "combat_start":
            return event.is_combat_start

        if self.type == "combat_end":
            return event.is_combat_end

        if self.type == "hp_below":
            if event.hp_current is None or event.hp_max is None or event.hp_max == 0:
                return False
            sel = self.selector or ctx.boss_names
            if event.target not in sel:
                return False
            if (event.hp_current / event.hp_max) * 100 > (self.percent or 0):
                return False
            # id(self) disambiguates between two SEPARATE hp_below timer
            # definitions that happen to share the same (selector, percent)
            # -- common after merging BARAS + ORBS data, since both sources
            # often independently define a timer for the same real
            # threshold. Without it, whichever definition's condition gets
            # evaluated first on the crossing event silently "claims" the
            # shared key, and the OTHER definition's condition -- a
            # different Condition object, functionally identical -- finds
            # it already consumed and never fires again for that pull, even
            # though it was never actually checked. Confirmed live: two
            # separate 75%/30% timers on Soa, only the non-alert one (which
            # happened to come first in the JSON array) ever fired; the
            # is_alert=true one chained off the other never did.
            key = (id(self), tuple(sorted(sel)), self.percent)
            if key in ctx.fired_hp_thresholds:
                return False
            if commit:
                ctx.fired_hp_thresholds.add(key)
            return True

        if self.type == "ability_cast":
            # Must be the actual activation event, not one of the damage
            # ticks / effect applications the cast goes on to produce -- all
            # of those repeat the same ability name in the log line, so
            # matching on the name alone fires a timer many times per cast
            # (measured on real logs: 56 matches for a single real cast of
            # Watchdog Protocol, 155 for 12 casts of Seed of Echoes).
            if not event.is_ability_activate:
                return False
            if not self._source_ok(ctx, event):
                return False
            if self.ability_ids:
                # Exact id match -- unlike the keyword path below this needs
                # no substring semantics, and an unnamed ability has nothing
                # else to match on.
                return event.ability_id in self.ability_ids
            return (self.keyword or "").lower() in (event.ability or "").lower()

        if self.type == "damage_taken":
            # Damage (or an attempt at it) from an ability, as seen on the
            # receiving end. Needs the damage event itself, not the cast.
            if not event.is_damage:
                return False
            if not self._source_ok(ctx, event):
                return False
            if self.target_npc_ids and event.target_npc_id not in self.target_npc_ids:
                return False
            if self.ability_ids:
                if event.ability_id not in self.ability_ids:
                    return False
            elif (self.keyword or "").lower() not in (event.ability or "").lower():
                return False
            if self.mitigation:
                return any(m in event.damage_mitigation for m in self.mitigation)
            # No mitigation listed: the hit landed. A parried/dodged/missed/
            # immune attempt logs as "(0 -word ...)" and did no damage.
            return event.amount > 0 and not (set(event.damage_mitigation) & _AVOIDED)

        if self.type in ("effect_applied", "effect_removed"):
            if event.is_effect_removed != (self.type == "effect_removed"):
                return False
            if self.selector and event.source not in self.selector:
                return False
            if self.target_npc_ids and event.target_npc_id not in self.target_npc_ids:
                return False
            if self.effect_ids:
                return event.effect_id in self.effect_ids
            return (self.keyword or "").lower() in (event.effect_name or "").lower()

        if self.type == "npc_appears":
            for name, npc_id in ((event.source, event.source_npc_id),
                                 (event.target, event.target_npc_id)):
                # By id when the selector lists one, else by name. The seen
                # key differs so an id and a name can't shadow each other;
                # either way it is once per kind of NPC, like the name form.
                if npc_id and npc_id in self.selector_npc_ids:
                    key = f"npc:{npc_id}"
                elif name and name in self.selector:
                    key = name
                else:
                    continue
                # id(self): each condition keeps its own record, as hp_below
                # and counter_reaches do. One shared set let the first
                # condition to see an NPC use it up, so a phase and its
                # "first cast" timers (or any two timers) waiting on the same
                # NPC left all but one silent for the whole pull.
                key = (id(self), key)
                if key not in ctx.seen_entities:
                    if commit:
                        ctx.seen_entities.add(key)
                    return True
            return False

        if self.type == "entity_death":
            if not event.is_death:
                return False
            return (event.target in self.selector
                    or bool(event.target_npc_id and event.target_npc_id in self.selector_npc_ids))

        if self.type == "timer_expires":
            return self.timer_id in ctx.recently_expired_timer_ids

        if self.type == "timer_started":
            return self.timer_id in ctx.recently_started_timer_ids

        if self.type == "timer_time_remaining":
            # Compares the time left on a currently-running timer. A timer
            # that isn't running at all has no remaining time, so every
            # comparison against it is False -- callers that want "not
            # running" should wrap this in `not` (which is exactly how
            # BARAS's own definitions use it).
            if ctx.timer_engine is None or not self.timer_id:
                return False
            remaining = ctx.timer_engine.remaining_for_definition_id(self.timer_id)
            if remaining is None:
                return False
            op = _OPERATORS.get(self.operator or "gte")
            if op is None:
                return False
            return op(remaining, self.value if self.value is not None else 0)

        if self.type == "phase_ended":
            return self.phase_id in ctx.recently_ended_phase_ids

        if self.type == "phase_entered":
            return self.phase_id in ctx.recently_entered_phase_ids

        if self.type == "phase_active":
            return ctx.active_phase_id in self.phase_ids

        if self.type == "any_phase_change":
            return bool(ctx.recently_entered_phase_ids or ctx.recently_ended_phase_ids)

        if self.type == "counter_compare":
            current = ctx.counters.get(self.counter_id, 0)
            op = _OPERATORS.get(self.operator or "eq")
            return op(current, self.value if self.value is not None else 0) if op else False

        if self.type == "counter_reaches":
            # Edge-triggered: fires once when the counter first reaches the
            # value, NOT continuously for the rest of the pull afterwards
            # (that's what counter_compare with "gte" is for). Matches
            # BARAS's own naming/semantics -- "reaches" is a moment, not a
            # standing state.
            current = ctx.counters.get(self.counter_id, 0)
            target = self.value if self.value is not None else 0
            if current < target:
                return False
            # id(self) -- same reasoning as hp_below above: without it, two
            # separate counter_reaches timers sharing a (counter_id, value)
            # pair collide on one shared one-time edge trigger.
            key = (id(self), self.counter_id, target)
            if key in ctx.fired_counter_reaches:
                return False
            if commit:
                ctx.fired_counter_reaches.add(key)
            return True

        if self.type == "counter_changes":
            return self.counter_id in ctx.changed_counter_ids

        if self.type == "any_of":
            return any(c.matches(ctx, commit) for c in self.conditions)

        if self.type == "all_of":
            if not self.conditions:
                return False
            return all(c.matches(ctx, commit) for c in self.conditions)

        if self.type == "not":
            # Always evaluated read-only: a negated edge trigger must not
            # consume its one-shot state as a side effect of being *checked*
            # (and a `not` that matched would mean the inner one didn't fire
            # anyway, so there is nothing legitimate to commit).
            if self.condition is None:
                return False
            return not self.condition.matches(ctx, commit=False)

        return False


def _evaluate_and_commit(
    trigger: Optional[Condition], conditions: List[Condition], ctx: EvalContext
) -> bool:
    """Evaluates `trigger` (if any) AND every item in `conditions` as one
    gate, without applying any edge-trigger side effects until the WHOLE
    gate is confirmed to pass -- then re-evaluates with commit=True so
    those side effects (hp_below/npc_appears) actually get applied. This
    prevents a one-shot trigger from being permanently consumed by an event
    that matched the trigger but got blocked by one of the extra
    `conditions`, which would otherwise mean it could never fire again for
    the rest of the pull."""
    if trigger is not None and not trigger.matches(ctx, commit=False):
        return False
    for c in conditions:
        if not c.matches(ctx, commit=False):
            return False
    if trigger is not None:
        trigger.matches(ctx, commit=True)
    for c in conditions:
        c.matches(ctx, commit=True)
    return True


def _split_selector(cond_type: str, selector) -> tuple:
    """(names, npc_type_ids). Only npc_appears / entity_death understand NPC
    ids; for every other condition type the selector is passed through
    untouched, as before. A numeric entry used to sit in the name list, where
    it could never equal an entity name, so 33 selectors across 10 bundled
    bosses silently never matched."""
    selector = list(selector or [])
    if cond_type not in ("npc_appears", "entity_death"):
        return selector, []
    names, ids = [], []
    for entry in selector:
        if isinstance(entry, int) and not isinstance(entry, bool):
            ids.append(str(entry))
        elif isinstance(entry, str) and entry.isdigit():
            ids.append(entry)
        else:
            names.append(entry)
    return names, ids


def _load_condition(data: Optional[dict]) -> Optional[Condition]:
    if not data:
        return None
    names, npc_ids = _split_selector(data.get("type", ""), data.get("selector", []))
    return Condition(
        type=data.get("type", ""),
        percent=data.get("percent"),
        keyword=data.get("keyword"),
        target=data.get("target"),
        selector=names,
        selector_npc_ids=npc_ids,
        timer_id=data.get("timer_id"),
        phase_id=data.get("phase_id"),
        phase_ids=data.get("phase_ids", []),
        counter_id=data.get("counter_id"),
        operator=data.get("operator"),
        value=data.get("value"),
        conditions=[_load_condition(c) for c in data.get("conditions", [])],
        condition=_load_condition(data.get("condition")),
        # str() so a JSON file that writes these as numbers rather than
        # strings still compares equal to the parsed event's string id.
        ability_ids=[str(i) for i in data.get("ability_ids", [])],
        effect_ids=[str(i) for i in data.get("effect_ids", [])],
        target_npc_ids=[str(i) for i in data.get("target_npc_ids", [])],
        any_source=bool(data.get("any_source", False)),
        mitigation=_load_mitigation(data.get("mitigation", []), data.get("type", "")),
    )


RETRIGGER_MODES = ("stack", "ignore", "restart")


def _load_retrigger(mode) -> str:
    if mode not in RETRIGGER_MODES:
        raise ValueError(f"unknown retrigger mode {mode!r}; known: {RETRIGGER_MODES}")
    return mode


def _load_stack_spec(data) -> Optional[EffectStackSpec]:
    if not data:
        return None
    ids = [str(i) for i in data.get("effect_ids", [])]
    if not ids:
        raise ValueError("track_effect_stacks needs at least one effect id")
    aggregation = data.get("aggregation", "max")
    if aggregation not in STACK_AGGREGATIONS:
        raise ValueError(f"unsupported stack aggregation {aggregation!r}; known: {STACK_AGGREGATIONS}")
    if data.get("target", "any") != "any":
        raise ValueError("track_effect_stacks only supports target 'any'")
    return EffectStackSpec(effect_ids=ids, aggregation=aggregation)


def _load_mitigation(kinds, cond_type: str) -> List[str]:
    """Validates a damage_taken `mitigation` list. An unknown word would make
    the condition quietly never match, which for a boss alert is worse than
    not loading -- so it raises (the loader treats that as 'definition
    rejected', and the bundled-definitions test catches it)."""
    kinds = [str(k).lower() for k in (kinds or [])]
    bad = [k for k in kinds if k not in MITIGATION_KINDS]
    if bad:
        raise ValueError(f"unknown mitigation kind(s) {bad}; known: {sorted(MITIGATION_KINDS)}")
    if kinds and cond_type != "damage_taken":
        raise ValueError("mitigation only applies to damage_taken conditions")
    return kinds


def _starts_on_combat_start(cond: Condition) -> bool:
    """True when `cond` is combat_start, or an any_of that includes it. An
    all_of / not is deliberately not counted: those aren't "starts the fight"."""
    if cond.type == "combat_start":
        return True
    if cond.type == "any_of":
        return any(c is not None and _starts_on_combat_start(c) for c in cond.conditions)
    return False


@dataclass
class BossPhase:
    id: str
    name: str
    start_trigger: Optional[Condition] = None  # None = the initial phase
    conditions: List[Condition] = field(default_factory=list)  # extra AND-gates
    # Must independently match before this phase counts as "ended" for any
    # OTHER phase's phase_ended(this_id) condition to react to -- without
    # this, phase_ended would be trivially true the instant this phase is
    # merely no longer the newest one, regardless of what actually happened.
    end_trigger: Optional[Condition] = None
    # Same scoping as BossTimerDef.difficulties -- some fights have a phase
    # that only exists in one mode (e.g. Styrak's "Styrak (SM)"), and
    # entering it in the wrong mode drags every phase-scoped timer with it.
    difficulties: List[str] = field(default_factory=list)

    def applies_to_difficulty(self, difficulty: Optional[str]) -> bool:
        if not self.difficulties or difficulty is None:
            return True
        return difficulty in self.difficulties

    def can_start(self, ctx: EvalContext) -> bool:
        if self.start_trigger is None:
            return False
        return _evaluate_and_commit(self.start_trigger, self.conditions, ctx)


STACK_AGGREGATIONS = ("max", "sum")


@dataclass
class EffectStackSpec:
    """A counter whose value IS the live stack count of one or more effects,
    rather than a tally of events. It is driven by the log's own stack lines
    (ApplyEffect starts at 1, `ModifyCharges ... (N charges)` sets N,
    RemoveEffect clears) tracked per target, then aggregated across targets:
    "max" = the highest stack on anyone, "sum" = the total. Only
    target == "any" is supported; anything else is rejected at load rather
    than silently treated as "any"."""
    effect_ids: List[str]
    aggregation: str = "max"


@dataclass
class BossCounter:
    id: str
    name: str
    increment_on: Optional[Condition] = None
    decrement_on: Optional[Condition] = None
    reset_on: Optional[Condition] = None
    initial_value: float = 0
    track_effect_stacks: Optional[EffectStackSpec] = None


@dataclass
class BossTimerDef:
    label: str
    duration_seconds: float
    id: Optional[str] = None  # needed for other timers to chain off this one
    warn_seconds_before: float = 0.0
    voice_alert: bool = True
    phases: List[str] = field(default_factory=list)  # empty = all phases
    trigger: Optional[Condition] = None
    conditions: List[Condition] = field(default_factory=list)  # extra AND-gates
    repeat_interval_seconds: Optional[float] = None
    repeat_count: int = 0
    # If set, matching this condition while an instance of this timer is
    # running removes it early (e.g. an enrage timer cancelled once you
    # reach a phase that ends the threat, instead of running its full
    # duration). Cancellation is silent -- it does not count as "expiry"
    # for timer_expires chaining.
    cancel_trigger: Optional[Condition] = None
    # Legacy simple form, kept for backward compatibility with definitions
    # that don't need a Condition at all -- just a keyword match.
    keyword: str = ""
    # BARAS's own display-mode flag: render as a brief callout (e.g. "Move
    # Out", "Spread!") instead of a numeric countdown bar -- the timing data
    # is identical either way, this only changes how the GUI/overlay shows
    # it. See timers.py's ActiveTimer.is_alert for where it actually lands.
    is_alert: bool = False
    # False when this countdown PREDICTS the next occurrence rather than
    # reporting the one that triggered it -- the callout then fires when the
    # bar reaches zero instead of when it starts. combat_start-triggered
    # timers always behave this way regardless (combat starting is never
    # itself the mechanic); this flag is for the other case: a mechanic on a
    # fixed cooldown, re-triggered by its own cast, where announcing at both
    # the cast AND the prediction would just say the same thing twice.
    # See timers.py's ActiveTimer.announce_on_start.
    announce_on_start: bool = True
    # Which instance difficulties this mechanic exists in ("story",
    # "veteran", "master"), straight from BARAS -- 953 of its 994 timers
    # carry this and the engine used to drop it entirely, so a Story-mode
    # group got 759 Veteran/Master-only mechanics called out at them.
    # Empty means "applies everywhere", which is also the safe fallback for
    # any timer whose source didn't say.
    difficulties: List[str] = field(default_factory=list)
    # Group sizes this mechanic exists at (8 / 16). ORBS ships explicit
    # 16-player variants alongside the 8-player ones; firing both means the
    # wrong one is always shouting. Empty = applies at any size.
    group_sizes: List[int] = field(default_factory=list)
    # Speak WHO the effect landed on, not just what it was. For a raid-wide
    # mechanic a healer has to react to -- "Corrosive Slime" tells you
    # nothing actionable when it lands on 8 different people across a fight;
    # "Corrosive Slime: Wunderscone" tells you exactly who to cleanse.
    # Timers scoped to target=local_player don't need this (it's you).
    announce_target: bool = False
    # What a re-trigger does while an instance of THIS timer is still running:
    #   "stack"   (default, the long-standing behaviour) start another row;
    #   "ignore"  keep the running one, start nothing -- the right thing for
    #             an effect that lands on 8 players in the same instant,
    #             which would otherwise start 8 copies of one mechanic;
    #   "restart" replace the running one with a fresh countdown.
    # Needs an `id` to find the running instance; without one it is "stack".
    retrigger: str = "stack"
    # Set at load time from the user's timer preferences (never read from or
    # written to a definition file): the timer still runs so chains off it
    # keep working, but it's silent and not shown. See apply_timer_prefs.
    hidden: bool = field(default=False, repr=False, compare=False)

    def applies_to_group_size(self, size: Optional[int]) -> bool:
        if not self.group_sizes or size is None:
            return True
        return size in self.group_sizes

    def active_in(self, phase_id: Optional[str]) -> bool:
        return not self.phases or phase_id in self.phases

    def applies_to_difficulty(self, difficulty: Optional[str]) -> bool:
        """Unscoped timers apply everywhere. An UNKNOWN difficulty (no
        AreaEntered seen yet, or an area that doesn't report one) also
        passes everything -- silently dropping real mechanics because we
        couldn't identify the mode would be far worse than the extra
        callouts this field is meant to remove."""
        if not self.difficulties or difficulty is None:
            return True
        return difficulty in self.difficulties

    def matches(self, ctx: EvalContext) -> bool:
        if self.trigger is None:
            return False
        return _evaluate_and_commit(self.trigger, self.conditions, ctx)


@dataclass
class BossDefinition:
    id: str
    name: str
    boss_names: List[str]
    phases: List[BossPhase]
    timers: List[BossTimerDef] = field(default_factory=list)
    counters: List[BossCounter] = field(default_factory=list)
    # Alternate recognition path for fights where boss_names would be too
    # generic to safely match on (e.g. an add-wave fight whose only named
    # entity is literally "Adds", which could collide with any other
    # fight's trash mobs) -- recognized via a specific ability cast instead.
    encounter_trigger: Optional[Condition] = None
    # The game's NPC *type* ids for this boss's own entities. Preferred over
    # boss_names when present, because display names are not unique: the
    # Dread Council fight and the four solo Dread Master fights log identical
    # names under different type ids, so name matching alone would recognize
    # the wrong encounter. This is what BARAS matches on.
    boss_npc_ids: List[str] = field(default_factory=list)
    # When non-empty, a death only counts toward the kill if the entity's npc
    # id is in this list. For a boss whose NAME is shared by entities that are
    # not the final boss. Styrak is the case: "Dread Master Styrak" is also the
    # name of dozens of 155-227k-HP clones (hundreds of logged deaths) and of a
    # 0.9M-3.7M mid-fight form (id ...013184) that dies once, about a minute
    # after the first dragon dies, right before the raid wipes. Counting by
    # name scored 134 of 154 Styrak "kills" on a clone and 13 of the other 20
    # on that mid-fight form. Real kills -- two dragon deaths, the final Styrak
    # at the dragon's own 15.4M / 22.5M HP dying at the very end, nobody dying
    # afterwards -- are 7. Empty by default: an id list that misses an entity
    # would otherwise never register a kill, so it is set per definition, once
    # verified against logs.
    kill_npc_ids: List[str] = field(default_factory=list)

    def counts_toward_kill(self, name: Optional[str], npc_id: Optional[str]) -> bool:
        """Whether a death of `name` (with this npc type id) is one of the
        deaths the kill is waiting on. See kill_names() and kill_npc_ids."""
        if not name or name not in self.kill_names():
            return False
        return not self.kill_npc_ids or str(npc_id) in self.kill_npc_ids

    def kill_names(self) -> List[str]:
        """Which entities must ALL die for this encounter to count as killed.

        Deliberately not the same list as boss_names. That one exists for
        RECOGNITION -- "see any of these and you're in this fight" -- so it
        legitimately contains adds: Styrak's is
        ['Kell Dragon', 'Dread Master Styrak'], and a Styrak pull kills
        dozens of Kell Dragons. Treating boss_names as the kill test scored
        74 of 92 Styrak pulls as kills, including ones nobody survived.

        The rule: entities whose name is part of the encounter's own display
        name are its bosses. That resolves 149 of the 162 bundled
        definitions carrying boss_names. The 13 it doesn't are genuine
        multi-boss encounters where every listed name IS a boss and all must
        die (Dread Council, Cartel Warlords, The Dread Guard, Trandoshans,
        Firebrand & Stormcaller, Republic Squad...), plus two whose display
        name is spelled differently from the entity ("Colosssal Monolith"
        vs "Colossal Monolith"). Falling back to the full list is correct
        for every one of them.

        Matched by name, never by boss_npc_ids: that list is flat, with no
        mapping back to which name owns each id, and Styrak's contains the
        Kell Dragon's -- it reintroduces the same bug through another door.
        Death lines always carry the entity name.
        """
        if not self.boss_names:
            return []
        display = (self.name or "").lower()
        scoped = [n for n in self.boss_names
                  if n.lower() in display or display in n.lower()]
        return scoped or list(self.boss_names)

    def matches_event(self, event: CombatEvent, ctx: Optional[EvalContext] = None) -> bool:
        # A boss at 0 health is its body. After a kill the group fights the
        # leftover adds beside it, targets it, and its lingering poisons still
        # tick in its name; counting that as the boss turned each into a
        # phantom few-second "reset" of a boss already dead (Draxus and
        # Grob'thok on a Dread Fortress log).
        source_alive = not (event.source_hp_max and event.source_hp_current == 0)
        target_alive = not (event.hp_max and event.hp_current == 0)
        if self.boss_npc_ids:
            # Definition knows its real ids -- trust ONLY those. Falling back
            # to the name here would re-introduce exactly the cross-encounter
            # collision the ids exist to resolve.
            if (
                (source_alive and event.source_npc_id in self.boss_npc_ids)
                or (target_alive and event.target_npc_id in self.boss_npc_ids)
            ):
                return True
        elif ((source_alive and event.source in self.boss_names)
                or (target_alive and event.target in self.boss_names)):
            return True
        if self.encounter_trigger is not None and ctx is not None:
            return self.encounter_trigger.matches(ctx)
        return False

    def first_phase(self) -> Optional[BossPhase]:
        return self.phases[0] if self.phases else None

    def initial_phase(self, difficulty: Optional[str] = None) -> Optional[BossPhase]:
        """The phase a fight opens in. A phase whose start trigger is
        combat_start IS the opening phase (that is how BARAS writes it), even
        when other phases were merged in ahead of it: the first listed phase
        used to win, which started Dread Council in its phase-2 transition and
        the Terror From Beyond in its second phase. With no combat_start phase
        the first listed phase is the opening one, as before."""
        for phase in self.phases:
            if (phase.start_trigger is not None
                    and _starts_on_combat_start(phase.start_trigger)
                    and phase.applies_to_difficulty(difficulty)):
                return phase
        return self.first_phase()

    def phase_by_id(self, phase_id: Optional[str]) -> Optional[BossPhase]:
        for p in self.phases:
            if p.id == phase_id:
                return p
        return None

    def timer_by_id(self, timer_id: Optional[str]) -> Optional[BossTimerDef]:
        for t in self.timers:
            if t.id == timer_id:
                return t
        return None

    def hp_phase_markers(self) -> List[float]:
        """HP% thresholds where a phase transition fires -- for drawing tick
        marks on the boss HP bar (see overlay.py's BossHealthOverlay).
        Deliberately narrow: only a phase's own DIRECT `hp_below`
        start_trigger counts, not one buried inside an any_of/all_of --
        a marker implies "the transition happens exactly here", which
        isn't true once other conditions gate it too."""
        marks = []
        for phase in self.phases:
            t = phase.start_trigger
            if t is not None and t.type == "hp_below" and t.percent is not None:
                marks.append(t.percent)
        return marks


def _definition_from_dict(data: dict) -> BossDefinition:
    """Constructs a BossDefinition straight from an already-parsed JSON
    dict -- the shared core of both _load_one (reads a bundled/user file)
    and the /api/encounters POST handler (validates+constructs from a
    request body without touching the filesystem). Raises KeyError/
    TypeError/ValueError on malformed input; callers that need a soft
    failure (like _load_one) catch it there, callers that need to report
    it to a user (the API) catch it at that layer instead."""
    phases = [
        BossPhase(
            id=p["id"], name=p.get("name", p["id"]),
            start_trigger=_load_condition(p.get("start_trigger") or p.get("trigger")),
            conditions=[_load_condition(c) for c in p.get("conditions", [])],
            end_trigger=_load_condition(p.get("end_trigger")),
            difficulties=p.get("difficulties", []),
        )
        for p in data.get("phases", [])
    ]

    counters = [
        BossCounter(
            id=c["id"], name=c.get("name", c["id"]),
            increment_on=_load_condition(c.get("increment_on")),
            decrement_on=_load_condition(c.get("decrement_on")),
            reset_on=_load_condition(c.get("reset_on")),
            initial_value=c.get("initial_value", 0),
            track_effect_stacks=_load_stack_spec(c.get("track_effect_stacks")),
        )
        for c in data.get("counters", [])
    ]

    timers = [
        BossTimerDef(
            id=t.get("id"),
            keyword=t.get("keyword", ""),
            label=t.get("label", t.get("keyword", "")),
            duration_seconds=t.get("duration_seconds", 10.0),
            warn_seconds_before=t.get("warn_seconds_before", 0.0),
            voice_alert=t.get("voice_alert", True),
            phases=t.get("phases", []),
            trigger=_load_condition(t.get("trigger")),
            conditions=[_load_condition(c) for c in t.get("conditions", [])],
            repeat_interval_seconds=t.get("repeat_interval_seconds"),
            repeat_count=t.get("repeat_count", 0),
            cancel_trigger=_load_condition(t.get("cancel_trigger")),
            is_alert=t.get("is_alert", False),
            announce_on_start=t.get("announce_on_start", True),
            difficulties=t.get("difficulties", []),
            group_sizes=[int(g) for g in t.get("group_sizes", [])],
            announce_target=t.get("announce_target", False),
            retrigger=_load_retrigger(t.get("retrigger", "stack")),
        )
        for t in data.get("timers", [])
    ]
    for t in timers:
        if t.cancel_trigger is not None and not t.id:
            print(
                f"WARNING [{data.get('id', '?')}]: timer '{t.label}' has a cancel_trigger "
                f"but no 'id' -- it will never actually be cancelled. Give it an id."
            )

    return BossDefinition(
        id=data["id"],
        name=data.get("name", data["id"]),
        boss_names=data.get("boss_names", []),
        phases=phases,
        timers=timers,
        counters=counters,
        encounter_trigger=_load_condition(data.get("encounter_trigger")),
        boss_npc_ids=[str(i) for i in data.get("boss_npc_ids", [])],
        kill_npc_ids=[str(i) for i in data.get("kill_npc_ids", [])],
    )


def _load_one(path: Path) -> Optional[BossDefinition]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    try:
        return _definition_from_dict(data)
    except (KeyError, TypeError, ValueError):
        return None


def load_definitions(*directories: Path) -> Dict[str, BossDefinition]:
    """Loads all *.json boss definitions from the given directories, in
    order -- later directories override earlier ones for the same id (so
    pass bundled dir first, user override dir last)."""
    result: Dict[str, BossDefinition] = {}
    for directory in directories:
        if not directory or not directory.exists():
            continue
        for path in sorted(directory.glob("*.json")):
            definition = _load_one(path)
            if definition is not None:
                result[definition.id] = definition
    return result


def timer_key(timer) -> str:
    """How a timer is addressed in the user's preferences: its id when it has
    one (stable across label edits), else its label."""
    return timer.id or timer.label


def apply_timer_prefs(definitions: Dict[str, BossDefinition], prefs: dict) -> None:
    """Layers the user's per-timer preferences over freshly loaded
    definitions, in place. `prefs` is {encounter_id: {timer_key: {"enabled":
    bool, "voice_alert": bool, "warn_seconds_before": float}}} -- only the
    fields the user actually changed.

    These live apart from the definition files on purpose. "Customize" copies
    a whole bundled fight into a user file that then shadows the bundled one
    forever, so a user who only wanted one timer quieter stopped receiving
    every later fix to that fight. A preference survives bundled updates
    because it names a timer, not a copy of the fight.

    Switching a timer off HIDES it rather than removing it: it keeps running
    so timers chained off its start/expiry still fire, but it makes no sound
    and isn't shown."""
    for enc_id, per_timer in (prefs or {}).items():
        definition = definitions.get(enc_id)
        if definition is None or not isinstance(per_timer, dict):
            continue
        for t in definition.timers:
            p = per_timer.get(timer_key(t))
            if not isinstance(p, dict):
                continue
            if p.get("enabled") is False:
                t.hidden = True
            if "voice_alert" in p:
                t.voice_alert = bool(p["voice_alert"])
            if "warn_seconds_before" in p:
                try:
                    t.warn_seconds_before = max(0.0, float(p["warn_seconds_before"]))
                except (TypeError, ValueError):
                    pass


def definition_fingerprint(path: Path) -> Optional[str]:
    """A short stable hash of a definition file's content (line endings
    normalised so a CRLF checkout doesn't read as a change), or None."""
    import hashlib
    try:
        raw = path.read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        return None
    return hashlib.sha1(raw).hexdigest()[:16]


def match_boss(
    definitions: Dict[str, BossDefinition], event: CombatEvent, ctx: Optional[EvalContext] = None
) -> Optional[BossDefinition]:
    for definition in definitions.values():
        if definition.matches_event(event, ctx):
            return definition
    return None
