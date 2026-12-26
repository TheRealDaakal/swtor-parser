"""
Covers main.CharacterSettingsHolder -- the Alacrity % setting SWTOR's
combat log never reports directly (see alacrity.py's own docstring), so
it's a manually-entered per-character value instead. Read from the
background log-reader thread every event (sync_for_character, cheap
unless the character actually changed) and written from the web UI's
Overlays tab (set_alacrity_pct).

Isolated from the real %APPDATA%\\swtor-parser the same way other tests
avoid depending on real machine state: APPDATA is monkeypatched to a
pytest tmp_path before any storage.py call.
"""
import pytest

import storage
from conftest import log_line
from main import CharacterSettingsHolder, background_reader, PHASE_ALERT_SECONDS


def _isolate_appdata(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))


def test_defaults_to_zero_with_no_character_known(monkeypatch, tmp_path):
    _isolate_appdata(monkeypatch, tmp_path)
    holder = CharacterSettingsHolder()
    assert holder.alacrity_pct == 0.0
    assert holder.character is None


def test_sync_loads_the_saved_value_for_a_newly_seen_character(monkeypatch, tmp_path):
    _isolate_appdata(monkeypatch, tmp_path)
    layout = storage.load_overlay_layout("Voidkeeper")
    layout["alacrity_pct"] = 12.5
    storage.save_overlay_layout(layout, character="Voidkeeper")

    holder = CharacterSettingsHolder()
    holder.sync_for_character("Voidkeeper")
    assert holder.alacrity_pct == 12.5
    assert holder.character == "Voidkeeper"


def test_sync_is_a_cheap_noop_for_the_same_character(monkeypatch, tmp_path):
    """Re-syncing the SAME character must not re-read from disk -- verified
    by changing the on-disk value after the first sync and confirming the
    in-memory value doesn't pick it up (would only happen on an actual
    character change, or an explicit set_alacrity_pct call)."""
    _isolate_appdata(monkeypatch, tmp_path)
    holder = CharacterSettingsHolder()
    holder.sync_for_character("Voidkeeper")
    assert holder.alacrity_pct == 0.0

    layout = storage.load_overlay_layout("Voidkeeper")
    layout["alacrity_pct"] = 99.0
    storage.save_overlay_layout(layout, character="Voidkeeper")

    holder.sync_for_character("Voidkeeper")  # same character again
    assert holder.alacrity_pct == 0.0, "must not re-read disk for a character that hasn't changed"


def test_switching_characters_reloads_the_new_characters_own_value(monkeypatch, tmp_path):
    _isolate_appdata(monkeypatch, tmp_path)
    for name, pct in (("Voidkeeper", 12.5), ("Emberlash", 5.0)):
        layout = storage.load_overlay_layout(name)
        layout["alacrity_pct"] = pct
        storage.save_overlay_layout(layout, character=name)

    holder = CharacterSettingsHolder()
    holder.sync_for_character("Voidkeeper")
    assert holder.alacrity_pct == 12.5

    holder.sync_for_character("Emberlash")  # alt-swap mid-session
    assert holder.alacrity_pct == 5.0
    assert holder.character == "Emberlash"

    holder.sync_for_character(None)  # character no longer known (e.g. log switched)
    assert holder.alacrity_pct == 0.0


def test_set_alacrity_pct_updates_in_memory_immediately(monkeypatch, tmp_path):
    """The very next dot/hot to fire must see the new value -- no restart,
    no re-sync needed, since set_alacrity_pct comes from the user actively
    saving it via the web UI while a character is already known."""
    _isolate_appdata(monkeypatch, tmp_path)
    holder = CharacterSettingsHolder()
    holder.sync_for_character("Voidkeeper")
    holder.set_alacrity_pct(7.5)
    assert holder.alacrity_pct == 7.5


def test_set_alacrity_pct_persists_for_next_launch(monkeypatch, tmp_path):
    _isolate_appdata(monkeypatch, tmp_path)
    holder = CharacterSettingsHolder()
    holder.sync_for_character("Voidkeeper")
    holder.set_alacrity_pct(7.5)

    # Simulates an app restart: a fresh holder, re-synced from disk.
    fresh_holder = CharacterSettingsHolder()
    fresh_holder.sync_for_character("Voidkeeper")
    assert fresh_holder.alacrity_pct == 7.5


