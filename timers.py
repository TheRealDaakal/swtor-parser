"""
timers.py

ORBS-style custom timers: define a trigger (a keyword matched against an
event's ability/effect name) and a duration, and the timer engine tracks a
live countdown from the moment that trigger fires -- e.g. "warn me 3 seconds
before this boss's next Massive Slam" or "track my own cooldown on X".

Alerts:
- voice_alert: speaks the label out loud the moment the trigger fires
  (falls back to a beep if TTS isn't available -- see audio.py).
- warn_seconds_before: an additional alert fired once, when the countdown
  reaches that many seconds remaining -- e.g. a 15s timer with
  warn_seconds_before=3 speaks/beeps again at the 3-second mark, on top of
  the initial trigger alert.

Two ways a timer can end and hand off to the next mechanic:
- Self-repeat: repeat_interval_seconds/repeat_count re-arm the SAME timer
  N more times (e.g. "spawns every 90s, up to 10 times").
- Chaining: a boss timer with an `id` reports into
  TimerEngine.pop_recently_expired_ids() when it finally, permanently
  expires (after any repeats are exhausted). boss_intelligence.py uses that
  to fire a DIFFERENT timer whose trigger is "timer_expires" referencing
  this one's id -- e.g. a fixed rotation of distinct mechanics, each
  starting exactly when the previous one's window closes.

This is intentionally simple (keyword match for the legacy path, or a
Condition for the richer boss-intelligence path) -- not a general scripting
language. Manually-added rules from the Timers tab use the legacy keyword
path and don't chain. Call TimerEngine.tick() periodically (e.g. from a
GUI refresh loop) so the warn-before-expiry alert fires even between log
events.
"""

import re
import threading
import time
from dataclasses import dataclass, field
from typing import List, Optional

from log_parser import CombatEvent
import audio

# "6 charges {id}" -- the charge count SWTOR puts in an effect's value group.
_CHARGES_RE = re.compile(r"(\d+)\s+charges?", re.IGNORECASE)


def sound_layer(category: str, is_alert: bool) -> str:
    """Which overlay frame a timer is displayed in -- mirrors gui.py's
    _refresh_bar_overlays routing exactly, so a "mute this layer" toggle
    silences precisely what that frame shows. Kept here rather than in
    gui.py because the audio path needs it and must not import Tk."""
    if is_alert:
        return "alerts"
    if category == "cooldown":
        return "cooldowns"
    if category in ("dot", "hot"):
        return "dots"
    return "timers"


def _announce(label: str, audio_path: Optional[str], voice_alert: bool, category: str = "custom",
              is_alert: bool = False, boss_id: Optional[str] = None) -> None:
    """Plays a custom .wav if one's attached, otherwise falls back to the
    existing speak()-or-nothing behaviour gated by voice_alert. Attaching a
    custom sound IS the alert choice -- it replaces the spoken label rather
    than playing alongside it. category/layer/boss_id are all forwarded to
    audio.py so every mute level (Settings, per-overlay-layer, per-boss)
    applies regardless of which of the two sound paths fires."""
    layer = sound_layer(category, is_alert)
    if audio_path:
        audio.play_wav(audio_path, category=category, layer=layer, boss_id=boss_id)
    elif voice_alert:
        audio.speak(label, category=category, layer=layer, boss_id=boss_id)


def apply_alacrity(duration_seconds: float, alacrity_pct: float) -> float:
    """SWTOR's own formula: Alacrity is a positive percentage that REDUCES
    time-based values (activation time, GCD, and -- for effects flagged
    is_affected_by_alacrity -- tick interval). A dot/hot ticks a FIXED
    number of times; shrinking the interval between ticks while the tick
    count stays fixed shrinks the effect's total on-target duration too,
    same formula pattern SWTOR uses for activation time. Confirmed against
    BARAS's own dots.toml/hots.toml source (core/definitions/effects/):
    charge-based shields (Kolto Shell, Trauma Probe, Static Barrier, Force
    Armor) are explicitly NOT affected -- they're absorb-until-consumed,
    not tick-based -- while the large majority of real dots/hots are."""
    if alacrity_pct <= 0:
        return duration_seconds
    return duration_seconds / (1.0 + alacrity_pct / 100.0)


