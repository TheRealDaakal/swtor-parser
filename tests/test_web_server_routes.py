"""Covers the local web UI's HTTP routes that test_corpus_api.py doesn't --
history, timer rules, overlays, character/parsely/cleanup/audio settings,
and the encounter editor's read/write/delete paths.

Exercised against a real server on a real ephemeral-port socket, same
pattern as test_corpus_api.py: the thing most likely to break here is
routing, query-string/body parsing, and index-mapping arithmetic (e.g.
"the display index is 0-based among CUSTOM rules only"), none of which a
direct handler-method call would exercise realistically. The encounter
editor's path-traversal guard in particular is only meaningful as an
HTTP-level property, since the real attack surface is a URL-encoded
path segment that unquote() turns into a literal "/" before
_safe_encounter_id ever sees it.
"""
import json
import queue
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import log_watcher
import storage
from app_runtime import CharacterSettingsHolder
from boss_definitions import _definition_from_dict
from boss_intelligence import BossEncounterState
from conftest import log_line
from gui import OverlayManager
from stats import Encounter, PlayerStats, StatsTracker
from taunt_tracker import TauntTracker
from timers import TimerEngine
from web_server import make_server


class _Status:
    text = "test"


class _FakeOverlayManager:
    """Stands in for gui.py's OverlayManager: overlay_state/toggle_overlay/
    set_lock/clear_all never touch Tk (they just update plain dict/bool
    state and queue work for the Tk thread to drain later), so the real
    methods can be borrowed directly without a live display -- same
    technique tests/test_overlay_layout.py already uses for the same class."""

    overlay_state = OverlayManager.overlay_state
    toggle_overlay = OverlayManager.toggle_overlay
    set_lock = OverlayManager.set_lock
    clear_all = OverlayManager.clear_all
    set_overlay_opacity = OverlayManager.set_overlay_opacity
    # list_profiles/delete_profile are pure storage reads/writes in the real
    # class too; save_profile/apply_profile just validate and enqueue (the
    # part that actually touches Tk -- reading window geometry, tearing
    # down/rebuilding Toplevels -- runs on the Tk thread via _drain_commands,
    # which nothing here ever drives, so these routes are only checked for
    # correct validation/wiring; full save->apply persistence is covered
    # against a real _Manager stand-in in test_overlay_layout.py).
    toggle_lock = OverlayManager.toggle_lock
    list_profiles = OverlayManager.list_profiles
    save_profile = OverlayManager.save_profile
    apply_profile = OverlayManager.apply_profile
    delete_profile = OverlayManager.delete_profile

    def __init__(self):
        self._overlay_state = {"dps": False, "hps": False}
        self._locked = False
        self._opacity = {}
        self._commands = queue.Queue()

    def set_lock_hotkey(self, combo):
        # Same validation as the real method; no OS registration here.
        from hotkeys import normalize_combo
        combo = (combo or "").strip() or None
        try:
            combo = normalize_combo(combo) if combo else None
        except ValueError as exc:
            return str(exc)
        self._lock_hotkey_combo = combo
        return None


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A real server on an ephemeral port with a real (but empty/isolated)
    tracker/timer_engine/boss_state, an encounter-editor directory pair,
    and character_settings -- everything do_GET/do_POST can reach into.
    Returns (base_url, tracker, timer_engine, boss_state, character_settings,
    user_boss_dir)."""
    monkeypatch.setenv("APPDATA", str(tmp_path))
    tracker = StatsTracker()
    timer_engine = TimerEngine()
    defs = {"tb": _definition_from_dict({
        "id": "tb", "name": "Test Boss", "boss_names": ["Test Boss"],
    })}
    boss_state = BossEncounterState(defs)
    character_settings = CharacterSettingsHolder()
    bundled_boss_dir = tmp_path / "bundled_bosses"
    bundled_boss_dir.mkdir()
    user_boss_dir = tmp_path / "user_bosses"

    srv = make_server(
        tracker, timer_engine, boss_state, TauntTracker(), _FakeOverlayManager(), _Status(),
        port=0, character_settings=character_settings,
        bundled_boss_dir=bundled_boss_dir, user_boss_dir=user_boss_dir,
    )
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", tracker, timer_engine, boss_state, character_settings, user_boss_dir
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _parse_body(raw: bytes):
    # The catch-all 404 (unmatched route) sends plain text, not JSON --
    # every real route sends JSON, so falling back to the raw text lets a
    # test assert on "this fell through to the catch-all" too instead of
    # crashing on the json.loads() call before the assertion even runs.
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw.decode("utf-8", errors="replace")


def _get(base, path):
    with urllib.request.urlopen(base + path, timeout=30) as r:
        return r.status, _parse_body(r.read())


def _get_status(base, path):
    try:
        with urllib.request.urlopen(base + path, timeout=30) as r:
            return r.status, _parse_body(r.read())
    except urllib.error.HTTPError as e:
        return e.code, _parse_body(e.read())


def _post(base, path, payload=None):
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method="POST",
                                  headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, _parse_body(r.read())
    except urllib.error.HTTPError as e:
        return e.code, _parse_body(e.read())


def _add_pull(tracker, label=None, players=None, log_path=None, start_line=None, end_line=None):
    enc = Encounter(label=label)
    enc.start_time = 0.0
    enc.last_activity = 10.0
    for name, dmg in (players or {"Dps": 5000.0}).items():
        p = PlayerStats(name=name, is_player=True)
        p.damage_done = dmg
        enc.players[name] = p
    enc.log_path = log_path
    enc.start_line = start_line
    enc.end_line = end_line
    tracker.history.append(enc)
    return enc


def _write_sample_log(tmp_path, name="sample.txt"):
    """A small, realistic combat log with something for every route that
    reads real log content to work with: two identical-ability hits from
    the same player (rotation_segments needs >=2 occurrences of its
    keyword to bound a segment), a boss recognized via an AbilityActivate
    naming it, incoming damage immediately before a death (so forensics
    has a real "who dealt the killing blows" window to report), and a
    clean EnterCombat/ExitCombat bracket (so replay_pulls/merge_logs see
    one real, complete pull)."""
    lines = [
        log_line("00:00:00.000", "@Player#1", effect_type="Event", effect_name="EnterCombat {1}"),
        log_line("00:00:00.500", "Test Boss", ability="Intro {1}", effect_name="AbilityActivate {1}"),
        log_line("00:00:01.000", "@Player#1", target="Test Boss", ability="Smash {1}",
                 effect_name="Damage {2}", amount="1000"),
        log_line("00:00:02.000", "@Player#1", target="Test Boss", ability="Smash {1}",
                 effect_name="Damage {2}", amount="1200"),
        log_line("00:00:02.500", "Test Boss", target="@Player#1", ability="Slam {1}",
                 effect_name="Damage {2}", amount="50000", target_hp="0/50000"),
        log_line("00:00:03.000", "Test Boss", target="@Player#1", ability="Slam {1}",
                 effect_type="Event", effect_name="Death {2}", target_hp="0/50000"),
        # Past MIN_ENCOUNTER_SECONDS (5.0s) from the 00:00:00 EnterCombat --
        # replay_pulls()/merge_logs() silently discard anything shorter as
        # a trivial sliver, which a 4s pull here would have been.
        log_line("00:00:06.000", "@Player#1", effect_type="Event", effect_name="ExitCombat {1}"),
    ]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="cp1252")
    return path


# --------------------------------------------------------------- history

class TestHistoryRoutes:
    def test_empty_history_is_an_empty_list(self, env):
        base, *_ = env
        status, body = _get(base, "/api/history")
        assert status == 200 and body == []

    def test_history_detail_and_out_of_range(self, env):
        base, tracker, *_ = env
        _add_pull(tracker, label="Test Boss")
        status, body = _get(base, "/api/history/1")
        assert status == 200 and body["label"] == "Test Boss"

        status, body = _get_status(base, "/api/history/99")
        assert status == 404

    def test_player_breakdown_unknown_player_is_404(self, env):
        base, tracker, *_ = env
        _add_pull(tracker)
        status, body = _get_status(base, "/api/history/1/player/Nobody")
        assert status == 404

    def test_player_breakdown_known_player(self, env):
        base, tracker, *_ = env
        _add_pull(tracker, players={"Dps": 8000.0})
        status, body = _get(base, "/api/history/1/player/Dps")
        assert status == 200 and body["name"] == "Dps"

    def test_compare_two_pulls(self, env):
        base, tracker, *_ = env
        _add_pull(tracker, label="Pull 1")
        _add_pull(tracker, label="Pull 2")
        status, body = _get(base, "/api/history/compare?a=1&b=2")
        assert status == 200
        assert body["a"]["label"] == "Pull 1"
        assert body["b"]["label"] == "Pull 2"

    def test_compare_invalid_pull_numbers(self, env):
        base, *_ = env
        status, body = _get_status(base, "/api/history/compare?a=x&b=2")
        assert status == 400


# --------------------------------------------------------------- timer_rules

class TestTimerRules:
    def test_add_list_and_delete_a_custom_rule(self, env):
        base, *_ = env
        status, body = _post(base, "/api/timer_rules",
                              {"keyword": "Slam", "label": "Slam!", "duration": 10.0})
        assert status == 200 and body["ok"] is True

        status, body = _get(base, "/api/timer_rules")
        assert status == 200 and len(body) == 1 and body[0]["label"] == "Slam!"

        status, body = _post(base, "/api/timer_rules/delete", {"index": 0})
        assert status == 200 and body["ok"] is True

        status, body = _get(base, "/api/timer_rules")
        assert body == []

    def test_countdown_from_persists_through_get_and_the_real_rule(self, env):
        base, _tracker, timer_engine, *_ = env
        status, body = _post(base, "/api/timer_rules",
                              {"keyword": "Slam", "duration": 10.0, "countdown_from": 5})
        assert status == 200

        status, body = _get(base, "/api/timer_rules")
        assert body[0]["countdown_from"] == 5

        rule = next(r for r in timer_engine.rules if r.category == "custom")
        assert rule.countdown_from == 5

    def test_a_stack_alert_needs_no_duration_and_round_trips(self, env):
        base, _tracker, timer_engine, *_ = env
        status, body = _post(base, "/api/timer_rules",
                             {"keyword": "Supercharge", "alert_at_stacks": 5})   # no duration at all
        assert status == 200
        status, body = _get(base, "/api/timer_rules")
        assert body[0]["alert_at_stacks"] == 5
        rule = next(r for r in timer_engine.rules if r.category == "custom")
        assert rule.alert_at_stacks == 5 and rule.duration_seconds == 0.0

    def test_a_plain_rule_without_a_duration_is_still_rejected(self, env):
        base, *_ = env
        status, body = _post(base, "/api/timer_rules", {"keyword": "Slam"})
        assert status == 400 and "duration" in body["error"]

    def test_countdown_from_defaults_to_zero_and_rejects_garbage_quietly(self, env):
        base, *_ = env
        status, body = _post(base, "/api/timer_rules",
                              {"keyword": "Slam", "duration": 10.0, "countdown_from": "not a number"})
        assert status == 200
        status, body = _get(base, "/api/timer_rules")
        assert body[0]["countdown_from"] == 0

    def test_add_rejects_missing_keyword(self, env):
        base, *_ = env
        status, body = _post(base, "/api/timer_rules", {"duration": 10.0})
        assert status == 400

    def test_add_rejects_invalid_duration(self, env):
        base, *_ = env
        status, body = _post(base, "/api/timer_rules", {"keyword": "x", "duration": "not a number"})
        assert status == 400

    def test_delete_index_is_scoped_to_custom_rules_only(self, env):
        """The display index the web page shows is 0-based among CUSTOM
        rules only -- a boss/cooldown rule registered earlier in
        timer_engine.rules must not shift that mapping."""
        base, _tracker, timer_engine, *_ = env
        from timers import TimerRule
        timer_engine.add_rule(TimerRule(keyword="builtin", label="Builtin", duration_seconds=5.0,
                                        category="cooldown"))
        _post(base, "/api/timer_rules", {"keyword": "Custom", "duration": 10.0})

        status, body = _get(base, "/api/timer_rules")
        assert len(body) == 1 and body[0]["index"] == 0

        status, body = _post(base, "/api/timer_rules/delete", {"index": 0})
        assert status == 200
        # The builtin cooldown rule must survive -- only the custom one is deletable.
        assert any(r.category == "cooldown" for r in timer_engine.rules)
        assert not any(r.category == "custom" for r in timer_engine.rules)

    def test_delete_out_of_range_is_404(self, env):
        base, *_ = env
        status, body = _post(base, "/api/timer_rules/delete", {"index": 5})
        assert status == 404


# --------------------------------------------------------------- overlays

class TestOverlaysRoutes:
    def test_get_initial_state(self, env):
        base, *_ = env
        status, body = _get(base, "/api/overlays")
        assert status == 200
        assert body["locked"] is False
        assert any(item["key"] == "dps" and item["on"] is False for item in body["items"])

    def test_toggle_lock_and_clear(self, env):
        base, *_ = env
        status, body = _post(base, "/api/overlays/toggle", {"key": "dps"})
        assert status == 200
        _, body = _get(base, "/api/overlays")
        assert next(i for i in body["items"] if i["key"] == "dps")["on"] is True

        status, body = _post(base, "/api/overlays/lock", {"locked": True})
        assert status == 200
        _, body = _get(base, "/api/overlays")
        assert body["locked"] is True

        status, body = _post(base, "/api/overlays/clear")
        assert status == 200
        _, body = _get(base, "/api/overlays")
        assert all(i["on"] is False for i in body["items"])


class TestLockHotkeyRoute:
    def test_set_normalizes_and_is_reported_back_by_the_overlays_state(self, env):
        base, *_ = env
        assert _get(base, "/api/overlays")[1]["lock_hotkey"] == {"combo": None, "error": None}
        status, body = _post(base, "/api/overlays/lock_hotkey", {"combo": "Alt+Ctrl+L"})
        assert status == 200 and body["ok"] is True
        assert body["lock_hotkey"]["combo"] == "ctrl+alt+l"
        assert _get(base, "/api/overlays")[1]["lock_hotkey"]["combo"] == "ctrl+alt+l"

    def test_a_bad_combo_is_a_400_with_a_message_and_changes_nothing(self, env):
        base, *_ = env
        status, body = _post(base, "/api/overlays/lock_hotkey", {"combo": "l"})
        assert status == 400 and "modifier" in body["error"]
        assert _get(base, "/api/overlays")[1]["lock_hotkey"]["combo"] is None

    def test_clearing_with_an_empty_combo(self, env):
        base, *_ = env
        _post(base, "/api/overlays/lock_hotkey", {"combo": "ctrl+alt+l"})
        status, body = _post(base, "/api/overlays/lock_hotkey", {"combo": ""})
        assert status == 200 and body["lock_hotkey"]["combo"] is None

    def test_toggle_lock_flips_the_lock_and_queues_the_tk_work(self):
        fake = _FakeOverlayManager()
        fake.toggle_lock()
        assert fake._locked is True and fake._commands.get_nowait() == ("lock", None)
        fake.toggle_lock()
        assert fake._locked is False


class TestOverlayProfilesRoutes:
    def test_save_apply_delete_all_require_a_name(self, env):
        base, *_ = env
        for path in ("/api/overlay_profiles/save", "/api/overlay_profiles/apply",
                     "/api/overlay_profiles/delete"):
            status, body = _post(base, path, {"name": "  "})
            assert status == 400
            assert "name" in body["error"]

    def test_save_and_apply_are_accepted_and_queued_for_the_tk_thread(self, monkeypatch, tmp_path):
        # Needs the raw overlay_manager (not exposed by the shared `env`
        # fixture) to inspect what got queued -- see _FakeOverlayManager's
        # comment on why save/apply can't be verified end-to-end here.
        monkeypatch.setenv("APPDATA", str(tmp_path))
        overlay_manager = _FakeOverlayManager()
        srv = make_server(StatsTracker(), TimerEngine(), BossEncounterState({}),
                          TauntTracker(), overlay_manager, _Status(), port=0)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            status, body = _post(base, "/api/overlay_profiles/save", {"name": "Healing"})
            assert status == 200 and body["ok"] is True
            assert overlay_manager._commands.get_nowait() == ("save_profile", "Healing")

            status, body = _post(base, "/api/overlay_profiles/apply", {"name": "Healing"})
            assert status == 200 and body["ok"] is True
            assert overlay_manager._commands.get_nowait() == ("apply_profile", "Healing")
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)

    def test_auto_rules_round_trip_through_the_routes_and_garbage_rows_are_dropped(self, env):
        base, *_ = env
        assert _get(base, "/api/overlay_profiles/auto") == (200, [])
        status, body = _post(base, "/api/overlay_profiles/auto", {"rules": [
            {"group_size": 8, "difficulty": "master", "profile": "Raid"},
            {"group_size": "x", "profile": "Bad"},
        ]})
        assert status == 200 and body["ok"] is True
        assert body["rules"] == [{"group_size": 8, "difficulty": "master", "profile": "Raid"}]
        assert _get(base, "/api/overlay_profiles/auto")[1] == body["rules"]

    def test_auto_rules_must_be_a_list(self, env):
        base, *_ = env
        status, body = _post(base, "/api/overlay_profiles/auto", {"rules": "nope"})
        assert status == 400

    def test_list_reflects_storage_and_delete_removes_from_it(self, env):
        import storage
        base, *_ = env
        assert _get(base, "/api/overlay_profiles") == (200, [])

        storage.save_overlay_profile("Healing", {"locked": False, "frames": {}, "notes": "",
                                                   "hot_grid_slots": []})
        status, body = _get(base, "/api/overlay_profiles")
        assert status == 200 and body == ["Healing"]

        status, body = _post(base, "/api/overlay_profiles/delete", {"name": "Healing"})
        assert status == 200 and body["ok"] is True
        assert _get(base, "/api/overlay_profiles") == (200, [])


# --------------------------------------------------------------- character_settings

class TestCharacterSettings:
    def test_get_before_any_character_detected(self, env):
        base, *_ = env
        status, body = _get(base, "/api/character_settings")
        assert status == 200
        assert body == {"character": None, "alacrity_pct": 0.0}

    def test_post_rejected_before_a_character_is_detected(self, env):
        base, *_ = env
        status, body = _post(base, "/api/character_settings", {"alacrity_pct": 10.0})
        assert status == 400

    def test_post_rejects_negative_alacrity(self, env):
        base, _t, _te, _bs, character_settings, _u = env
        character_settings.sync_for_character("@Daakal#1")
        status, body = _post(base, "/api/character_settings", {"alacrity_pct": -5.0})
        assert status == 400

    def test_post_sets_alacrity_once_a_character_is_known(self, env):
        base, _t, _te, _bs, character_settings, _u = env
        character_settings.sync_for_character("@Daakal#1")
        status, body = _post(base, "/api/character_settings", {"alacrity_pct": 12.5})
        assert status == 200
        assert character_settings.alacrity_pct == 12.5
        _, body = _get(base, "/api/character_settings")
        assert body == {"character": "@Daakal#1", "alacrity_pct": 12.5}


# --------------------------------------------------------------- parsely_settings

class TestParselySettings:
    def test_password_is_never_echoed_back(self, env):
        base, *_ = env
        _post(base, "/api/parsely_settings",
              {"username": "Daakal", "password": "hunter2", "guild": "", "visibility": 1})
        status, body = _get(base, "/api/parsely_settings")
        assert status == 200
        assert "password" not in body
        assert body["username"] == "Daakal"

    def test_blank_password_on_update_keeps_the_stored_one(self, env):
        base, *_ = env
        _post(base, "/api/parsely_settings",
              {"username": "Daakal", "password": "hunter2", "guild": "", "visibility": 1})
        # Re-save with username changed but password left blank -- must not
        # clobber the already-stored password.
        _post(base, "/api/parsely_settings",
              {"username": "Daakal2", "password": "", "guild": "", "visibility": 1})

        import storage
        assert storage.load_parsely_settings()["password"] == "hunter2"
        assert storage.load_parsely_settings()["username"] == "Daakal2"


# --------------------------------------------------------------- cleanup_settings / audio_settings

class TestCleanupAndAudioSettings:
    def test_cleanup_settings_roundtrip(self, env):
        base, *_ = env
        status, body = _post(base, "/api/cleanup_settings", {"retention_days": 30})
        assert status == 200
        status, body = _get(base, "/api/cleanup_settings")
        assert body["retention_days"] == 30

    def test_cleanup_settings_rejects_negative(self, env):
        base, *_ = env
        status, body = _post(base, "/api/cleanup_settings", {"retention_days": -1})
        assert status == 400

    def test_audio_settings_roundtrip(self, env):
        base, *_ = env
        status, body = _get(base, "/api/audio_settings")
        assert status == 200
        assert "muted" in body

        status, body = _post(base, "/api/audio_settings", {"muted": True})
        assert status == 200 and body["muted"] is True
        status, body = _get(base, "/api/audio_settings")
        assert body["muted"] is True

    def test_audio_settings_encounter_muted_free_form_keys(self, env):
        base, *_ = env
        status, body = _post(base, "/api/audio_settings", {"encounter_muted": {"styrak_k": True}})
        assert status == 200
        assert body["encounter_muted"] == {"styrak_k": True}
        # Setting it back to false drops the key rather than storing False.
        status, body = _post(base, "/api/audio_settings", {"encounter_muted": {"styrak_k": False}})
        assert body["encounter_muted"] == {}


# --------------------------------------------------------------- encounter editor / path traversal

class TestEncounterEditor:
    def test_list_is_empty_when_no_definitions_registered(self, env):
        base, _t, _te, boss_state, *_ = env
        boss_state.definitions = {}
        status, body = _get(base, "/api/encounters")
        assert status == 200 and body == []

    def test_create_read_and_delete_a_user_encounter(self, env):
        base, *_ = env
        payload = {"id": "my_boss", "name": "My Boss", "boss_names": ["My Boss"]}
        status, body = _post(base, "/api/encounters", payload)
        assert status == 200 and body["ok"] is True

        status, body = _get(base, "/api/encounters/my_boss")
        assert status == 200 and body["name"] == "My Boss"

        status, body = _post(base, "/api/encounters/delete", {"id": "my_boss"})
        assert status == 200 and body["ok"] is True

        status, body = _get_status(base, "/api/encounters/my_boss")
        assert status == 404

    def test_create_rejects_an_invalid_definition(self, env):
        # boss_names/name both default sensibly (_definition_from_dict),
        # so a payload needs a deeper malformation to actually fail
        # validation -- a phase missing its required "id" raises KeyError.
        base, *_ = env
        status, body = _post(base, "/api/encounters", {
            "id": "bad", "name": "Bad", "boss_names": ["Bad"],
            "phases": [{"name": "no id here"}],
        })
        assert status == 400
        assert "invalid encounter definition" in body["error"]

    @pytest.mark.parametrize("bad_id", ["../secret", "..%2Fsecret", "a%2Fb", "%2e%2e%2fsecret"])
    def test_get_rejects_a_url_encoded_traversal_id(self, env, bad_id):
        """The real attack surface: unquote() on the URL path segment turns
        %2f into a literal "/" before _safe_encounter_id ever sees it, so
        this must be exercised over real HTTP, not by calling the helper
        function directly with an already-decoded string."""
        base, *_ = env
        status, body = _get_status(base, f"/api/encounters/{bad_id}")
        assert status in (400, 404), bad_id

    def test_post_rejects_a_traversal_id_and_writes_nothing_outside_user_dir(self, env):
        base, _t, _te, _bs, _cs, user_boss_dir = env
        status, body = _post(base, "/api/encounters",
                              {"id": "../escaped", "name": "Evil", "boss_names": ["Evil"]})
        assert status == 400
        assert not (user_boss_dir.parent / "escaped.json").exists()

    def test_delete_rejects_a_traversal_id(self, env):
        base, *_ = env
        status, body = _post(base, "/api/encounters/delete", {"id": "../../etc/passwd"})
        assert status in (400, 404)

    def test_editor_not_configured_returns_501(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        tracker = StatsTracker()
        srv = make_server(tracker, TimerEngine(), None, TauntTracker(),
                          _FakeOverlayManager(), _Status(), port=0)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            status, body = _get_status(base, "/api/encounters")
            assert status == 501
            status, body = _post(base, "/api/encounters", {"id": "x", "name": "X", "boss_names": ["X"]})
            assert status == 501
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)


# --------------------------------------------------------------- import error paths (cheap, no real log files)

class TestImportErrorPaths:
    def test_import_merge_with_no_paths_is_400(self, env):
        base, *_ = env
        status, body = _post(base, "/api/import/merge", {"paths": []})
        assert status == 400

    def test_import_session_with_no_paths_is_400(self, env):
        base, *_ = env
        status, body = _post(base, "/api/import/session", {"paths": []})
        assert status == 400

    def test_anonymize_with_no_path_is_400(self, env):
        base, *_ = env
        status, body = _post(base, "/api/anonymize_log", {})
        assert status == 400

    def test_anonymize_missing_file_is_404(self, env):
        base, *_ = env
        status, body = _post(base, "/api/anonymize_log", {"path": "C:/does/not/exist.txt"})
        assert status == 404


# --------------------------------------------------------------- static routes / update

class TestStaticAndUpdate:
    def test_index_html_app_js_app_css_serve_with_content_type(self, env):
        base, *_ = env
        for path, ctype in (("/", "text/html"), ("/index.html", "text/html"),
                            ("/app.js", "application/javascript"), ("/app.css", "text/css")):
            with urllib.request.urlopen(base + path, timeout=30) as r:
                assert r.status == 200, path
                assert ctype in r.headers.get("Content-Type", ""), path

    def test_unknown_route_is_a_plain_text_404(self, env):
        base, *_ = env
        status, body = _get_status(base, "/api/totally-made-up")
        assert status == 404
        assert body == "not found"

    def test_update_with_no_holder_is_available_false(self, env):
        base, *_ = env
        status, body = _get(base, "/api/update")
        assert status == 200 and body == {"available": False}

    def test_update_with_a_result_reports_available_true(self, monkeypatch, tmp_path):
        from app_runtime import UpdateHolder
        monkeypatch.setenv("APPDATA", str(tmp_path))
        holder = UpdateHolder()
        holder.result = {"version": "9.9.9", "zip_url": "http://x/z.zip"}
        srv = make_server(StatsTracker(), TimerEngine(), None, TauntTracker(),
                          _FakeOverlayManager(), _Status(), port=0, update_holder=holder)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            status, body = _get(f"http://127.0.0.1:{port}", "/api/update")
            assert status == 200
            assert body == {"available": True, "version": "9.9.9", "zip_url": "http://x/z.zip"}
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)


# --------------------------------------------------------------- corpus success paths

_FAKE_INDEX = {
    "version": 9, "log_dir": "C:/logs", "built_at": 1000.0,
    "sessions": [{
        "file": "combat_test.txt", "date": "2026-08-01", "time": "20:00:00",
        "path": None,  # filled in per-test to point at a real temp file
        "encounters": [{
            "boss": "Test Boss", "boss_id": "tb", "outcome": "kill",
            "duration": 60.0, "deaths": 1, "start_line": 1, "end_line": 7,
            "players": [{"name": "Dps", "damage": 60000, "healing": 0, "taken": 5000,
                        "deaths": 1, "mitigated_pct": 0.0, "absorbed": 0,
                        "top_damage": [], "top_healing": []}],
        }],
    }],
}


class TestCorpusRouteSuccessPaths:
    def _built_index(self, sample_log=None):
        idx = json.loads(json.dumps(_FAKE_INDEX))  # deep copy, JSON-safe shape anyway
        if sample_log is not None:
            idx["sessions"][0]["path"] = str(sample_log)
        return idx

    def test_bosses_players_pulls_trend_report_built_true_with_real_rows(self, env, monkeypatch):
        base, *_ = env
        fake_index = self._built_index()
        from web_server_helpers import CorpusState as _CS
        monkeypatch.setattr(_CS, "index", lambda self: fake_index)

        status, body = _get(base, "/api/corpus/bosses")
        assert status == 200 and body["built"] is True
        assert body["bosses"][0]["boss_id"] == "tb"
        assert body["bosses"][0]["kills"] == 1

        status, body = _get(base, "/api/corpus/players")
        assert status == 200 and body["built"] is True
        assert body["players"][0]["name"] == "Dps"

        status, body = _get(base, "/api/corpus/pulls?boss_id=tb")
        assert status == 200 and body["built"] is True
        assert body["pulls"][0]["boss_id"] == "tb"

        status, body = _get(base, "/api/corpus/trend?player=Dps&metric=dps")
        assert status == 200 and body["built"] is True
        assert body["series"][0]["boss_id"] == "tb"

    def test_deaths_timeline_summary_resolve_a_real_session_file(self, env, monkeypatch, tmp_path):
        base, *_ = env
        sample = _write_sample_log(tmp_path)
        fake_index = self._built_index(sample)
        from web_server_helpers import CorpusState as _CS
        monkeypatch.setattr(_CS, "index", lambda self: fake_index)

        for route in ("deaths", "timeline", "summary", "effects", "log"):
            status, body = _get(
                base, f"/api/corpus/{route}?file=combat_test.txt&start=1&end=7")
            assert status == 200, (route, body)

        status, body = _get(base, "/api/corpus/deaths?file=combat_test.txt&start=1&end=7")
        assert len(body["reports"]) == 1
        assert body["reports"][0]["victim"] == "Player"


# --------------------------------------------------------------- routes needing a real log file

class TestRealLogRoutes:
    def test_rotation_route_success(self, env, tmp_path):
        base, tracker, *_ = env
        sample = _write_sample_log(tmp_path)
        _add_pull(tracker, log_path=str(sample), start_line=1, end_line=7)
        status, body = _get(
            base, "/api/history/1/player/" + urllib.parse.quote("Player") + "/rotation?keyword=Smash")
        assert status == 200, body
        assert len(body["segments"]) == 1

    def test_rotation_route_keyword_occurring_once_is_404(self, env, tmp_path):
        base, tracker, *_ = env
        sample = _write_sample_log(tmp_path)
        _add_pull(tracker, log_path=str(sample), start_line=1, end_line=7)
        status, body = _get_status(
            base, "/api/history/1/player/" + urllib.parse.quote("Player") + "/rotation?keyword=Intro")
        assert status == 404

    def test_history_deaths_timeline_summary_success(self, env, tmp_path):
        base, tracker, *_ = env
        sample = _write_sample_log(tmp_path)
        _add_pull(tracker, log_path=str(sample), start_line=1, end_line=7)
        for route in ("deaths", "timeline", "summary", "effects", "log"):
            status, body = _get(base, f"/api/history/1/{route}")
            assert status == 200, (route, body)

    def test_history_log_pages_and_filters(self, env, tmp_path):
        base, tracker, *_ = env
        sample = _write_sample_log(tmp_path)
        _add_pull(tracker, log_path=str(sample), start_line=1, end_line=7)
        status, everything = _get(base, "/api/history/1/log")
        assert status == 200 and everything["total"] >= 5
        status, smash = _get(base, "/api/history/1/log?q=smash&kind=damage")
        assert status == 200 and smash["total"] == 2
        assert all(r["ability"] == "Smash" and r["kind"] == "damage" for r in smash["rows"])
        status, page = _get(base, "/api/history/1/log?offset=1&limit=2&q=junk-int-ok")
        assert status == 200 and page["rows"] == []
        status, bad = _get(base, "/api/history/1/log?limit=abc&offset=zzz")
        assert status == 200 and bad["limit"] == 200 and bad["offset"] == 0

    def test_history_effects_reports_the_holders_uptime(self, env, tmp_path):
        base, tracker, *_ = env
        lines = [
            log_line("00:00:00.000", "@Tank#1", target="@Tank#1", ability="Shield {1}",
                     effect_name="Shield {2}"),
            log_line("00:00:10.000", "@Tank#1", target="@Tank#1", ability="Shield {1}",
                     effect_type="RemoveEffect", effect_name="Shield {2}"),
            log_line("00:00:20.000", "@Tank#1", effect_type="Event", effect_name="TargetSet {2}"),
        ]
        log = tmp_path / "effects.txt"
        log.write_text("\n".join(lines) + "\n", encoding="cp1252")
        _add_pull(tracker, log_path=str(log), start_line=1, end_line=3)
        status, body = _get(base, "/api/history/1/effects")
        assert status == 200
        assert body["duration"] == 20.0
        tank = next(t for t in body["targets"] if t["name"] == "Tank")
        assert tank["is_player"] is True
        assert tank["effects"] == [{"name": "Shield", "applications": 1, "uptime_seconds": 10.0,
                                    "uptime_pct": 50.0, "longest_seconds": 10.0,
                                    "dps_with": None, "dps_without": None}]   # no damage dealt

    def test_history_burndown_overlays_other_pulls_of_the_same_boss(self, env, tmp_path):
        base, tracker, *_ = env

        def hit(ts, hp):
            return log_line(ts, "@Dps#1", target="Big Boss", ability="Smash {1}",
                            effect_name="Damage {2}", amount="1000", target_hp=f"{hp}/10000000")

        lines = [hit("00:00:00.000", 10_000_000), hit("00:00:05.000", 6_000_000),     # pull 1
                 hit("00:01:00.000", 10_000_000), hit("00:01:08.000", 3_000_000),     # pull 2
                 hit("00:02:00.000", 10_000_000), hit("00:02:04.000", 9_000_000)]     # other boss's pull
        log = tmp_path / "burn.txt"
        log.write_text("\n".join(lines) + "\n", encoding="cp1252")
        a = _add_pull(tracker, label="Big Boss", log_path=str(log), start_line=1, end_line=2)
        b = _add_pull(tracker, label="Big Boss", log_path=str(log), start_line=3, end_line=4)
        _add_pull(tracker, label="Different Boss", log_path=str(log), start_line=5, end_line=6)
        # the dead boss's body turning up at 0% in a later pull is not a pull of it
        late = tmp_path / "late.txt"
        late.write_text("\n".join([hit("00:03:00.000", 0), hit("00:03:03.000", 0)]) + "\n",
                        encoding="cp1252")
        _add_pull(tracker, label="Big Boss", log_path=str(late), start_line=1, end_line=2)

        status, body = _get(base, "/api/history/2/burndown")
        assert status == 200 and body["entity"] == "Big Boss"
        assert [p["pull"] for p in body["pulls"]] == [1, 2]           # other label + dead-boss stub stay out
        current = next(p for p in body["pulls"] if p["current"])
        assert current["pull"] == 2 and current["lowest_pct"] == 30.0
        assert next(p for p in body["pulls"] if not p["current"])["lowest_pct"] == 60.0

    def test_history_burndown_for_a_pull_with_no_boss_is_empty_not_an_error(self, env, tmp_path):
        base, tracker, *_ = env
        sample = _write_sample_log(tmp_path)
        _add_pull(tracker, log_path=str(sample), start_line=1, end_line=7)   # tiny HP pools only
        status, body = _get(base, "/api/history/1/burndown")
        assert status == 200 and body == {"entity": None, "pulls": []}

    def test_history_burndown_404s_without_line_range_data(self, env):
        base, tracker, *_ = env
        _add_pull(tracker)
        status, body = _get_status(base, "/api/history/1/burndown")
        assert status == 404

    def test_history_effects_404s_without_line_range_data(self, env):
        base, tracker, *_ = env
        _add_pull(tracker)   # no log_path / line range, like an imported/merged pull
        status, body = _get_status(base, "/api/history/1/effects")
        assert status == 404

    def test_import_merge_success(self, env, tmp_path):
        base, tracker, *_ = env
        sample = _write_sample_log(tmp_path)
        status, body = _post(base, "/api/import/merge", {"paths": [str(sample)]})
        assert status == 200 and body["imported"] == 1
        assert len(tracker.history) == 1

    def test_import_session_success(self, env, tmp_path):
        base, tracker, *_ = env
        sample = _write_sample_log(tmp_path)
        status, body = _post(base, "/api/import/session", {"paths": [str(sample)]})
        assert status == 200 and body["imported"] == 1
        assert len(tracker.history) == 1

    def test_import_session_is_idempotent_on_the_same_file(self, env, tmp_path):
        base, tracker, *_ = env
        sample = _write_sample_log(tmp_path)
        _post(base, "/api/import/session", {"paths": [str(sample)]})
        status, body = _post(base, "/api/import/session", {"paths": [str(sample)]})
        assert status == 200 and body["imported"] == 0
        assert len(tracker.history) == 1, "the second import must not duplicate the pull"

    def test_anonymize_success(self, env, tmp_path):
        base, *_ = env
        sample = _write_sample_log(tmp_path)
        status, body = _post(base, "/api/anonymize_log", {"path": str(sample)})
        assert status == 200 and body["ok"] is True
        assert body["players_replaced"] >= 1
        assert Path(body["dest_path"]).exists()


# --------------------------------------------------------------- validation edge cases

class TestValidationEdgeCases:
    def test_history_compare_out_of_range_is_404(self, env):
        base, tracker, *_ = env
        _add_pull(tracker)
        status, body = _get_status(base, "/api/history/compare?a=1&b=5")
        assert status == 404

    def test_player_breakdown_out_of_range_pull_is_404(self, env):
        base, *_ = env
        status, body = _get_status(base, "/api/history/5/player/Dps")
        assert status == 404

    def test_timer_rules_invalid_warn_falls_back_to_zero_not_an_error(self, env):
        base, _tracker, timer_engine, *_ = env
        status, body = _post(base, "/api/timer_rules",
                              {"keyword": "x", "duration": 10.0, "warn": "not a number"})
        assert status == 200
        rule = next(r for r in timer_engine.rules if r.category == "custom")
        assert rule.warn_seconds_before == 0.0

    def test_timer_rules_delete_with_a_non_integer_index_is_400(self, env):
        base, *_ = env
        status, body = _post(base, "/api/timer_rules/delete", {"index": "not a number"})
        assert status == 400

    def test_character_settings_post_rejects_a_non_numeric_alacrity(self, env):
        base, _t, _te, _bs, character_settings, _u = env
        character_settings.sync_for_character("@Daakal#1")
        status, body = _post(base, "/api/character_settings", {"alacrity_pct": "not a number"})
        assert status == 400

    def test_cleanup_settings_rejects_a_non_numeric_retention(self, env):
        base, *_ = env
        status, body = _post(base, "/api/cleanup_settings", {"retention_days": "not a number"})
        assert status == 400

    def test_audio_settings_ignores_unrecognised_category_keys(self, env):
        base, *_ = env
        status, body = _post(base, "/api/audio_settings",
                              {"category_muted": {"not_a_real_category": True}})
        assert status == 200
        assert "not_a_real_category" not in body["category_muted"]

    def test_corpus_rebuild_refuses_while_one_is_already_running(self, env, monkeypatch):
        import threading as threading_mod
        base, *_ = env
        release = threading_mod.Event()

        def slow_build(progress=None, force=True):
            release.wait(timeout=5)
            return {"sessions": []}

        import analysis.corpus as corpus_mod
        monkeypatch.setattr(corpus_mod, "build_index", slow_build)
        try:
            status, body = _post(base, "/api/corpus/rebuild")
            assert status == 200 and body["started"] is True
            status, body = _post(base, "/api/corpus/rebuild")
            assert status == 409
        finally:
            release.set()

    def test_encounters_single_get_not_configured_returns_501(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        srv = make_server(StatsTracker(), TimerEngine(), None, TauntTracker(),
                          _FakeOverlayManager(), _Status(), port=0)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            status, body = _get_status(base, "/api/encounters/anything")
            assert status == 501
            status, body = _post(base, "/api/encounters/delete", {"id": "anything"})
            assert status == 501
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)

    def test_encounters_get_with_a_corrupt_file_is_500_not_a_crash(self, env):
        base, _t, _te, _bs, _cs, user_boss_dir = env
        user_boss_dir.mkdir(parents=True, exist_ok=True)
        (user_boss_dir / "broken.json").write_text("{not valid json", encoding="utf-8")
        status, body = _get_status(base, "/api/encounters/broken")
        assert status == 500


# --------------------------------------------------------------- parsely / update (mocked network)

class TestParselyAndUpdateMocked:
    def test_upload_path_success(self, env, monkeypatch):
        base, *_ = env
        from parsely_upload import ParselyUploadResult
        monkeypatch.setattr("parsely_upload.upload_file",
                            lambda *a, **kw: ParselyUploadResult(success=True, link="http://parsely/x"))
        status, body = _post(base, "/api/parsely/upload_path", {"path": "C:/fake.txt"})
        assert status == 200 and body == {"success": True, "link": "http://parsely/x"}

    def test_upload_current_with_no_active_log_reports_failure_not_500(self, env):
        base, *_ = env
        status, body = _post(base, "/api/parsely/upload_current", {})
        assert status == 200 and body["success"] is False

    def test_upload_current_success(self, env, monkeypatch):
        base, tracker, *_ = env
        tracker.current_log_path = "C:/fake.txt"
        from parsely_upload import ParselyUploadResult
        monkeypatch.setattr("parsely_upload.upload_file",
                            lambda *a, **kw: ParselyUploadResult(success=True, link="http://parsely/y"))
        status, body = _post(base, "/api/parsely/upload_current", {})
        assert status == 200 and body["link"] == "http://parsely/y"

    def test_history_upload_success(self, env, monkeypatch, tmp_path):
        base, tracker, *_ = env
        sample = _write_sample_log(tmp_path)
        _add_pull(tracker, log_path=str(sample), start_line=1, end_line=7)
        from parsely_upload import ParselyUploadResult
        monkeypatch.setattr("parsely_upload.upload_encounter",
                            lambda *a, **kw: ParselyUploadResult(success=True, link="http://parsely/z"))
        status, body = _post(base, "/api/history/1/upload", {})
        assert status == 200 and body["link"] == "http://parsely/z"

    def test_history_upload_without_line_range_reports_failure(self, env):
        base, tracker, *_ = env
        _add_pull(tracker)  # no log_path/start_line/end_line
        status, body = _post(base, "/api/history/1/upload", {})
        assert status == 200 and body["success"] is False

    def test_update_apply_with_no_result_is_400(self, env):
        base, *_ = env
        status, body = _post(base, "/api/update/apply", {})
        assert status == 400

    def test_update_apply_reports_an_update_error_as_a_clean_500(self, monkeypatch, tmp_path):
        from app_runtime import UpdateHolder
        monkeypatch.setenv("APPDATA", str(tmp_path))
        holder = UpdateHolder()
        holder.result = {"zip_url": "http://x/z.zip"}
        import updater
        monkeypatch.setattr(updater, "prepare_update",
                            lambda *a, **kw: (_ for _ in ()).throw(updater.UpdateError("checksum mismatch")))
        srv = make_server(StatsTracker(), TimerEngine(), None, TauntTracker(),
                          _FakeOverlayManager(), _Status(), port=0, update_holder=holder)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            status, body = _post(f"http://127.0.0.1:{port}", "/api/update/apply", {})
            assert status == 500
            assert "checksum mismatch" in body["error"]
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)

    def test_update_apply_success(self, monkeypatch, tmp_path):
        from app_runtime import UpdateHolder
        monkeypatch.setenv("APPDATA", str(tmp_path))
        holder = UpdateHolder()
        holder.result = {"version": "9.9.9", "zip_url": "http://x/z.zip", "sha256_url": "http://x/z.sha256"}

        import updater
        monkeypatch.setattr(updater, "prepare_update", lambda *a, **kw: tmp_path)
        monkeypatch.setattr(updater, "stage_relaunch", lambda *a, **kw: None)
        monkeypatch.setattr(updater, "update_log_path", lambda: tmp_path / "update.log")

        shutdown_called = []
        srv = make_server(StatsTracker(), TimerEngine(), None, TauntTracker(),
                          _FakeOverlayManager(), _Status(), port=0, update_holder=holder,
                          request_shutdown=lambda: shutdown_called.append(1))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            status, body = _post(base, "/api/update/apply", {})
            assert status == 200 and body["success"] is True
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)


# --------------------------------------------------------------- remaining gaps

class TestRemainingCoverageGaps:
    def test_live_route(self, env):
        base, *_ = env
        status, body = _get(base, "/api/live")
        assert status == 200 and "players" in body

    def test_corpus_status_route(self, env):
        base, *_ = env
        status, body = _get(base, "/api/corpus/status")
        assert status == 200 and body["built"] is False

    def test_corpus_trend_with_no_index_built_yet(self, env):
        base, *_ = env
        status, body = _get(base, "/api/corpus/trend?player=Dps")
        assert status == 200 and body == {"built": False, "series": []}

    def test_corpus_deaths_before_the_index_is_built_is_409(self, env):
        base, *_ = env
        status, body = _get_status(base, "/api/corpus/deaths?file=x.txt&start=1&end=2")
        assert status == 409

    def test_post_catch_all_route_is_also_a_plain_text_404(self, env):
        base, *_ = env
        status, body = _post(base, "/api/totally-made-up")
        assert status == 404 and body == "not found"

    def test_malformed_json_body_is_treated_as_an_empty_object_not_a_crash(self, env):
        base, *_ = env
        req = urllib.request.Request(base + "/api/timer_rules", data=b"{not json",
                                     method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                status, body = r.status, _parse_body(r.read())
        except urllib.error.HTTPError as e:
            status, body = e.code, _parse_body(e.read())
        # An empty body means "keyword" is missing -- same 400 a genuinely
        # empty POST would get, not a 500 from a JSON parse crash.
        assert status == 400

    def test_upload_result_json_failure_branch(self, env, monkeypatch):
        base, *_ = env
        from parsely_upload import ParselyUploadResult
        monkeypatch.setattr("parsely_upload.upload_file",
                            lambda *a, **kw: ParselyUploadResult(success=False, error="bad credentials"))
        status, body = _post(base, "/api/parsely/upload_path", {"path": "C:/fake.txt"})
        assert status == 200
        assert body == {"success": False, "error": "bad credentials"}

    def test_character_settings_get_with_no_holder_configured_at_all(self, monkeypatch, tmp_path):
        """Distinct from "no character detected yet" (a real holder whose
        .character is None) -- this is the server constructed WITHOUT a
        character_settings object passed in at all."""
        monkeypatch.setenv("APPDATA", str(tmp_path))
        srv = make_server(StatsTracker(), TimerEngine(), None, TauntTracker(),
                          _FakeOverlayManager(), _Status(), port=0)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            status, body = _get(f"http://127.0.0.1:{port}", "/api/character_settings")
            assert status == 200 and body == {"character": None, "alacrity_pct": 0.0}
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)

    def test_cleanup_now_with_a_retention_period_set(self, env, monkeypatch, tmp_path):
        base, *_ = env
        empty_log_dir = tmp_path / "CombatLogs"
        empty_log_dir.mkdir()
        monkeypatch.setattr(log_watcher, "find_log_dir", lambda: str(empty_log_dir))
        _post(base, "/api/cleanup_settings", {"retention_days": 30})
        status, body = _post(base, "/api/cleanup_now", {})
        assert status == 200 and body["ok"] is True and body["archived_count"] == 0

    def test_cleanup_now_without_a_retention_period_set_is_400(self, env, monkeypatch, tmp_path):
        base, *_ = env
        monkeypatch.setattr(log_watcher, "find_log_dir", lambda: str(tmp_path))
        status, body = _post(base, "/api/cleanup_now", {})
        assert status == 400

    def test_cleanup_now_with_no_log_dir_found_is_404(self, env, monkeypatch):
        base, *_ = env
        monkeypatch.setattr(log_watcher, "find_log_dir", lambda: None)
        _post(base, "/api/cleanup_settings", {"retention_days": 30})
        status, body = _get_status(base, "/api/cleanup_settings")  # sanity: settings really saved
        assert body["retention_days"] == 30
        status, body = _post(base, "/api/cleanup_now", {})
        assert status == 404

    def test_history_deaths_route_no_such_pull_and_no_line_range(self, env, tmp_path):
        base, tracker, *_ = env
        status, body = _get_status(base, "/api/history/9/deaths")
        assert status == 404

        _add_pull(tracker)  # no log_path/start_line/end_line
        status, body = _get_status(base, "/api/history/1/deaths")
        assert status == 404
        assert "line-range" in body["error"]

    def test_history_deaths_route_unreadable_log_is_500_not_a_crash(self, env, tmp_path):
        base, tracker, *_ = env
        _add_pull(tracker, log_path=str(tmp_path / "does_not_exist.txt"), start_line=1, end_line=5)
        status, body = _get_status(base, "/api/history/1/deaths")
        assert status == 500

    def test_rotation_route_no_such_pull_no_line_range_and_missing_keyword(self, env, tmp_path):
        base, tracker, *_ = env
        status, body = _get_status(base, "/api/history/9/player/Dps/rotation?keyword=x")
        assert status == 404

        _add_pull(tracker)  # no log_path/start_line/end_line
        status, body = _get_status(base, "/api/history/1/player/Dps/rotation?keyword=x")
        assert status == 404
        assert "line-range" in body["error"]

        sample = _write_sample_log(tmp_path)
        _add_pull(tracker, log_path=str(sample), start_line=1, end_line=7)
        status, body = _get_status(base, "/api/history/2/player/Player/rotation")
        assert status == 400
        assert "keyword" in body["error"]

    def test_import_merge_with_no_recognizable_events_reports_zero_imported(self, env, tmp_path):
        base, *_ = env
        empty_log = tmp_path / "empty.txt"
        empty_log.write_text("", encoding="cp1252")
        status, body = _post(base, "/api/import/merge", {"paths": [str(empty_log)]})
        assert status == 200 and body["imported"] == 0



class TestTimerPreferencesRoutes:
    """Per-timer preferences + the "bundled timers changed" notice."""

    def _bundle(self, tmp_path, timers=None):
        path = tmp_path / "bundled_bosses" / "tb.json"
        path.write_text(json.dumps({
            "id": "tb", "name": "Test Boss", "boss_names": ["Test Boss"],
            "timers": timers or [
                {"id": "t1", "label": "Slam", "duration_seconds": 30, "voice_alert": True,
                 "warn_seconds_before": 5, "keyword": "slam"},
                {"label": "Smash", "duration_seconds": 12, "keyword": "smash"},
            ],
        }), encoding="utf-8")
        return path

    def test_lists_the_timers_with_the_fights_own_values(self, env, tmp_path):
        base, *_ = env
        self._bundle(tmp_path)
        status, body = _get(base, "/api/encounters/tb/prefs")
        assert status == 200 and body["name"] == "Test Boss"
        slam, smash = body["timers"]
        assert (slam["key"], slam["warn_seconds_before"], slam["pref"]) == ("t1", 5, {})
        assert smash["key"] == "Smash"          # no id -> keyed by label

    def test_saving_prefs_hides_the_timer_in_the_live_definitions(self, env, tmp_path):
        base, _t, _te, boss_state, *_ = env
        self._bundle(tmp_path)
        status, body = _post(base, "/api/encounters/tb/prefs",
                             {"timers": {"t1": {"enabled": False}, "Smash": {"voice_alert": False}}})
        assert status == 200 and body["pref_count"] == 2
        # the live definitions were reloaded with the prefs applied
        d = boss_state.definitions["tb"]
        by_label = {t.label: t for t in d.timers}
        assert by_label["Slam"].hidden and not by_label["Smash"].hidden
        assert by_label["Smash"].voice_alert is False
        # ...and GET reports them so the editor can show them
        _status, body = _get(base, "/api/encounters/tb/prefs")
        assert body["timers"][0]["pref"] == {"enabled": False}
        assert _get(base, "/api/encounters")[1][0]["pref_count"] == 2

    def test_saving_an_empty_set_clears_the_encounters_prefs(self, env, tmp_path):
        base, *_ = env
        self._bundle(tmp_path)
        _post(base, "/api/encounters/tb/prefs", {"timers": {"t1": {"enabled": False}}})
        status, body = _post(base, "/api/encounters/tb/prefs", {"timers": {}})
        assert status == 200 and body["pref_count"] == 0
        assert storage.load_timer_prefs() == {}

    def test_bad_encounter_id_is_rejected(self, env):
        base, *_ = env
        status, _body = _post(base, "/api/encounters/..%2Fx/prefs", {"timers": {}})
        assert status in (400, 404)

    def test_customising_records_the_bundled_version_and_flags_a_later_change(self, env, tmp_path):
        base, _t, _te, boss_state, _c, user_dir = env
        bundled = self._bundle(tmp_path)
        _status, copy = _get(base, "/api/encounters/tb")
        assert _post(base, "/api/encounters", copy)[0] == 200          # "Customize"
        row = _get(base, "/api/encounters")[1][0]
        assert row["source"] == "user" and row["bundled_changed"] is False

        # a new app version ships a fixed bundled fight
        self._bundle(tmp_path, timers=[{"id": "t1", "label": "Slam", "duration_seconds": 35, "keyword": "slam"}])
        assert _get(base, "/api/encounters")[1][0]["bundled_changed"] is True

    def test_an_unrecorded_customisation_is_never_claimed_to_be_out_of_date(self, env, tmp_path):
        base, _t, _te, _bs, _c, user_dir = env
        self._bundle(tmp_path)
        user_dir.mkdir(parents=True, exist_ok=True)
        (user_dir / "tb.json").write_text(json.dumps(
            {"id": "tb", "name": "Mine", "boss_names": ["Test Boss"]}), encoding="utf-8")   # made by an older version
        row = _get(base, "/api/encounters")[1][0]
        assert row["source"] == "user" and row["bundled_changed"] is False

    def test_resetting_to_bundled_keeps_your_preferences(self, env, tmp_path):
        base, _t, _te, boss_state, *_ = env
        self._bundle(tmp_path)
        _post(base, "/api/encounters", _get(base, "/api/encounters/tb")[1])
        _post(base, "/api/encounters/tb/prefs", {"timers": {"t1": {"enabled": False}}})
        assert _post(base, "/api/encounters/delete", {"id": "tb"})[0] == 200
        row = _get(base, "/api/encounters")[1][0]
        assert row["source"] == "bundled" and row["bundled_changed"] is False and row["pref_count"] == 1
        assert {t.label: t.hidden for t in boss_state.definitions["tb"].timers}["Slam"] is True
        assert storage.load_bundled_bases() == {}

    def test_a_bundled_fight_filed_under_a_different_name_than_its_id_still_opens(self, env, tmp_path):
        """a_e_k.json holds the fight "a&e_k": the editor 404'd it, so five
        real bundled fights could not be opened, customised or given timer
        preferences."""
        base, *_ = env
        (tmp_path / "bundled_bosses" / "a_e_k.json").write_text(json.dumps({
            "id": "a&e_k", "name": "A & E", "boss_names": ["A"],
            "timers": [{"id": "x", "label": "X", "duration_seconds": 5, "keyword": "x"}]}), encoding="utf-8")
        quoted = urllib.parse.quote("a&e_k", safe="")
        assert _get_status(base, f"/api/encounters/{quoted}")[1]["name"] == "A & E"
        status, body = _get_status(base, f"/api/encounters/{quoted}/prefs")
        assert status == 200 and body["timers"][0]["key"] == "x"


class TestOverlayOpacityRoute:
    def test_sets_opacity_and_reports_it_in_the_overlay_state(self, env):
        base, *_ = env
        status, body = _post(base, "/api/overlays/opacity", {"key": "dps", "opacity": 0.4})
        assert status == 200 and body == {"ok": True}
        items = {i["key"]: i for i in _get(base, "/api/overlays")[1]["items"]}
        assert items["dps"]["opacity"] == 0.4
        assert items["hps"]["opacity"] is None      # never set: the shared default applies

    def test_rejects_non_numbers_and_unknown_frames(self, env):
        base, *_ = env
        assert _post(base, "/api/overlays/opacity", {"key": "dps", "opacity": "lots"})[0] == 400
        assert _post(base, "/api/overlays/opacity", {"key": "dps"})[0] == 400
        assert _post(base, "/api/overlays/opacity", {"key": "ghost", "opacity": 0.5})[0] == 400


class TestReviewRoutes:
    """The post-wipe review endpoints. The survival analysis itself is covered
    in test_survival.py and the wording in test_review.py; this checks routing,
    how the outcome/boss are resolved, anonymising, and the digest plumbing."""

    @pytest.fixture(autouse=True)
    def _no_real_loadouts(self, monkeypatch):
        # "auto" loadouts would scan the user's real CombatLogs folder.
        import analysis.loadouts as loadouts_mod
        monkeypatch.setattr(loadouts_mod, "get", lambda *a, **k: None)

    def _indexed(self, monkeypatch, tmp_path):
        sample = _write_sample_log(tmp_path)
        idx = json.loads(json.dumps(_FAKE_INDEX))
        idx["sessions"][0]["path"] = str(sample)
        from web_server_helpers import CorpusState as _CS
        monkeypatch.setattr(_CS, "index", lambda self: idx)

    def test_corpus_review_returns_the_finished_review_for_an_indexed_pull(self, env, monkeypatch, tmp_path):
        base, *_ = env
        self._indexed(monkeypatch, tmp_path)
        status, rv = _get_status(base, "/api/corpus/review?file=combat_test.txt&start=1&end=7")
        assert status == 200
        assert rv["boss"] == "Test Boss" and rv["outcome"] == "kill"       # both come from the index row
        assert rv["headline"].startswith("Kill. Player died first")
        assert rv["patterns_ready"] is False and rv["seen_before"] == []   # no digests in the isolated data dir
        assert "numbers allowed it" in rv["gloss"]

    def test_anonymize_flag_hides_real_names(self, env, monkeypatch, tmp_path):
        base, *_ = env
        self._indexed(monkeypatch, tmp_path)
        _, rv = _get_status(base, "/api/corpus/review?file=combat_test.txt&start=1&end=7&anonymize=1")
        assert rv["headline"].startswith("Kill. Player 1 died first")
        shown = [c["victim"] for c in rv["decisive"] + rv["cascade"]] + [m["victim"] for m in rv["strip"]["markers"]]
        assert shown and all(name == "Player 1" for name in shown)

    def test_digests_feed_seen_before(self, env, monkeypatch, tmp_path):
        base, *_ = env
        self._indexed(monkeypatch, tmp_path)
        from web_server_helpers import CorpusState as _CS
        seen = {}
        monkeypatch.setattr(_CS, "digests", lambda self: seen.setdefault("d", []))
        status, rv = _get_status(base, "/api/corpus/review?file=combat_test.txt&start=1&end=7")
        assert status == 200 and rv["patterns_ready"] is True              # built, just nothing recurring in it

    def test_unknown_file_and_unbuilt_index_and_missing_range(self, env, monkeypatch, tmp_path):
        base, *_ = env
        assert _get_status(base, "/api/corpus/review?file=x.txt&start=1&end=2")[0] == 409
        self._indexed(monkeypatch, tmp_path)
        assert _get_status(base, "/api/corpus/review?file=nope.txt&start=1&end=2")[0] == 404
        assert _get_status(base, "/api/corpus/review?file=combat_test.txt")[0] == 400

    def test_history_review_no_such_pull_no_range_and_success(self, env, tmp_path):
        base, tracker, *_ = env
        assert _get_status(base, "/api/history/9/review")[0] == 404
        _add_pull(tracker)
        status, body = _get_status(base, "/api/history/1/review")
        assert status == 404 and "line-range" in body["error"]
        sample = _write_sample_log(tmp_path)
        _add_pull(tracker, log_path=str(sample), start_line=1, end_line=7)
        status, rv = _get_status(base, "/api/history/2/review")
        assert status == 200 and "Player" in rv["headline"] and rv["decisive"]

    def test_history_review_unreadable_log_is_500_not_a_crash(self, env, tmp_path):
        base, tracker, *_ = env
        _add_pull(tracker, log_path=str(tmp_path / "gone.txt"), start_line=1, end_line=5)
        assert _get_status(base, "/api/history/1/review")[0] == 500

    def test_status_reports_whether_patterns_are_ready(self, env):
        base, *_ = env
        _, body = _get_status(base, "/api/corpus/status")
        assert body["patterns_ready"] is False

    def test_status_with_a_digest_cache_present_does_not_deadlock(self, env, monkeypatch, tmp_path):
        """digests() and status() share one lock; status() once called digests() while holding it,
        which hung the request forever -- but only once a cache file existed."""
        base, *_ = env
        import analysis.patterns as patterns_mod
        cache = tmp_path / "survival_digests.json"
        cache.write_text(json.dumps({"version": patterns_mod.DIGEST_VERSION, "files": {}}), encoding="utf-8")
        monkeypatch.setattr(patterns_mod, "_cache_path", lambda: cache)
        status, body = _get_status(base, "/api/corpus/status")      # urlopen has a 30 s timeout
        assert status == 200 and body["patterns_ready"] is True

    def test_rebuild_also_builds_digests_and_a_digest_failure_keeps_the_index(self, env, monkeypatch):
        base, *_ = env
        import time
        import analysis.corpus as corpus_mod
        import analysis.patterns as patterns_mod
        fake = {"version": 9, "sessions": [], "built_at": 1.0, "log_dir": "x"}
        monkeypatch.setattr(corpus_mod, "build_index", lambda progress=None, force=True: fake)
        calls = []

        def boom(index, progress=None, **kw):
            calls.append(index)
            raise RuntimeError("disk full")
        monkeypatch.setattr(patterns_mod, "build_digests", boom)
        status, body = _post(base, "/api/corpus/rebuild")
        assert status == 200 and body["started"] is True
        for _ in range(100):
            _, st = _get_status(base, "/api/corpus/status")
            if calls and not st["building"]:
                break
            time.sleep(0.05)
        assert calls == [fake]
        assert st["built"] is True and "digests failed" in (st["error"] or "")


class TestWipeBannerRoutes:
    def test_live_carries_a_wipe_field_that_is_none_by_default(self, env):
        base, *_ = env
        status, body = _get_status(base, "/api/live")
        assert status == 200 and body["wipe"] is None

    def test_a_pull_the_watcher_already_reviewed_is_served_from_its_cache(self, env, monkeypatch, tmp_path):
        base, tracker, *_ = env
        from wipe_watch import WipeWatcher
        seen = []
        monkeypatch.setattr(WipeWatcher, "cached_review",
                            lambda self, path, s, e, anon: seen.append((s, e, anon)) or {"headline": "cached"})
        sample = _write_sample_log(tmp_path)
        _add_pull(tracker, log_path=str(sample), start_line=1, end_line=7)
        _, rv = _get_status(base, "/api/history/1/review?anonymize=1")
        assert rv == {"headline": "cached"} and seen == [(1, 7, True)]


class TestPatternsRoute:
    @pytest.fixture
    def indexed(self, env, monkeypatch):
        idx = json.loads(json.dumps(_FAKE_INDEX))
        from web_server_helpers import CorpusState as _CS
        monkeypatch.setattr(_CS, "index", lambda self: idx)
        return env[0]

    def _digests(self, monkeypatch, digests):
        from web_server_helpers import CorpusState as _CS
        monkeypatch.setattr(_CS, "digests", lambda self: digests)

    def _wipes(self, n, boss="Test Boss"):
        from test_review import digests
        return digests(n, boss)

    def test_boss_id_is_required_and_the_index_must_be_built(self, env):
        base, *_ = env
        assert _get_status(base, "/api/corpus/patterns")[0] == 400
        status, body = _get_status(base, "/api/corpus/patterns?boss_id=tb")
        assert status == 200 and body == {"built": False}

    def test_unknown_boss_is_404(self, indexed):
        assert _get_status(indexed, "/api/corpus/patterns?boss_id=nope")[0] == 404

    def test_digests_not_built_yet_says_so(self, indexed, monkeypatch):
        self._digests(monkeypatch, None)
        _, body = _get_status(indexed, "/api/corpus/patterns?boss_id=tb")
        assert body == {"built": True, "ready": False, "boss": "Test Boss"}

    def test_too_few_wipes_reports_the_count_and_no_patterns(self, indexed, monkeypatch):
        self._digests(monkeypatch, self._wipes(3))
        _, body = _get_status(indexed, "/api/corpus/patterns?boss_id=tb")
        assert body["ready"] is True and body["patterns"] is None and body["wipes"] == 3 and body["min_wipes"] == 6

    def test_enough_wipes_returns_the_report(self, indexed, monkeypatch):
        self._digests(monkeypatch, self._wipes(10))
        _, body = _get_status(indexed, "/api/corpus/patterns?boss_id=tb")
        p = body["patterns"]
        assert body["wipes"] == 10 and p["boss"] == "Test Boss" and p["wipes"] == 10
        assert p["causes"][0]["ability"] == "Slam" and p["causes"][0]["pulls_affected"] == 10
        assert p["players"][0]["player"] == "Ana"

    def test_anonymize_hides_names_in_the_report(self, indexed, monkeypatch):
        self._digests(monkeypatch, self._wipes(10))
        _, body = _get_status(indexed, "/api/corpus/patterns?boss_id=tb&anonymize=1")
        assert body["patterns"]["players"][0]["player"] == "Player 1"
        assert "Ana" not in json.dumps(body["patterns"]["players"] + body["patterns"]["unused_tools"])
