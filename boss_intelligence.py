"""
boss_intelligence.py

Orchestrates boss recognition, general (non-linear) phase transitions,
counters, and timer firing/chaining/cancellation for the currently active
pull, using the loaded BossDefinitions. This sits alongside StatsTracker
and TimerEngine, fed the same event stream.

Unlike a strictly-linear phase model, ANY defined phase can become active
whenever its start_trigger (+ conditions) matches and it isn't already the
active phase -- so fights that cycle between phases (e.g. alternating
"boss" and "add" phases, like Red <-> Bull) are representable, not just
fights that only ever move forward.

Per event, in order:
  1. Update counters (increment/decrement/reset).
  2. Try a phase transition: check every OTHER phase's start_trigger
     (including phase_ended conditions referencing the phase we're about
     to leave), and take the first match.
  3. Process boss timers: cancel any whose cancel_trigger now matches
     (removed silently, not counted as expiry), then fire any whose
     trigger (+ conditions) matches, respecting phase scoping. Chained
     timers (trigger type "timer_expires") use
     TimerEngine.pop_recently_expired_ids(), collected at the start of
     this event's processing.
"""

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from boss_definitions import BossDefinition, EvalContext, match_boss
from log_parser import CombatEvent


@dataclass
class PhaseChange:
    boss_id: str
    boss_name: str
    phase_id: str
    phase_name: str
    at: float = field(default_factory=time.time)