@dataclass
class TimerRule:
    keyword: str          # matched case-insensitively against ability/effect name
    label: str             # display name for the countdown, and what gets spoken
    duration_seconds: float
    only_target: Optional[str] = None  # if set, only trigger when this is the target
    only_source: Optional[str] = None  # if set, only trigger when this is the source
    voice_alert: bool = True           # speak/beep the moment the trigger fires
    warn_seconds_before: float = 0.0   # extra alert this many seconds before expiry (0 = off)
    # A specific .wav file to play instead of speaking the label -- see
    # audio.play_wav(). None (the default) keeps the existing TTS/beep
    # behaviour gated by voice_alert.
    audio_path: Optional[str] = None
    # Boss-intelligence gating: if set, this rule only arms while that boss
    # (and, if phases given, one of those phases) is the active encounter.
    # Manually-added rules from the Timers tab leave these unset, so they
    # keep working globally exactly as before.
    required_boss: Optional[str] = None
    required_phases: List[str] = field(default_factory=list)
    # "custom" (manual Timers-tab rules), "boss" (from a boss definition),
    # or "cooldown" (personal defensive-cooldown tracking) -- lets the GUI
    # show these in separate panels instead of one mixed list.
    category: str = "custom"
    # "applied" | "removed" | "cast" | None (any) -- lets the legacy keyword path
    # distinguish an effect being applied from it being removed, instead of
    # matching on name alone regardless of which. Needed for e.g. a buff
    # timer that shouldn't re-arm itself when the SAME ability name shows
    # up again in the log line that ends it.
    event_type: Optional[str] = None
    # If set, only trigger when the event's source is the detected local
    # player -- used for personal cooldowns, where a teammate casting the
    # same-named ability (e.g. two Guardians both with Saber Ward) shouldn't
    # re-trigger your own cooldown display. Ignored (permissive) until the
    # local player has actually been detected.
    only_local_player: bool = False
    # Same idea, but for buffs where WHO cast it doesn't matter -- only
    # whether it landed on you (e.g. a shield a healer put on you). Distinct
    # from only_local_player: that answers "did I cast this", this answers
    # "is this currently on me".
    only_target_is_local_player: bool = False
    # See boss_definitions.BossTimerDef.is_alert -- same flag, threaded
    # through the legacy keyword path too so a manually/boss-registered
    # TimerRule can request the callout display instead of a countdown.
    is_alert: bool = False
    # DoT/HoT registrations only (see dots_hots.py's DotHotDefinition) --
    # whether this effect's on-target duration actually shrinks with the
    # caster's alacrity. See apply_alacrity() for the formula and why only
    # some dots/hots qualify (tick-based, not charge-based).
    alacrity_affected: bool = False
    # Speaks the last N whole seconds as a countdown ("5, 4, 3, 2, 1") on
    # top of the normal start/warn/expiry alerts -- 0 (the default) is off.
    # See ActiveTimer.countdown_from for why this is a distinct field from
    # warn_seconds_before rather than an extension of it: they answer
    # different questions ("one heads-up at a custom mark" vs "count me
    # down through the final stretch") and a timer can reasonably want
    # both, or either alone.
    countdown_from: int = 0
    # A STACK ALERT rather than a timer: when the matched effect reaches this
    # many charges ON YOU, announce it once (e.g. Supercharge at 5 stacks).
    # 0 (the default) means an ordinary timer rule. A stack-alert rule starts
    # no countdown, so duration_seconds is ignored. Helpful when watching a
    # tiny buff icon is hard -- an audible cue instead of a glance.
    alert_at_stacks: int = 0

    def armed_for(self, boss_id: Optional[str], phase_id: Optional[str]) -> bool:
        if self.required_boss is None:
            return True
        if boss_id != self.required_boss:
            return False
        return not self.required_phases or phase_id in self.required_phases