def test_set_alacrity_pct_with_no_character_known_does_not_crash_or_persist_anywhere():
    """Defensive: web_server.py's handler already guards this case (returns
    a 400 before ever calling set_alacrity_pct), but the holder itself
    must not blow up if called anyway."""
    holder = CharacterSettingsHolder()
    holder.set_alacrity_pct(10.0)  # no character synced yet
    assert holder.alacrity_pct == 10.0
    assert holder.character is None


# ---------------------------------------------------------------------
# background_reader's phase-change -> is_alert timer wiring. Covers the
# actual reader loop (not just TimerEngine.start_timer() in isolation,
# already covered by tests/test_timers.py) by monkeypatching
# log_watcher.watch_folder to replay synthetic lines through the real
# function.

class _NullHistoryWriter:
    def submit(self, encounter):
        pass  # no pull ever completes in this short synthetic feed

    def retract(self, encounter):
        pass


def test_a_real_phase_transition_starts_an_is_alert_phase_timer(monkeypatch, tmp_path, sim_clock):
    """A genuine phase transition should start a voice_alert/is_alert timer
    carrying the new phase's name (main.py's PHASE_ALERT_SECONDS block), so
    "burn phase started" gets called out rather than only updating the
    passive header text.

    The INITIAL phase deliberately does NOT announce. It's assigned the
    moment the boss is recognized, which is just "the fight started", not a
    transition -- and 133 of the 163 bundled bosses name it something
    generic ("Main", "Phase 1"). Measured on a real 46-pull raid log, that
    meant the app said "Main" 26 times in one session, purely because pulls
    kept starting."""
    import main
    import log_watcher
    from stats import StatsTracker
    from timers import TimerEngine
    from boss_definitions import _definition_from_dict
    from boss_intelligence import BossEncounterState
    from dots_hots import HotTracker
    from taunt_tracker import TauntTracker
    from aggro_tracker import AggroTracker
    from resource_tracker import ResourceTracker
    from auto_profile import AreaProfileSwitcher
    from main import StatusHolder, CharacterSettingsHolder

    monkeypatch.setenv("APPDATA", str(tmp_path))

    definition = _definition_from_dict({
        "id": "test_boss", "name": "Test Boss", "boss_names": ["Test Boss"],
        "phases": [
            {"id": "p1", "name": "Phase 1"},
            {"id": "p2", "name": "Phase 2 (Burn)", "start_trigger": {"type": "hp_below", "percent": 50}},
        ],
    })

    tracker = StatsTracker()
    timer_engine = TimerEngine()
    boss_state = BossEncounterState({"test_boss": definition})
    hot_tracker = HotTracker()
    taunt_tracker = TauntTracker()
    aggro_tracker = AggroTracker()
    resource_tracker = ResourceTracker()
    status = StatusHolder()
    character_settings = CharacterSettingsHolder()

    log_path = tmp_path / "combat.txt"
    log_path.write_text("", encoding="cp1252")  # find_last_area_entered_line just needs a real file to open

    lines = [
        # Recognizes the boss and enters phase 1 (the initial phase).
        log_line("00:00:00.000", "Test Boss", ability="Intro", effect_name="AbilityActivate {1}"),
        # Player damages the boss down to 40% -- phase 2's hp_below(50) start_trigger.
        log_line("00:00:01.000", "@Player#1", target="Test Boss", ability="Smash",
                  effect_name="Damage {2}", amount="600000", target_hp="400000/1000000"),
    ]

    def fake_watch_folder(log_dir, poll_interval=0.25, on_error=None):
        for i, raw in enumerate(lines, 1):
            yield (str(log_path), i, raw)

    monkeypatch.setattr(log_watcher, "watch_folder", fake_watch_folder)

    main.background_reader(
        str(tmp_path), tracker, timer_engine, boss_state, hot_tracker, taunt_tracker,
        aggro_tracker, resource_tracker, AreaProfileSwitcher(), status, _NullHistoryWriter(),
        character_settings,
    )

    assert status.text == f"Watching: {tmp_path}", f"reader loop hit an unexpected error: {status.text}"

    phase_alerts = [t for t in timer_engine.active if t.category == "phase"]
    labels = sorted(t.label for t in phase_alerts)
    assert labels == ["Phase 2 (Burn)"], (
        f"only the real transition should announce, not the initial phase; got {labels}"
    )
    for t in phase_alerts:
        assert t.is_alert is True
        assert t.voice_alert is True
        assert t.duration_seconds == PHASE_ALERT_SECONDS


