"""Thread-safe live encounter tracking."""

import copy
import threading
import time
from typing import List, Optional

from log_parser import CombatEvent, parse_line
from stats_models import (
    Encounter, PlayerStats,
    ENCOUNTER_GAP_SECONDS, TRAILING_CAPTURE_SECONDS, NEW_PULL_MIN_GAP_SECONDS,
    MIN_ENCOUNTER_SECONDS, HISTORY_DATA_VERSION, RAID_DEFEATED_FRACTION, HISTORY_LIMIT,
    CONTINUE_MAX_HP, boss_hp_reading, continues,
)

class StatsTracker:
    """Owns the current encounter and rolls over to a fresh one once the
    trailing capture window has elapsed."""

    def __init__(self, preloaded_history: Optional[List[Encounter]] = None):
        self.current = Encounter()
        self.history: List[Encounter] = list(preloaded_history or [])[-HISTORY_LIMIT:]
        self.current_log_path: Optional[str] = None
        self.last_area_entered_line: Optional[int] = None
        # The last encounter that had real damage/healing in it -- see
        # display_encounter(). Rolling `current` over to a fresh Encounter()
        # happens on ANY event once the trailing window has passed, not just
        # a real new pull (e.g. someone popping a stim between pulls counts),
        # so without this the meter would blank out the instant that stray
        # event arrives, well before the next actual fight starts.
        self._last_meaningful: Optional[Encounter] = None
        # Wall-clock time of the last EnterCombat, for the same new-pull
        # detection the offline replay uses -- see NEW_PULL_MIN_GAP_SECONDS.
        self._last_enter_combat: Optional[float] = None
        # Guards self.current/self.history: feed() is called from the
        # background log-reader thread while snapshot()/history_snapshot()
        # are polled from the Tk GUI thread roughly every 500ms. Without
        # this, the GUI thread can iterate self.current.players.values()
        # (in Encounter.snapshot()) at the same moment the reader thread
        # inserts a new player into that dict, raising "dictionary changed
        # size during iteration" and crashing the refresh loop.
        self._lock = threading.Lock()
        # Joining a fight that carried on after combat dropped (see
        # CONTINUE_MAX_HP). A finished pull goes to History at once, so the
        # wipe review is never held back; if the next pull then shows the same
        # boss spawn at the same health, that History entry is taken back out
        # and the fight carries on in a copy of it. The copy, because the
        # history writer may still be saving the original on its own thread.
        self._boss_hp: dict = {}                  # this pull: (name, spawn id) -> last health
        self._held: Optional[Encounter] = None    # copy of the last pull, while it may carry on
        self._held_entry: Optional[Encounter] = None  # the History entry it was saved as
        self._held_hp: dict = {}
        self._since_held: list = []               # events since, to replay onto the copy

    def _release_unlocked(self) -> None:
        self._held = self._held_entry = None
        self._held_hp = {}
        self._since_held = []

    def _may_carry_on(self) -> bool:
        return any(0 < hp < CONTINUE_MAX_HP for hp in self._boss_hp.values())

    def note_boss_reading(self, event: CombatEvent, kill_names) -> Optional[Encounter]:
        """Call after boss recognition has seen `event`, with the kill names of
        the boss being fought (None if none). Returns the History entry taken
        back out when this event shows the last pull carrying on, so the
        caller can remove it from disk too; otherwise None."""
        reading = boss_hp_reading(event, kill_names)
        if reading is None:
            return None
        key, hp = reading
        with self._lock:
            taken = None
            if self._held is not None and key in self._held_hp:
                if continues(self._held_hp[key], hp):
                    taken = self._rejoin_unlocked()
                else:
                    self._release_unlocked()
            self._boss_hp[key] = hp
            return taken

    def _rejoin_unlocked(self) -> Optional[Encounter]:
        merged, entry = self._held, self._held_entry
        # Its combat did not end after all; an ExitCombat since sets it again.
        merged.exit_combat_time = None
        for ev, t, rt in self._since_held:
            merged.apply(ev, at_time=t, real_time=rt)
        hp = dict(self._held_hp)
        hp.update(self._boss_hp)
        for i in range(len(self.history) - 1, -1, -1):
            if self.history[i] is entry:
                del self.history[i]
                break
        else:
            entry = None                          # already trimmed away: nothing to take back
        if self._last_meaningful is entry or self._last_meaningful is self.current:
            self._last_meaningful = merged
        self.current = merged
        self._release_unlocked()
        self._boss_hp = hp
        return entry

    def set_log_path(self, path: str) -> Optional[Encounter]:
        """Switches to a new log file. Returns the pull that was in progress
        in the old one, if it's worth keeping.

        A pull can't continue into another file: its line numbers only mean
        something in the file they came from, and the new file's clock starts
        over. Carrying it across (crash mid-pull, then relog) saved it under
        the new file's name with the old file's lines, so Deep Dive and
        Parsely read the wrong part of the log -- and if the relog was after
        midnight, the clock ran backwards and the next pulls fused into it."""
        with self._lock:
            completed = self._keep_if_real_unlocked(self.current)
            if self._has_meter_data(self.current):
                self._last_meaningful = self.current
            self._release_unlocked()                  # a fight can't carry on into another file
            self._boss_hp = {}
            self.current_log_path = path
            self.last_area_entered_line = None
            self._last_enter_combat = None
            self.current = Encounter()
            self.current.log_path = path
            return completed

    def _keep_if_real_unlocked(self, encounter: "Encounter") -> Optional[Encounter]:
        """Adds a finished encounter to history and returns it, or returns
        None for a sliver (see feed())."""
        if (not encounter.players or encounter.duration() < MIN_ENCOUNTER_SECONDS
                or not encounter.is_real_fight()):
            return None
        self._append_history_unlocked(encounter)
        return encounter

    def _append_history_unlocked(self, encounter: "Encounter") -> None:
        """Appends and trims to HISTORY_LIMIT. Callers already inside
        `with self._lock:` use this directly; external callers (imports)
        go through add_imported_encounter() instead -- self._lock is a
        plain, non-reentrant Lock, so this must never acquire it itself."""
        self.history.append(encounter)
        if len(self.history) > HISTORY_LIMIT:
            self.history = self.history[-HISTORY_LIMIT:]

    def add_imported_encounter(self, encounter: "Encounter") -> None:
        """For callers outside this class adding an already-built Encounter
        (log merge / session import) -- takes the lock itself, unlike
        feed()/flush_current() which are already inside one. Without this,
        those importers were reaching into tracker.history.append(...)
        directly: unlocked, so a concurrent feed() on the live reader thread
        could race it, and uncapped, the actual worst case for unbounded
        growth -- a single "Import an old session log" can add hundreds of
        pulls in one loop, not just an unusually long live session."""
        with self._lock:
            self._append_history_unlocked(encounter)

    def feed(self, event: CombatEvent, at_time: Optional[float] = None,
              real_time: Optional[float] = None) -> Optional[Encounter]:
        """Feeds one event in. Returns the just-completed Encounter if this
        call caused a rollover (useful for persisting it immediately),
        otherwise None.

        at_time/real_time let the live reader hand in the log's own embedded
        timestamp instead of a raw time.time() read -- see background_reader()
        in main.py for why boundary/duration math needs that, not wall-clock.
        Defaults to time.time() so every other caller (tests, anything
        replaying without its own clock) is unaffected."""
        with self._lock:
            now = at_time if at_time is not None else time.time()
            completed = None

            if event.is_area_entered and event.line_number is not None:
                self.last_area_entered_line = event.line_number

            # A fresh EnterCombat, far enough from the last one, starts a new
            # pull even if the previous encounter never saw ExitCombat and
            # never went quiet -- see NEW_PULL_MIN_GAP_SECONDS.
            new_pull = False
            if event.is_combat_start:
                if (self._last_enter_combat is not None
                        and (now - self._last_enter_combat) >= NEW_PULL_MIN_GAP_SECONDS
                        and self.current.players):
                    new_pull = True
                self._last_enter_combat = now

            # Roll over when the previous encounter is done -- either a new
            # pull started, or it aged past its trailing window.
            if self.current.players and (new_pull or self.current.past_trailing_window(now)):
                # Slivers (looting, a stray tick, combat dropping and never
                # re-establishing) are discarded rather than persisted --
                # matches the offline replay's flush(), which has always
                # done this. Without this filter here, unifying the live
                # path with EnterCombat-based splitting (above) surfaces
                # MORE boundaries than before, and every one of them used to
                # get written to history.json unfiltered: on a real log this
                # produced 116 "completed" pulls where only 93 were real
                # fights -- confirmed by filtering to >=5s, which lands on
                # exactly 93, matching the offline count precisely.
                finished = self.current
                completed = self._keep_if_real_unlocked(finished)
                if self._has_meter_data(finished):
                    self._last_meaningful = finished
                if completed is not None:
                    # A real pull ends any wait for the one before it; a sliver
                    # between the halves (healing up) doesn't.
                    self._release_unlocked()
                    if self._may_carry_on():
                        self._held, self._held_entry = copy.deepcopy(completed), completed
                        self._held_hp = dict(self._boss_hp)
                self._boss_hp = {}
                self.current = Encounter()
                self.current.log_path = self.current_log_path
                self.current.area_entered_line = self.last_area_entered_line

            if self.current.area_entered_line is None:
                self.current.area_entered_line = self.last_area_entered_line

            try:
                self.current.apply(event, at_time=at_time, real_time=real_time)
            except Exception as exc:
                exc.completed_pull = completed  # already rolled over: still needs saving
                raise
            if self._held is not None:
                self._since_held.append((event, at_time, real_time))
            return completed

    def flush_current(self) -> Optional[Encounter]:
        """Closes out the in-flight encounter and returns it, or None if
        there's nothing worth keeping.

        feed() only rolls over when the NEXT event arrives, so without this
        the last pull of a session is never appended to history and never
        persisted -- close the app after your final boss and it's gone.
        Measured on a real log: a 144.7s, 10-player pull silently lost.

        Slivers under MIN_ENCOUNTER_SECONDS are dropped rather than saved:
        quitting during looting or a stray DoT tick shouldn't leave a junk
        row in History."""
        with self._lock:
            completed = self._keep_if_real_unlocked(self.current)
            if completed is None:
                return None
            self._release_unlocked()
            self._boss_hp = {}
            self.current = Encounter()
            self.current.log_path = self.current_log_path
            self.current.area_entered_line = self.last_area_entered_line
            return completed

    @staticmethod
    def _has_meter_data(encounter: "Encounter") -> bool:
        return any(
            p.damage_done > 0 or p.healing_done > 0 for p in encounter.players.values()
        )

    def _display_encounter_unlocked(self) -> Encounter:
        if self._has_meter_data(self.current):
            return self.current
        if self._last_meaningful is not None:
            return self._last_meaningful
        return self.current

    def display_encounter(self) -> Encounter:
        """Which encounter the meter/overlays should show right now: the
        live one if it already has real damage/healing in it, otherwise the
        last one that did -- so a just-finished pull's numbers stay on
        screen through the between-pulls downtime instead of blanking the
        moment `current` rolls over to a fresh, empty Encounter(). Switches
        back to the live encounter the instant it lands its own first real
        hit."""
        with self._lock:
            return self._display_encounter_unlocked()

    def fight_started_after(self, line_number: int, log_path: Optional[str] = None) -> bool:
        """True once a real fight (damage dealt or taken) has begun in the live
        encounter at a log line past `line_number` -- i.e. the next pull is under
        way. Any fight in a file other than `log_path` is later too. Locked: feed() mutates the encounter's players on the reader thread."""
        with self._lock:
            cur = self.current
            if cur.start_line is None or not cur.is_real_fight():
                return False
            return cur.start_line > line_number or (log_path is not None and cur.log_path != log_path)

    def snapshot(self):
        with self._lock:
            enc = self._display_encounter_unlocked()
            return enc.snapshot(), enc.duration()

    def history_snapshot(self):
        """Returns list of (index, duration, rows, real_start_time) for
        completed encounters, most recent first."""
        with self._lock:
            out = []
            for i, enc in enumerate(reversed(self.history)):
                out.append((len(self.history) - i, enc.duration(), enc.snapshot(), enc.real_start_time))
            return out