@dataclass
class ActiveTimer:
    label: str
    started_at: float
    duration_seconds: float
    warn_seconds_before: float = 0.0
    warned: bool = False
    voice_alert: bool = True
    audio_path: Optional[str] = None
    # Self-repeating timer support (e.g. "spawns every 90s, up to 10 times"):
    # when this timer expires, if repeats_remaining > 0, it re-arms itself
    # with repeat_interval_seconds as the new duration instead of vanishing.
    repeat_interval_seconds: Optional[float] = None
    repeats_remaining: int = 0
    # Links back to the BossTimerDef.id that created this, so its FINAL
    # expiry (after any repeats) can be reported for chaining. None for
    # timers not tied to a boss definition (e.g. manual Timers-tab rules).
    definition_id: Optional[str] = None
    category: str = "custom"
    is_alert: bool = False
    # When set, a later start_timer() call with the same (label, category,
    # dedupe_key) refreshes this entry in place instead of appending a new
    # one -- e.g. re-landing your Kolto Probe on the SAME target restarts
    # its countdown (what the game does), but Kolto Probe on a different
    # target is a genuinely separate instance and still gets its own row.
    dedupe_key: Optional[str] = None
    # False for a countdown whose LABEL names a future event rather than the
    # event that triggered it -- e.g. a combat_start-triggered "Jealous Male"
    # 45s timer means "the add arrives 45s from now", so speaking it the
    # instant combat starts is 45s premature (reported live: "said jealous
    # male way to early"). Those announce when the countdown reaches ZERO
    # instead. True (the default) keeps the original behaviour for every
    # timer whose trigger IS the mechanic firing -- e.g. "Corrosive Slime"
    # triggered by that effect landing on you, which must be called out the
    # moment it happens, not seconds later.
    announce_on_start: bool = True
    # Which boss definition started this, for the per-encounter mute
    # (see audio.should_announce). None for custom/personal timers, which
    # no encounter toggle should ever be able to silence.
    boss_id: Optional[str] = None
    # Speaks the last N whole seconds as a countdown -- see TimerRule's own
    # field for why this is separate from warn_seconds_before. 0 = off.
    countdown_from: int = 0
    # A timer the user switched off in their preferences. It still RUNS --
    # 477 bundled timers are chained off other timers' start/expiry, so
    # removing one would silently break the ones after it -- but it makes no
    # sound and never appears in snapshot().
    hidden: bool = False
    # Next number due to be spoken, counting down from countdown_from to 1
    # then done (0). Sits inside a `while remaining <= countdown_next`
    # check in _prune_and_warn rather than a fixed per-second scheduler:
    # tick() only runs every ~500ms (gui.py's refresh loop) or on a log
    # event, so this has to notice "we're now at or past N" whenever it
    # happens to be checked, and speak every number skipped over in one
    # gap rather than silently drop them.
    countdown_next: int = field(init=False, default=0)

    def __post_init__(self):
        self.countdown_next = self.countdown_from

    def remaining(self, now: Optional[float] = None) -> float:
        now = now if now is not None else time.time()
        return max(self.duration_seconds - (now - self.started_at), 0.0)

    def expired(self, now: Optional[float] = None) -> bool:
        return self.remaining(now) <= 0.0