def test_pull_duration_and_boss_timers_survive_a_real_reader_pass(monkeypatch, tmp_path, sim_clock):
    """Regression test for two real, live-reported bugs, both fixed in
    background_reader() itself rather than in isolation:

    1. Pull duration/boundary math must come from the log's own embedded
       timestamps, not wall-clock -- see the "buffered log writes" fix.
       This test's own synthetic line-feed is the adversarial case that
       exposed the bug: log_watcher.watch_folder() (faked here, just like
       the phase-transition test above) yields every line back-to-back in
       a tight loop with no real delay between them, exactly like draining
       a backlog after a poll cycle catches up. If duration math ever
       reads wall-clock again, this test's pull would compute a near-zero
       duration (the whole synthetic feed runs in a fraction of a real
       second) instead of the ~6s the log lines actually span.

    2. A boss-scoped timer still active when a pull rolls over must be
       cleared (TimerEngine.clear_boss_timers()), not left running into
       the next pull -- reported live as "timers keep running after boss
       dead and before we even start fight".
    """
    import main
    import log_watcher
    from stats import StatsTracker
    from timers import TimerEngine
    from boss_definitions import _definition_from_dict
    from boss_intelligence import BossEncounterState
    from dots_hots import HotTracker
    from taunt_tracker import TauntTracker
    from aggro_tracker import AggroTracker
    from resource_tracker import ResourceTracker
    from auto_profile import AreaProfileSwitcher
    from main import StatusHolder, CharacterSettingsHolder

    monkeypatch.setenv("APPDATA", str(tmp_path))

    definition = _definition_from_dict({
        "id": "test_boss", "name": "Test Boss", "boss_names": ["Test Boss"],
        "phases": [{"id": "p1", "name": "Phase 1"}],
        # Deliberately long -- must still be "active" (not naturally
        # expired) when pull 2 starts, so its absence afterward can only be
        # explained by clear_boss_timers() actually firing on rollover.
        "timers": [{
            "id": "enrage", "label": "Enrage", "duration_seconds": 120.0,
            "trigger": {"type": "combat_start"},
        }],
    })

    tracker = StatsTracker()
    timer_engine = TimerEngine()
    boss_state = BossEncounterState({"test_boss": definition})
    hot_tracker = HotTracker()
    taunt_tracker = TauntTracker()
    aggro_tracker = AggroTracker()
    resource_tracker = ResourceTracker()
    status = StatusHolder()
    character_settings = CharacterSettingsHolder()

    log_path = tmp_path / "combat.txt"
    log_path.write_text("", encoding="cp1252")

    lines = [
        log_line("00:00:00.000", "@Player#1", effect_type="Event", effect_name="EnterCombat {1}"),
        # Names the boss so it gets recognized (recognition needs a later
        # event than EnterCombat itself -- see _fire_combat_start_timers'
        # own docstring on why that matters).
        log_line("00:00:00.500", "Test Boss", ability="Intro {1}", effect_name="AbilityActivate {1}"),
        log_line("00:00:01.000", "@Player#1", target="Test Boss", ability="Smash {1}",
                 effect_name="Damage {2}", amount="50000"),
        log_line("00:00:05.000", "@Player#1", target="Test Boss", ability="Smash {1}",
                 effect_name="Damage {2}", amount="50000"),
        log_line("00:00:06.000", "@Player#1", effect_type="Event", effect_name="ExitCombat {1}"),
        # 40s after pull 1's OWN EnterCombat -- past NEW_PULL_MIN_GAP_SECONDS
        # (30s) regardless of exactly when ExitCombat landed, so this must
        # roll pull 1 over into history and start a fresh pull 2.
        log_line("00:00:40.000", "@Player#1", effect_type="Event", effect_name="EnterCombat {1}"),
    ]

    def fake_watch_folder(log_dir, poll_interval=0.25, on_error=None):
        for i, raw in enumerate(lines, 1):
            yield (str(log_path), i, raw)

    monkeypatch.setattr(log_watcher, "watch_folder", fake_watch_folder)

    main.background_reader(
        str(tmp_path), tracker, timer_engine, boss_state, hot_tracker, taunt_tracker,
        aggro_tracker, resource_tracker, AreaProfileSwitcher(), status, _NullHistoryWriter(),
        character_settings,
    )

    assert status.text == f"Watching: {tmp_path}", f"reader loop hit an unexpected error: {status.text}"

    assert len(tracker.history) == 1, "pull 1 must have rolled over into history"
    completed = tracker.history[0]
    assert completed.duration() == pytest.approx(6.0, abs=0.01), (
        "duration must come from the log's own timestamps (00:00:00 -> "
        "00:00:06), not wall-clock -- this whole synthetic feed runs in a "
        f"fraction of a real second; got {completed.duration()}"
    )
    assert completed.players["Player"].damage_done == 100000.0

    boss_timers_still_active = [t for t in timer_engine.active if t.boss_id == "test_boss"]
    assert boss_timers_still_active == [], (
        "the Enrage timer from pull 1 must be cleared on rollover, not "
        f"still running into pull 2; found {boss_timers_still_active}"
    )