class BossEncounterState:
    def __init__(self, definitions: Dict[str, BossDefinition]):
        self.definitions = definitions
        self.active_boss: Optional[BossDefinition] = None
        self.active_phase_id: Optional[str] = None
        self.history: List[PhaseChange] = []
        self.counters: Dict[str, float] = {}
        self.seen_entities: set = set()
        self.fired_hp_thresholds: set = set()
        self.fired_counter_reaches: set = set()
        # Live stack counts for counters that track an effect's stacks
        # (BossCounter.track_effect_stacks): {counter_id: {target name: n}}.
        # Per target because the same effect can be on several people at
        # once and "the highest stack on anyone" is not recoverable from a
        # running total.
        self._stacks: Dict[str, Dict[str, int]] = {}
        # Per-event scratch: which counters moved while processing the current
        # event. Cleared at the top of each feed() so `counter_changes` means
        # "changed on THIS event", not "changed at some point this pull".
        self._changed_counter_ids: set = set()
        # The EnterCombat event of the current pull, and when it arrived.
        # Held because boss recognition needs an event that actually NAMES
        # the boss, which lands after EnterCombat -- see
        # _fire_combat_start_timers().
        self._combat_start_event: Optional[CombatEvent] = None
        self._combat_start_at: Optional[float] = None
        # Instance difficulty from the most recent AreaEntered line
        # ("story"/"veteran"/"master"). Deliberately NOT cleared by reset():
        # you enter an operation once and then do many pulls inside it, so
        # the mode has to survive pull rollover. It only changes when you
        # actually zone somewhere else, which is exactly when a new
        # AreaEntered arrives.
        self.difficulty: Optional[str] = None
        self.group_size: Optional[int] = None
        # Best-effort local player detection: first player entity seen this
        # whole run (not reset between pulls). Same heuristic BARAS itself
        # uses -- not a guaranteed-correct identification in a full group,
        # but a reasonable one since it's your own client's log.
        self.local_player_name: Optional[str] = None
        # Live HP snapshot for the boss overlay -- updated from whichever
        # event most recently carried an HP fraction for an entity matching
        # active_boss.boss_names (the same selector hp_below conditions
        # already use). None until the first such event arrives.
        self.boss_hp_current: Optional[float] = None
        self.boss_hp_max: Optional[float] = None
        # Which body boss_hp_current/max describe. Matters in fights with
        # several boss_names bodies (twin bosses, a boss plus its adds): the
        # reading used to be "whichever body was hit last", so the bar jumped
        # between bodies with every hit. Now each body's HP is tracked on its
        # own and the bar follows the one the local player has TARGETED (the
        # log's own TargetSet events say which), falling back to the most
        # recently hit body when nothing is targeted.
        self.boss_hp_name: Optional[str] = None
        self._body_hp: dict = {}
        self._last_body: Optional[str] = None
        self.my_target: Optional[str] = None
        # Who the boss is currently attacking -- the target of the most
        # recent event where a boss_names entity was the SOURCE and the
        # target was a player. Multi-body encounters (several simultaneous
        # boss_names entities) can make this jump between bodies; same
        # known trade-off hp_below's selector already accepts.
        self.boss_target: Optional[str] = None

    def _note_local_player(self, event: CombatEvent) -> None:
        if self.local_player_name is not None:
            return
        if event.source_is_player and event.source:
            self.local_player_name = event.source
        elif event.target_is_player and event.target:
            self.local_player_name = event.target

    def _update_hp_and_target(self, event: CombatEvent) -> None:
        """No-op until a boss is recognized -- called both before and after
        recognition happens within the same feed() call, so the very event
        that identifies the boss can also seed its first HP/target reading
        if that line happens to carry one."""
        if self.active_boss is None:
            return
        names = self.active_boss.boss_names
        is_event = event.effect_type == "Event"
        if (is_event and event.source == self.local_player_name
                and self.local_player_name is not None):
            if event.effect_name.startswith("TargetSet"):
                self.my_target = event.target or None
            elif event.effect_name.startswith("TargetCleared"):
                self.my_target = None
        if event.target in names and event.hp_current is not None and event.hp_max:
            self._body_hp[event.target] = (event.hp_current, event.hp_max)
            # Somebody merely SELECTING a body isn't a hit on it, so it
            # doesn't make it "the most recent" one -- its HP is still taken.
            if not (is_event and event.effect_name.startswith("Target")):
                self._last_body = event.target
        if event.source in names and event.target_is_player and event.target:
            self.boss_target = event.target
        # A boss's own TargetSet is a direct statement of who it is facing,
        # better than inferring it from whoever it last hit.
        if (is_event and event.source in names and event.target_is_player and event.target
                and event.effect_name.startswith("TargetSet")):
            self.boss_target = event.target
        self._refresh_displayed_hp()

    def _refresh_displayed_hp(self) -> None:
        if self.my_target in self._body_hp:
            body = self.my_target
        elif self._body_hp:
            # Not targeting a boss body: show the biggest health pool (the
            # boss itself, not its hands/adds), the most recently hit body
            # breaking a tie between equals (twin bosses).
            body = max(self._body_hp, key=lambda n: (self._body_hp[n][1], n == self._last_body))
        else:
            return
        if body in self._body_hp:
            self.boss_hp_name = body
            self.boss_hp_current, self.boss_hp_max = self._body_hp[body]

    def boss_hp_percent(self) -> Optional[float]:
        if self.boss_hp_current is None or not self.boss_hp_max:
            return None
        return max(0.0, min(100.0, (self.boss_hp_current / self.boss_hp_max) * 100))

    def reset(self) -> None:
        """Call when a new pull starts (StatsTracker rolled over to a fresh
        Encounter) so boss/phase/counter state doesn't leak from the
        previous fight. Local player detection persists across pulls."""
        self.active_boss = None
        self.active_phase_id = None
        self.counters = {}
        self.seen_entities = set()
        self.fired_hp_thresholds = set()
        self.fired_counter_reaches = set()
        self._stacks = {}
        self._changed_counter_ids = set()
        self.boss_hp_current = None
        self.boss_hp_max = None
        self.boss_hp_name = None
        self._body_hp = {}
        self._last_body = None
        self.my_target = None
        self.boss_target = None
        self._combat_start_event = None
        self._combat_start_at = None

    def _init_counters(self) -> None:
        self.counters = {c.id: c.initial_value for c in self.active_boss.counters}
        self._stacks = {}

    def _update_counters(self, ctx: EvalContext) -> None:
        """Applies counter changes for this event, and records which counters
        actually moved so a `counter_changes` condition can react to it later
        in the same event's processing."""
        if self.active_boss is None:
            return
        for c in self.active_boss.counters:
            before = self.counters.get(c.id, c.initial_value)
            if c.track_effect_stacks is not None:
                # The value is the observed stack count, never a tally of
                # events: a generic increment here would inflate it.
                if c.reset_on and c.reset_on.matches(ctx):
                    self._stacks.pop(c.id, None)
                    self.counters[c.id] = c.initial_value
                else:
                    self.counters[c.id] = self._track_stacks(c, ctx.event)
                if self.counters[c.id] != before:
                    self._changed_counter_ids.add(c.id)
                continue
            if c.reset_on and c.reset_on.matches(ctx):
                self.counters[c.id] = c.initial_value
            else:
                if c.increment_on and c.increment_on.matches(ctx):
                    self.counters[c.id] = self.counters.get(c.id, c.initial_value) + 1
                if c.decrement_on and c.decrement_on.matches(ctx):
                    self.counters[c.id] = self.counters.get(c.id, c.initial_value) - 1
            if self.counters.get(c.id, c.initial_value) != before:
                self._changed_counter_ids.add(c.id)

    def _track_stacks(self, counter, event: CombatEvent) -> float:
        """Folds one event into the per-target stack table for `counter` and
        returns its aggregated value. Only events carrying one of the
        counter's effect ids matter. ApplyEffect starts a target at 1 (and
        leaves a higher count alone -- a refresh of a stacking effect must
        not knock it back down), `ModifyCharges (N charges)` sets it to N,
        RemoveEffect clears that target."""
        spec = counter.track_effect_stacks
        stacks = self._stacks.setdefault(counter.id, {})
        if event.effect_id in spec.effect_ids:
            who = event.target or ""
            if event.is_effect_removed:
                stacks.pop(who, None)
            elif event.is_charges_modified:
                if event.charges is not None:
                    if event.charges > 0:
                        stacks[who] = event.charges
                    else:
                        stacks.pop(who, None)
            elif (event.effect_type or "").lower() == "applyeffect":
                stacks.setdefault(who, 1)
        if not stacks:
            return counter.initial_value
        return max(stacks.values()) if spec.aggregation == "max" else sum(stacks.values())

    def _make_context(self, event: CombatEvent, expired_ids: List[str],
                       ended_ids: List[str], entered_ids: List[str],
                       active_phase_id: Optional[str] = None,
                       started_ids: Optional[List[str]] = None,
                       timer_engine=None) -> EvalContext:
        boss_names = self.active_boss.boss_names if self.active_boss else []
        return EvalContext(
            event=event, boss_names=boss_names, local_player_name=self.local_player_name,
            counters=self.counters, seen_entities=self.seen_entities,
            recently_expired_timer_ids=expired_ids, recently_ended_phase_ids=ended_ids,
            fired_hp_thresholds=self.fired_hp_thresholds, recently_entered_phase_ids=entered_ids,
            active_phase_id=active_phase_id if active_phase_id is not None else self.active_phase_id,
            fired_counter_reaches=self.fired_counter_reaches,
            recently_started_timer_ids=started_ids if started_ids is not None else [],
            changed_counter_ids=self._changed_counter_ids,
            timer_engine=timer_engine,
        )

    def feed(self, event: CombatEvent, timer_engine=None) -> Optional[PhaseChange]:
        self._note_local_player(event)
        self._update_hp_and_target(event)
        if event.is_area_entered and event.difficulty:
            self.difficulty = event.difficulty
            self.group_size = event.group_size
        if event.is_combat_start:
            self._combat_start_event = event
            self._combat_start_at = time.time()
        expired_ids = timer_engine.pop_recently_expired_ids() if timer_engine else []
        started_ids = timer_engine.pop_recently_started_ids() if timer_engine else []
        # `counter_changes` means "changed on this event" -- reset the scratch
        # set before anything can add to it.
        self._changed_counter_ids = set()

        if self.active_boss is None:
            recognition_ctx = EvalContext(
                event=event, boss_names=[], local_player_name=self.local_player_name,
                counters={}, seen_entities=self.seen_entities,
                recently_expired_timer_ids=expired_ids, recently_ended_phase_ids=[],
                fired_hp_thresholds=self.fired_hp_thresholds, recently_entered_phase_ids=[],
                active_phase_id=None,
                fired_counter_reaches=self.fired_counter_reaches,
                recently_started_timer_ids=started_ids,
                changed_counter_ids=self._changed_counter_ids,
                timer_engine=timer_engine,
            )
            matched = match_boss(self.definitions, event, recognition_ctx)
            if matched is None or not matched.phases:
                return None
            self.active_boss = matched
            self._update_hp_and_target(event)  # active_boss was still None on this event's first call above
            self._init_counters()
            first = matched.initial_phase(self.difficulty)
            self.active_phase_id = first.id
            change = PhaseChange(matched.id, matched.name, first.id, first.name)
            self.history.append(change)
            ctx = self._make_context(
                event, expired_ids, [], [first.id],
                started_ids=started_ids, timer_engine=timer_engine,
            )
            self._update_counters(ctx)
            self._process_timers(ctx, timer_engine)
            self._fire_combat_start_timers(timer_engine)
            return change

        # Build a preliminary context (no ended/entered yet) for counters
        # and for probing phase transitions.
        prelim_ctx = self._make_context(
            event, expired_ids, [], [], started_ids=started_ids, timer_engine=timer_engine,
        )
        self._update_counters(prelim_ctx)

        change, ended_id = self._try_phase_transition(prelim_ctx)
        ended_ids = [ended_id] if ended_id else []
        entered_ids = [change.phase_id] if change else []

        final_ctx = self._make_context(
            event, expired_ids, ended_ids, entered_ids,
            started_ids=started_ids, timer_engine=timer_engine,
        )
        self._process_timers(final_ctx, timer_engine)
        return change

    def _try_phase_transition(self, ctx: EvalContext):
        """Returns (PhaseChange or None, ended_phase_id or None). A phase
        only counts as "ended" (for other phases' phase_ended conditions)
        if it has an end_trigger and that independently matches THIS event
        -- otherwise phase_ended would be trivially true the instant any
        other phase's start_trigger matches, regardless of what actually
        happened.

        Two passes, since a phase can end two different ways:
        - DIRECTLY: some other phase's start_trigger matches on its own
          (e.g. a specific ability cast), with no dependency on
          phase_ended at all. That phase becomes active immediately, and
          the old phase is implicitly reported as ended (useful for a
          THIRD timer/phase elsewhere that reacts to phase_ended on it,
          even though this phase never declared its own end_trigger).
        - VIA end_trigger: nothing else's start_trigger matches directly,
          but this phase's own end_trigger does -- only then does
          phase_ended(this) become available for other phases' start
          conditions to react to (checked in a second pass), preventing
          phase_ended from being trivially true whenever the ONLY thing
          that would ever consume it is that same signal (a phase whose
          sole path back in is via phase_ended must have an explicit,
          independently-matching end_trigger on the phase it's leaving).
        """
        boss = self.active_boss
        old_phase_id = self.active_phase_id
        old_phase = boss.phase_by_id(old_phase_id)

        bare_ctx = EvalContext(
            ctx.event, ctx.boss_names, ctx.local_player_name, ctx.counters,
            ctx.seen_entities, ctx.recently_expired_timer_ids, [],
            ctx.fired_hp_thresholds, [], old_phase_id,
            fired_counter_reaches=ctx.fired_counter_reaches,
            recently_started_timer_ids=ctx.recently_started_timer_ids,
            changed_counter_ids=ctx.changed_counter_ids,
            timer_engine=ctx.timer_engine,
        )
        for phase in boss.phases:
            if phase.id == old_phase_id:
                continue
            if not phase.applies_to_difficulty(self.difficulty):
                continue
            if phase.can_start(bare_ctx):
                self.active_phase_id = phase.id
                change = PhaseChange(boss.id, boss.name, phase.id, phase.name)
                self.history.append(change)
                return change, old_phase_id

        if not (old_phase and old_phase.end_trigger and old_phase.end_trigger.matches(ctx)):
            return None, None

        ended_ids = [old_phase_id]
        for phase in boss.phases:
            if phase.id == old_phase_id:
                continue
            trial_ctx = EvalContext(
                ctx.event, ctx.boss_names, ctx.local_player_name, ctx.counters,
                ctx.seen_entities, ctx.recently_expired_timer_ids, ended_ids,
                ctx.fired_hp_thresholds, [], old_phase_id,
                fired_counter_reaches=ctx.fired_counter_reaches,
                recently_started_timer_ids=ctx.recently_started_timer_ids,
                changed_counter_ids=ctx.changed_counter_ids,
                timer_engine=ctx.timer_engine,
            )
            if not phase.applies_to_difficulty(self.difficulty):
                continue
            if phase.can_start(trial_ctx):
                self.active_phase_id = phase.id
                change = PhaseChange(boss.id, boss.name, phase.id, phase.name)
                self.history.append(change)
                return change, old_phase_id

        return None, old_phase_id

    def _process_timers(self, ctx: EvalContext, timer_engine) -> None:
        if timer_engine is None or self.active_boss is None:
            return
        for t in self.active_boss.timers:
            if t.cancel_trigger is not None and t.id and t.cancel_trigger.matches(ctx):
                timer_engine.cancel_by_definition_id(t.id)
            if not t.active_in(self.active_phase_id):
                continue
            if not t.applies_to_difficulty(self.difficulty):
                continue
            if not t.applies_to_group_size(self.group_size):
                continue
            # combat_start timers are handled by _fire_combat_start_timers()
            # instead -- they can't fire here, since recognition happens on a
            # LATER event than the EnterCombat they trigger on.
            if t.trigger is not None and t.trigger.type == "combat_start":
                continue
            if t.matches(ctx):
                if t.retrigger != "stack" and t.id:
                    left = timer_engine.remaining_for_definition_id(t.id)
                    if left is not None and left > 0:
                        if t.retrigger == "ignore":
                            continue
                        timer_engine.cancel_by_definition_id(t.id)
                label = t.label
                dedupe = None
                if t.announce_target and ctx.event.target:
                    # Name the person, and key on them: the same mechanic can
                    # be up on several people at once (88 Corrosive Slimes
                    # across 8 players in one real fight), so they must be
                    # separate rows rather than one overwriting the next.
                    label = f"{t.label}: {ctx.event.target}"
                    dedupe = ctx.event.target
                timer_engine.start_timer(
                    label, t.duration_seconds, t.warn_seconds_before, t.voice_alert,
                    repeat_interval_seconds=t.repeat_interval_seconds,
                    repeat_count=t.repeat_count, definition_id=t.id, category="boss",
                    is_alert=t.is_alert, announce_on_start=t.announce_on_start,
                    boss_id=self.active_boss.id, dedupe_key=dedupe, hidden=t.hidden,
                )

    def _fire_combat_start_timers(self, timer_engine) -> None:
        """Starts this boss's combat_start-triggered timers at the moment it
        becomes recognized, backdated to when combat ACTUALLY began.

        Recognition needs an event that names the boss, which in real logs
        lands after the EnterCombat line -- measured at +0.96s on a real
        Writhing Horror pull. By then feed() has already processed and
        discarded the EnterCombat event, so a combat_start trigger evaluated
        against any later event never matches: 91 timers across 33 bosses
        (of 1,950 total) silently never fired at all. That's why this boss's
        add timer appeared to have "no timing" -- it wasn't mistimed, it was
        never starting.

        elapsed_seconds backdates each countdown by the recognition delay so
        a 45s timer really does expire 45s after EnterCombat, not 45s after
        whenever the boss happened to get named.

        announce_on_start=False because these labels name a FUTURE event
        ("Jealous Male" = an add arrives when this hits zero), not the thing
        that triggered them -- combat starting is not the add spawning
        (reported live: "said jealous male way to early")."""
        if timer_engine is None or self.active_boss is None:
            return
        if self._combat_start_event is None:
            return
        # `is not None`, not a truthiness check -- a combat start at t=0.0 is
        # a real timestamp, not "unset".
        elapsed = (
            max(0.0, time.time() - self._combat_start_at)
            if self._combat_start_at is not None else 0.0
        )
        ctx = self._make_context(
            self._combat_start_event, [], [], [], timer_engine=timer_engine,
        )
        for t in self.active_boss.timers:
            if t.trigger is None or t.trigger.type != "combat_start":
                continue
            if not t.active_in(self.active_phase_id):
                continue
            if not t.applies_to_difficulty(self.difficulty):
                continue
            if not t.applies_to_group_size(self.group_size):
                continue
            if not t.matches(ctx):
                continue
            timer_engine.start_timer(
                t.label, t.duration_seconds, t.warn_seconds_before, t.voice_alert,
                repeat_interval_seconds=t.repeat_interval_seconds,
                repeat_count=t.repeat_count, definition_id=t.id, category="boss",
                is_alert=t.is_alert, announce_on_start=False, elapsed_seconds=elapsed,
                boss_id=self.active_boss.id, hidden=t.hidden,
            )

    def status_text(self) -> str:
        if self.active_boss is None:
            return "No boss encounter active"
        phase = self.active_boss.phase_by_id(self.active_phase_id)
        phase_name = phase.name if phase else "?"
        return f"{self.active_boss.name} \u2014 {phase_name}"