class TimerEngine:
    def __init__(self):
        self.rules: List[TimerRule] = []
        self.active: List[ActiveTimer] = []
        self._recently_expired_ids: List[str] = []
        # Mirror of _recently_expired_ids for the START of a boss timer, so a
        # definition can chain off "that other timer just began" as well as
        # "that other timer finally ended" (BARAS's `timer_started`).
        self._recently_started_ids: List[str] = []
        # (keyword, threshold, target) of stack alerts already announced, so
        # one doesn't repeat on every further charge change at/above the
        # threshold -- see _feed_stack_alert.
        self._stack_fired: set = set()
        # Guards all state above: fed from the background log-reader thread
        # (main.py) and read/mutated from the Tk GUI thread's refresh loop
        # (gui.py) roughly every 500ms -- without this, concurrent tick()s
        # from both threads can race in _prune_and_warn (resurrecting an
        # already-expired timer, dropping/duplicating expired-id entries,
        # double-firing voice alerts). Reentrant since feed()/tick() call
        # _prune_and_warn() and start_timer() while already holding it.
        self._lock = threading.RLock()

    def add_rule(self, rule: TimerRule) -> None:
        with self._lock:
            self.rules.append(rule)

    def remove_rule(self, index: int) -> None:
        with self._lock:
            if 0 <= index < len(self.rules):
                self.rules.pop(index)

    def start_timer(
        self, label: str, duration_seconds: float, warn_seconds_before: float = 0.0,
        voice_alert: bool = True, repeat_interval_seconds: Optional[float] = None,
        repeat_count: int = 0, definition_id: Optional[str] = None, category: str = "custom",
        is_alert: bool = False, dedupe_key: Optional[str] = None, audio_path: Optional[str] = None,
        announce_on_start: bool = True, elapsed_seconds: float = 0.0,
        boss_id: Optional[str] = None, countdown_from: int = 0, hidden: bool = False,
    ) -> None:
        """Directly starts a countdown, bypassing keyword matching -- used
        by boss_intelligence.py for the richer (non-keyword) trigger types.
        If repeat_interval_seconds is set, the timer re-arms itself that
        many times after first expiring. If definition_id is set, its FINAL
        expiry (after repeats) is reported via pop_recently_expired_ids()
        for other timers to chain off of.

        If dedupe_key is given and an active timer with the same (label,
        category, dedupe_key) already exists, that entry is refreshed in
        place instead of a new one being appended -- prevents a
        rapidly-retriggered effect (e.g. Kolto Pods ticking on the same
        target every ~0.9s) from piling up near-duplicate rows.

        elapsed_seconds backdates the countdown -- for a timer that should
        have started N seconds ago but couldn't yet. Needed because boss
        recognition can only happen once an event actually names the boss,
        which lands after the EnterCombat line it's counting from (see
        boss_intelligence._fire_combat_start_timers).

        announce_on_start=False suppresses the immediate callout and speaks
        the label when the countdown reaches ZERO instead -- see
        ActiveTimer.announce_on_start."""
        if hidden:
            # Runs for chaining, but silently.
            warn_seconds_before, voice_alert, audio_path, countdown_from = 0.0, False, None, 0
        with self._lock:
            if dedupe_key is not None:
                for t in self.active:
                    if t.label == label and t.category == category and t.dedupe_key == dedupe_key:
                        t.started_at = time.time()
                        t.duration_seconds = duration_seconds
                        t.warn_seconds_before = warn_seconds_before
                        t.warned = False
                        t.voice_alert = voice_alert
                        t.audio_path = audio_path
                        t.announce_on_start = announce_on_start
                        t.boss_id = boss_id
                        t.countdown_from = countdown_from
                        t.countdown_next = countdown_from
                        if announce_on_start:
                            _announce(label, audio_path, voice_alert, category=category,
                                      is_alert=is_alert, boss_id=boss_id)
                        return
            self.active.append(
                ActiveTimer(
                    label=label,
                    started_at=time.time() - elapsed_seconds,
                    duration_seconds=duration_seconds,
                    warn_seconds_before=warn_seconds_before,
                    voice_alert=voice_alert,
                    audio_path=audio_path,
                    repeat_interval_seconds=repeat_interval_seconds,
                    repeats_remaining=repeat_count,
                    definition_id=definition_id,
                    category=category,
                    is_alert=is_alert,
                    dedupe_key=dedupe_key,
                    announce_on_start=announce_on_start,
                    boss_id=boss_id,
                    countdown_from=countdown_from,
                    hidden=hidden,
                )
            )
            if definition_id:
                self._recently_started_ids.append(definition_id)
        if announce_on_start:
            _announce(label, audio_path, voice_alert, category=category,
                      is_alert=is_alert, boss_id=boss_id)

    def cancel_by_definition_id(self, definition_id: str) -> None:
        """Silently removes any active timer(s) tied to this boss timer
        definition -- used for cancel_trigger, where a timer stops early
        instead of running its full duration. Does not count as expiry, so
        it never fires timer_expires chains."""
        with self._lock:
            self.active = [t for t in self.active if t.definition_id != definition_id]

    def clear_boss_timers(self) -> None:
        """Drops every active timer tied to a specific boss encounter
        (boss_id is not None) -- called on pull rollover, same as
        boss_state.reset()/hot_tracker.reset()/aggro_tracker.reset().
        Without this, a mechanic countdown still ticking when the boss dies
        (or the group wipes) just keeps running: through the between-pulls
        downtime, and straight into the next pull if it starts before the
        old timer would have naturally expired -- reported live as "timers
        keep running after boss dead and before we even start fight".
        Personal/custom timers (boss_id is None -- defensive cooldowns,
        manual Timers-tab entries) are untouched; they aren't tied to any
        one encounter and shouldn't reset just because a pull ended."""
        with self._lock:
            self.active = [t for t in self.active if t.boss_id is None]

    def pop_recently_expired_ids(self) -> List[str]:
        """Returns the definition_ids of boss timers that FINALLY expired
        (repeats exhausted, if any) since the last call, and clears the
        list. Used by boss_intelligence.py to fire chained timers."""
        with self._lock:
            ids = self._recently_expired_ids
            self._recently_expired_ids = []
            return ids

    def pop_recently_started_ids(self) -> List[str]:
        """Returns the definition_ids of boss timers that STARTED since the
        last call, and clears the list -- the timer_started counterpart to
        pop_recently_expired_ids()."""
        with self._lock:
            ids = self._recently_started_ids
            self._recently_started_ids = []
            return ids

    def remaining_for_definition_id(self, definition_id: str) -> Optional[float]:
        """Seconds left on the active timer for this boss timer definition, or
        None if no instance of it is currently running. If several are somehow
        active at once, reports the one with the most time left (the newest
        arming), matching "is this mechanic still pending" intent."""
        with self._lock:
            now = time.time()
            remainings = [
                t.remaining(now) for t in self.active if t.definition_id == definition_id
            ]
            return max(remainings) if remainings else None

    def _feed_stack_alert(self, rule: "TimerRule", event: CombatEvent, haystack: str,
                          local_player_name: Optional[str]) -> None:
        """Fires rule's alert once when the matched effect's charge count on
        the local player reaches rule.alert_at_stacks, and re-arms when the
        count drops back below it or the effect ends. Caller holds the lock."""
        if rule.keyword.lower() not in haystack:
            return
        if local_player_name is not None and event.target != local_player_name:
            return  # only your own stacks -- a teammate's buff isn't your alert
        key = (rule.keyword.lower(), rule.alert_at_stacks, event.target)
        if event.is_effect_removed:
            self._stack_fired.discard(key)
            return
        m = next((_CHARGES_RE.search(v) for v in event.values if _CHARGES_RE.search(v)), None)
        if not m:
            return
        charges = int(m.group(1))
        if charges < rule.alert_at_stacks:
            self._stack_fired.discard(key)
        elif key not in self._stack_fired:
            self._stack_fired.add(key)
            # A short on-screen alert too, not just sound; start_timer also
            # speaks it (or plays the attached .wav) via announce_on_start.
            self.start_timer(
                f"{rule.label} x{rule.alert_at_stacks}", 4.0, voice_alert=rule.voice_alert,
                category="custom", is_alert=True, audio_path=rule.audio_path,
            )

    def feed(
        self, event: CombatEvent, boss_id: Optional[str] = None, phase_id: Optional[str] = None,
        local_player_name: Optional[str] = None, alacrity_pct: float = 0.0,
    ) -> None:
        with self._lock:
            if event.is_death and event.target:
                # A dead target can't still have a dot/hot ticking on it, no
                # matter what the countdown says -- SWTOR doesn't reliably
                # log a RemoveEffect line for every dot/hot at the moment of
                # death (reported live: a dot kept "ticking" on an NPC well
                # after it actually died). dot/hot ActiveTimers are keyed by
                # dedupe_key=event.target (see the dedupe_key= call below),
                # so the target's own death is a second, independent clear
                # signal alongside RemoveEffect and natural expiry. Scoped to
                # dot/hot only -- cooldown-category entries track the LOCAL
                # PLAYER's own defensives and aren't affected by some other
                # entity's death.
                self.active = [
                    t for t in self.active
                    if not (t.category in ("dot", "hot") and t.dedupe_key == event.target)
                ]
            haystack = " ".join(filter(None, [event.ability, event.effect_name])).lower()
            for rule in self.rules:
                if not rule.armed_for(boss_id, phase_id):
                    continue
                if rule.alert_at_stacks > 0:
                    self._feed_stack_alert(rule, event, haystack, local_player_name)
                    continue
                if rule.keyword.lower() not in haystack:
                    continue
                if rule.event_type == "applied" and event.is_effect_removed:
                    continue
                # A charge-shield's per-hit ModifyCharges line isn't a fresh
                # cast -- without this an "applied"-scoped rule (e.g. Kolto
                # Shell/Trauma Probe's buff timer) would refresh to full
                # duration on every single absorb, never counting down while
                # the shield is actually being used.
                if rule.event_type == "applied" and event.is_charges_modified:
                    continue
                # The AbilityActivate line (the cast itself) carries the same
                # ability name as the ApplyEffect line that follows it, so it
                # matches this rule's keyword too -- but its target defaults
                # to "=" (same as source, i.e. the CASTER), not whoever the
                # effect actually lands on. Letting it through created a
                # permanent ghost entry keyed to the caster's own name that
                # never gets refreshed again (every real tick targets the
                # actual recipient instead), showing up as "two of the same
                # DoT/HoT" -- one real, one stuck. "applied" must mean the
                # effect actually landed on something, not merely that the
                # ability was cast.
                if rule.event_type == "applied" and event.is_ability_activate:
                    continue
                if rule.event_type == "removed" and not event.is_effect_removed:
                    continue
                # The cast itself and nothing after it: an instant heal's own
                # Heal lines carry its name too and would restart the timer.
                if rule.event_type == "cast" and not event.is_ability_activate:
                    continue
                if rule.only_target and event.target != rule.only_target:
                    continue
                if rule.only_source and event.source != rule.only_source:
                    continue
                if (
                    rule.only_local_player
                    and local_player_name is not None
                    and event.source != local_player_name
                ):
                    continue
                if (
                    rule.only_target_is_local_player
                    and local_player_name is not None
                    and event.target != local_player_name
                ):
                    continue

                duration = (
                    apply_alacrity(rule.duration_seconds, alacrity_pct)
                    if rule.alacrity_affected else rule.duration_seconds
                )
                self.start_timer(
                    rule.label, duration, rule.warn_seconds_before, rule.voice_alert,
                    category=rule.category, is_alert=rule.is_alert, audio_path=rule.audio_path,
                    # "cooldown" belongs here alongside dot/hot for the same
                    # reason Kolto Pods needed it: some personal defensives
                    # (e.g. Adrenaline Rush) are themselves a periodic
                    # self-heal, so the game logs one ApplyEffect line per
                    # tick under the same ability name -- without dedup,
                    # every tick appended a fresh "Adrenaline Rush" row
                    # instead of refreshing the one already counting down.
                    dedupe_key=event.target if rule.category in ("dot", "hot", "cooldown") else None,
                    boss_id=rule.required_boss,
                    countdown_from=rule.countdown_from,
                )

            self._prune_and_warn()

    def tick(self) -> None:
        """Call periodically (independent of log events) so the
        warn-before-expiry alert fires even if no new log lines arrive."""
        with self._lock:
            self._prune_and_warn()

    def _prune_and_warn(self) -> None:
        now = time.time()
        still_active = []
        for t in self.active:
            if t.expired(now):
                if t.repeat_interval_seconds is not None and t.repeats_remaining > 0:
                    t.started_at = now
                    t.duration_seconds = t.repeat_interval_seconds
                    t.repeats_remaining -= 1
                    t.warned = False
                    t.countdown_next = t.countdown_from
                    _announce(t.label, t.audio_path, t.voice_alert, category=t.category,
                              is_alert=t.is_alert, boss_id=t.boss_id)
                    still_active.append(t)
                else:
                    # A countdown whose label names a FUTURE event has been
                    # silent until now on purpose -- reaching zero IS the
                    # mechanic, so this is the moment to call it out. Timers
                    # that already announced when they started stay silent
                    # here, exactly as before.
                    if not t.announce_on_start:
                        _announce(t.label, t.audio_path, t.voice_alert, category=t.category,
                                  is_alert=t.is_alert, boss_id=t.boss_id)
                    if t.definition_id:
                        self._recently_expired_ids.append(t.definition_id)
                continue
            if (
                t.warn_seconds_before > 0
                and not t.warned
                and t.remaining(now) <= t.warn_seconds_before
            ):
                # "X ending" is right for something currently running out;
                # for a countdown TO a mechanic, the heads-up is "X soon".
                warn_text = f"{t.label} ending" if t.announce_on_start else f"{t.label} soon"
                _announce(warn_text, t.audio_path, True, category=t.category,
                          is_alert=t.is_alert, boss_id=t.boss_id)
                t.warned = True
            # Speaks each whole second from countdown_from down to 1 as the
            # timer approaches zero -- a while loop, not an if, so a real
            # gap between tick() calls (only ~2/sec, from gui.py's refresh
            # loop) that skips past more than one threshold announces every
            # number it skipped instead of silently dropping some. No .wav
            # override here -- a custom sound doesn't make sense per-number,
            # only voice_alert gates whether this speaks at all.
            while t.countdown_next > 0 and t.remaining(now) <= t.countdown_next:
                _announce(str(t.countdown_next), None, t.voice_alert, category=t.category,
                          is_alert=t.is_alert, boss_id=t.boss_id)
                t.countdown_next -= 1
            still_active.append(t)
        self.active = still_active

    def snapshot(self, category: Optional[str] = None):
        """Returns list of (label, remaining_seconds, total_seconds, category,
        is_alert, target) sorted soonest-expiring first. Pass category to
        filter (e.g. "cooldown" for the personal-cooldowns panel vs
        everything else).

        target is dedupe_key, exposed under a clearer name here -- for
        "dot"/"hot" rows specifically it's who the effect is actually on,
        which callers need to display: an AoE DoT genuinely landing on
        several different adds at once is several REAL simultaneous rows,
        all sharing the same label with nothing else to tell them apart
        (reported live: "still showing more than one plasma probe" --
        which turned out to be four correct, distinct instances on four
        different mobs, not a duplicate bug). None for categories that
        don't key on it (boss mechanics, mainly)."""
        with self._lock:
            now = time.time()
            rows = [
                (t.label, t.remaining(now), t.duration_seconds, t.category, t.is_alert, t.dedupe_key)
                for t in self.active
                if not t.hidden and (category is None or t.category == category)
            ]
        rows.sort(key=lambda r: r[1])
        return rows