def _hots_after_reading(monkeypatch, tmp_path, lines):
    """Runs (file name, raw line) pairs through the real reader loop and
    returns who the HoT overlays would show."""
    import main
    import log_watcher
    from stats import StatsTracker
    from timers import TimerEngine
    from boss_intelligence import BossEncounterState
    from dots_hots import HotTracker
    from taunt_tracker import TauntTracker
    from aggro_tracker import AggroTracker
    from resource_tracker import ResourceTracker
    from auto_profile import AreaProfileSwitcher
    from main import StatusHolder

    monkeypatch.setenv("APPDATA", str(tmp_path))
    for name in {name for name, _ in lines}:
        (tmp_path / name).write_text("", encoding="cp1252")

    def fake_watch_folder(log_dir, poll_interval=0.25, on_error=None):
        for i, (name, raw) in enumerate(lines, 1):
            yield (str(tmp_path / name), i, raw)

    monkeypatch.setattr(log_watcher, "watch_folder", fake_watch_folder)
    monkeypatch.setattr(log_watcher, "find_local_player_name", lambda path: "Player")

    tracker, hot_tracker, status = StatsTracker(), HotTracker(), StatusHolder()
    main.background_reader(
        str(tmp_path), tracker, TimerEngine(), BossEncounterState({}), hot_tracker,
        TauntTracker(), AggroTracker(), ResourceTracker(), AreaProfileSwitcher(), status,
        _NullHistoryWriter(), CharacterSettingsHolder(),
    )
    assert status.text == f"Watching: {tmp_path}", status.text
    return tracker, [r["target"] for r in hot_tracker.expiring()]


def _shell_on(timestamp, who):
    return log_line(timestamp, "@Player#1", target=f"@{who}#2", ability="Kolto Shell {1}",
                    effect_name="Kolto Shell {1}")


def test_a_shell_put_up_before_the_pull_is_still_shown_once_it_starts(monkeypatch, tmp_path, sim_clock):
    """Reported live: the HoT overlays said "all covered" with shells up.
    Every pull rollover wiped the HoT tracker, but Kolto Shell lasts 180 s
    and is put up between pulls -- on one real night 46 of 75 pull changes
    wiped shells that were still running."""
    fight = [
        log_line("00:00:00.000", "@Player#1", effect_type="Event", effect_name="EnterCombat {1}"),
        log_line("00:00:01.000", "@Player#1", target="Some Mob", ability="Smash {1}",
                 effect_name="Damage {2}", amount="50000"),
        log_line("00:00:06.000", "@Player#1", effect_type="Event", effect_name="ExitCombat {1}"),
        _shell_on("00:00:10.000", "Tank"),
        log_line("00:00:40.000", "@Player#1", effect_type="Event", effect_name="EnterCombat {1}"),
    ]
    tracker, shown = _hots_after_reading(monkeypatch, tmp_path, [("a.txt", l) for l in fight])
    assert len(tracker.history) == 1, "the second EnterCombat must have started a new pull"
    assert shown == ["Tank"]


def test_a_new_log_file_starts_with_no_hots(monkeypatch, tmp_path, sim_clock):
    """After a crash + relog the old file never logs the removals."""
    _, shown = _hots_after_reading(monkeypatch, tmp_path, [
        ("a.txt", _shell_on("00:00:01.000", "Tank")),
        ("b.txt", _shell_on("00:00:02.000", "Healer")),
    ])
    assert shown == ["Healer"]
