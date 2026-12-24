"""
storage.py

Local JSON persistence so history and timer rules survive restarts.
Everything lives under a per-user data directory:

    Windows: %APPDATA%\\swtor-parser\\
    other:   ~/.swtor-parser/

Files:
    history.json         -- list of completed Encounter.to_dict() entries
    timer_rules.json     -- list of TimerRule.to_dict() entries
    overlay_layout.json  -- which floating bar frames were open, where, and
                             whether they were locked, so the picker and the
                             frames themselves come back exactly as left --
                             stored per character (a tank alt and a healer
                             alt want different frames up), under a
                             "default" entry used before the local player
                             is known yet

Every file is saved all-or-nothing (_write_json), and one that turns out to
be damaged is moved aside, never overwritten (_read_json).
"""

import functools
import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from stats import Encounter, HISTORY_LIMIT
from timers import TimerRule


def data_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home()
    d = base / ("swtor-parser" if appdata else ".swtor-parser")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _history_path() -> Path:
    return data_dir() / "history.json"


def _rules_path() -> Path:
    return data_dir() / "timer_rules.json"


# Held across each read-modify-write of history.json: the history-writer
# thread, a log import and the close-the-app path can all append at once, and
# without it the slower one saves a list missing the other's pull.
_history_lock = threading.RLock()


def _retry_if_locked(action):
    """Runs a file operation, retrying briefly: on Windows an antivirus or
    indexer holding the file open for a moment makes it fail."""
    for delay in (0.05, 0.2, 0.5):
        try:
            return action()
        except PermissionError:
            time.sleep(delay)
    return action()


def _read_json(path: Path, shape: type):
    """The file's contents, or an empty `shape` (dict/list) if there is none.
    A damaged file is moved aside, never just treated as empty: the next save
    would then replace everything that was in it -- 200 pulls, or every
    character's overlay layout. Raises OSError if the file is there but can't
    be read (or moved), so a caller about to save doesn't write over it."""
    if not path.exists():
        return shape()
    try:
        data = json.loads(_retry_if_locked(lambda: path.read_text(encoding="utf-8")))
        if isinstance(data, shape):
            return data
    except ValueError:  # bad JSON, or bytes that aren't even text
        pass
    aside = path.with_name(f"{path.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
    _retry_if_locked(lambda: path.replace(aside))
    print(f"{path.name} was damaged; kept it as {aside}")
    return shape()


def _write_json(path: Path, data) -> None:
    """All or nothing: writes a temp file and swaps it in, so being killed
    part-way (a crash, or the updater's hard exit) leaves the old file."""
    text = json.dumps(data, indent=2)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    _retry_if_locked(lambda: os.replace(tmp, path))


# For every settings file. Separate from history's, whose saves are much
# bigger: moving an overlay shouldn't wait for one.
_settings_lock = threading.RLock()


def _settings_update(func):
    """Holds the lock across a whole read-modify-write: the overlay thread, the
    web UI and the log reader all save settings, some to the same file."""
    @functools.wraps(func)
    def locked(*args, **kwargs):
        with _settings_lock:
            return func(*args, **kwargs)
    return locked


def _load_settings(path: Path, shape: type = dict):
    """_read_json for loading: a file that can't be read right now gives the
    defaults rather than stopping the app from starting."""
    try:
        with _settings_lock:
            return _read_json(path, shape)
    except OSError:
        return shape()


@_settings_update
def save_json(path: Path, data) -> None:
    _write_json(path, data)


def load_history() -> List[Encounter]:
    try:
        with _history_lock:
            raw = _read_json(_history_path(), list)
    except OSError:
        return []
    encounters = [Encounter.from_dict(d) for d in raw]
    _backfill_real_start_times(encounters)
    return encounters


def _backfill_real_start_times(encounters: List[Encounter]) -> None:
    """One-time best-effort backfill for history.json entries saved before
    Encounter.real_start_time existed (see stats.py) -- powers the History
    tab's Date column. Re-derives it by replaying each unique still-on-disk
    log file once (analysis.corpus.replay_pulls already reconstructs the
    real calendar date from SWTOR's own filename) and matching pulls back
    to entries by OVERLAPPING line range, not an exact match: a real corpus
    showed old entries' start_line/end_line can drift by thousands of lines
    from what today's replay_pulls produces for the very same file (an
    older pull-splitting version recorded them, before a later fix changed
    where boundaries land -- see "Unify live vs offline pull splitting").
    Overlap is still a geometric fact, not a guess -- two ranges overlapping
    in the same file cover the same underlying log lines, hence the same
    real moment -- so this stays honest while tolerating that drift.
    Entries whose file is gone, or whose range overlaps nothing replayed,
    keep showing no date rather than a guessed one.

    Mutates `encounters` in place and re-saves once if anything changed, so
    this only ever does real work the FIRST load after upgrading -- every
    load after that finds every entry already has real_start_time (or
    already tried and failed) and returns immediately."""
    needs = [e for e in encounters if e.real_start_time is None and e.log_path
             and e.start_line is not None and e.end_line is not None]
    if not needs:
        return
    from analysis.corpus import replay_pulls  # local import: corpus.py imports storage, so this avoids a module cycle
    by_path: Dict[str, List[Encounter]] = {}
    for e in needs:
        by_path.setdefault(e.log_path, []).append(e)
    changed = False
    for log_path, group in by_path.items():
        if not os.path.exists(log_path):
            continue
        try:
            pulls = replay_pulls(log_path, {})
        except OSError:
            continue
        ranges = [(p["encounter"].start_line, p["encounter"].end_line, p["encounter"].real_start_time)
                  for p in pulls]
        for e in group:
            for p_start, p_end, real_start_time in ranges:
                if real_start_time is None:
                    continue
                if e.start_line <= p_end and e.end_line >= p_start:  # overlap
                    e.real_start_time = real_start_time
                    changed = True
                    break
    if changed:
        save_history(encounters)


def backup_history(suffix: str) -> Optional[Path]:
    """Copies history.json aside before something rewrites it wholesale,
    and returns the backup path (None if there was nothing to copy, or the
    copy failed).

    Exists for the one-time migration that rebuilds every stored row from
    its original log (see history_migration.py): that legitimately DROPS
    rows -- 56 of 200 on this developer's own history, all of them
    between-pull healing segments that were never fights -- and a bad
    judgment call there would otherwise be unrecoverable. Never overwrites
    an existing backup, so the pre-migration state survives even if the
    migration somehow runs twice.
    """
    src = _history_path()
    if not src.exists():
        return None
    dst = src.with_name(f"{src.name}.{suffix}")
    if dst.exists():
        return dst
    try:
        shutil.copy2(src, dst)
    except OSError:
        return None
    return dst


def save_history(encounters: List[Encounter]) -> None:
    trimmed = encounters[-HISTORY_LIMIT:]
    with _history_lock:
        _write_json(_history_path(), [e.to_dict() for e in trimmed])


def append_history_entry(encounter: Encounter) -> None:
    """Append one completed encounter without needing the full in-memory list.
    Raises OSError, leaving the file alone, if it can't be read or written."""
    with _history_lock:
        rows = _read_json(_history_path(), list)
        rows.append(encounter.to_dict())
        _write_json(_history_path(), rows[-HISTORY_LIMIT:])


def remove_history_entry(log_path, start_line, end_line) -> None:
    """Remove the newest saved entry for this pull, if there is one. Raises
    OSError, leaving the file alone, if it can't be read or written."""
    with _history_lock:
        rows = _read_json(_history_path(), list)
        for i in range(len(rows) - 1, -1, -1):
            r = rows[i]
            if (r.get("log_path"), r.get("start_line"), r.get("end_line")) == (log_path, start_line, end_line):
                del rows[i]
                _write_json(_history_path(), rows)
                return


def _parsely_settings_path() -> Path:
    return data_dir() / "parsely_settings.json"


def load_parsely_settings() -> dict:
    """Returns dict with keys: username, password, guild, guild_log, visibility.
    Note: password is stored in plaintext locally, same tradeoff BARAS itself
    makes for this -- there's no more secure option without a proper OS
    keychain integration."""
    defaults = {
        "username": "", "password": "", "guild": "",
        "guild_log": False, "visibility": 1,
    }
    data = _load_settings(_parsely_settings_path())
    defaults.update(data)
    return defaults


def save_parsely_settings(settings: dict) -> None:
    save_json(_parsely_settings_path(), settings)


def _cleanup_settings_path() -> Path:
    return data_dir() / "cleanup_settings.json"


def load_cleanup_settings() -> dict:
    """Returns dict with keys: retention_days (float), last_run (ISO
    timestamp string or None). 0 disables archiving entirely -- a fresh
    install shouldn't start silently gzipping files the user never asked
    to have touched, so this is the explicit default."""
    defaults = {"retention_days": 0, "last_run": None}
    data = _load_settings(_cleanup_settings_path())
    defaults.update(data)
    return defaults


def save_cleanup_settings(settings: dict) -> None:
    save_json(_cleanup_settings_path(), settings)


def _hotkey_settings_path() -> Path:
    return data_dir() / "hotkey_settings.json"


def load_hotkey_settings() -> dict:
    """{"lock": "ctrl+alt+l" | None} -- the global hotkey that toggles the
    overlay lock. None (the default) means no hotkey is registered at all;
    see hotkeys.py for why it's opt-in."""
    lock = _load_settings(_hotkey_settings_path()).get("lock")
    return {"lock": lock if isinstance(lock, str) and lock.strip() else None}


def save_hotkey_settings(settings: dict) -> None:
    lock = settings.get("lock")
    save_json(_hotkey_settings_path(), {"lock": lock if isinstance(lock, str) and lock.strip() else None})


def _timer_prefs_path() -> Path:
    return data_dir() / "timer_prefs.json"


def _clean_timer_prefs(data) -> dict:
    """{encounter_id: {timer_key: {enabled?, voice_alert?, warn_seconds_before?}}},
    dropping anything malformed and any timer left with no preference."""
    out: dict = {}
    if not isinstance(data, dict):
        return out
    for enc_id, per_timer in data.items():
        if not isinstance(enc_id, str) or not isinstance(per_timer, dict):
            continue
        timers = {}
        for key, p in per_timer.items():
            if not isinstance(key, str) or not isinstance(p, dict):
                continue
            clean = {}
            if isinstance(p.get("enabled"), bool):
                clean["enabled"] = p["enabled"]
            if isinstance(p.get("voice_alert"), bool):
                clean["voice_alert"] = p["voice_alert"]
            if "warn_seconds_before" in p:
                try:
                    clean["warn_seconds_before"] = max(0.0, float(p["warn_seconds_before"]))
                except (TypeError, ValueError):
                    pass
            if clean:
                timers[key] = clean
        if timers:
            out[enc_id] = timers
    return out


def load_timer_prefs() -> dict:
    """Per-timer preferences layered over bundled boss definitions -- see
    boss_definitions.apply_timer_prefs for why they're stored apart from the
    definition files."""
    return _clean_timer_prefs(_load_settings(_timer_prefs_path()))


def save_timer_prefs(prefs: dict) -> dict:
    clean = _clean_timer_prefs(prefs)
    save_json(_timer_prefs_path(), clean)
    return clean


def _bundled_bases_path() -> Path:
    return data_dir() / "customised_from.json"


def load_bundled_bases() -> dict:
    """{encounter_id: fingerprint of the bundled file the user's customised
    copy was made from} -- lets the app say "the bundled version has changed
    since you customised this". Absent for copies made before this existed;
    those can't be compared, so nothing is claimed about them."""
    data = _load_settings(_bundled_bases_path())
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def save_bundled_bases(bases: dict) -> None:
    save_json(_bundled_bases_path(), bases)


def _audio_settings_path() -> Path:
    return data_dir() / "audio_settings.json"


def load_audio_settings() -> dict:
    """Returns dict with keys: muted (bool, global kill switch) and
    category_muted (dict of TimerRule.category -> bool). Only "boss",
    "custom", and "phase" are included -- the other categories ("dot",
    "hot", "cooldown") are always registered with voice_alert=False (see
    dots_hots.py/cooldowns.py) and never produce sound, so a toggle for
    them would do nothing. Reported by a tester: mechanic alerts fired
    every few seconds with no in-app way to turn them down, only Windows'
    own volume mixer -- this is the settings audio.py's speak()/play_wav()
    are gated on (see audio.set_mute_settings)."""
    defaults = {
        "muted": False,
        "category_muted": {"boss": False, "custom": False, "phase": False},
        # Per overlay frame -- see timers.sound_layer(). Mutes exactly what
        # that frame displays.
        "layer_muted": {"timers": False, "alerts": False,
                        "cooldowns": False, "dots": False},
        # Per boss encounter, keyed by definition id. Sparse on purpose:
        # only bosses the user has actually toggled are stored, so this
        # doesn't balloon to 163 entries on a fresh install.
        "encounter_muted": {},
    }
    data = _load_settings(_audio_settings_path())
    merged_categories = dict(defaults["category_muted"])
    merged_categories.update(data.get("category_muted", {}))
    merged_layers = dict(defaults["layer_muted"])
    merged_layers.update(data.get("layer_muted", {}))
    defaults.update(data)
    defaults["category_muted"] = merged_categories
    defaults["layer_muted"] = merged_layers
    defaults["encounter_muted"] = dict(data.get("encounter_muted", {}))
    return defaults


def save_audio_settings(settings: dict) -> None:
    save_json(_audio_settings_path(), settings)


def load_timer_rules() -> List[TimerRule]:
    rules = []
    for d in _load_settings(_rules_path(), list):
        rules.append(
            TimerRule(
                keyword=d["keyword"],
                label=d.get("label", d["keyword"]),
                duration_seconds=d.get("duration_seconds", 10.0),
                only_target=d.get("only_target"),
                only_source=d.get("only_source"),
                voice_alert=d.get("voice_alert", True),
                warn_seconds_before=d.get("warn_seconds_before", 0.0),
                audio_path=d.get("audio_path"),
                countdown_from=d.get("countdown_from", 0),
                alert_at_stacks=d.get("alert_at_stacks", 0),
            )
        )
    return rules


def save_timer_rules(rules: List[TimerRule]) -> None:
    data = [
        {
            "keyword": r.keyword,
            "label": r.label,
            "duration_seconds": r.duration_seconds,
            "only_target": r.only_target,
            "only_source": r.only_source,
            "voice_alert": r.voice_alert,
            "warn_seconds_before": r.warn_seconds_before,
            "audio_path": r.audio_path,
            "countdown_from": r.countdown_from,
            "alert_at_stacks": r.alert_at_stacks,
        }
        for r in rules
    ]
    save_json(_rules_path(), data)


def _overlay_layout_path() -> Path:
    return data_dir() / "overlay_layout.json"


_DEFAULT_LAYOUT = {"locked": False, "frames": {}, "notes": "", "alacrity_pct": 0.0, "hot_grid_slots": []}


def _normalize_layout(data: dict) -> dict:
    layout = dict(_DEFAULT_LAYOUT)
    layout.update(data or {})
    if not isinstance(layout.get("frames"), dict):
        layout["frames"] = {}
    return layout


def _read_overlay_layout_root() -> dict:
    """Raw {"default": {...}, "characters": {...}, "profiles": {...}} shape
    on disk, migrating an old flat single-layout file (or one saved before
    "profiles" existed) in place on first read so every caller -- per-
    character load/save and the named-profile functions below -- sees the
    same shape without repeating the migration logic. Raises OSError if the
    file can't be read: every save rewrites all of it, so carrying on with an
    empty one would wipe the other characters and profiles."""
    path = _overlay_layout_path()
    if not path.exists():
        return {"default": {}, "characters": {}, "profiles": {}}
    data = _read_json(path, dict)
    changed = False
    if "characters" not in data and "frames" in data:
        # Old flat single-layout file -- migrate in place, once, on read.
        data = {"default": data, "characters": {}}
        changed = True
    if not isinstance(data.get("characters"), dict):
        data["characters"] = {}
        changed = True
    if not isinstance(data.get("default"), dict):
        data["default"] = {}
        changed = True
    if not isinstance(data.get("profiles"), dict):
        data["profiles"] = {}
        changed = True
    if changed:
        try:
            _write_json(path, data)
        except OSError:
            pass
    return data


def _load_overlay_layout_root() -> dict:
    """_read_overlay_layout_root for callers that aren't about to save."""
    try:
        with _settings_lock:
            return _read_overlay_layout_root()
    except OSError:
        return {"default": {}, "characters": {}, "profiles": {}}


def _write_overlay_layout_root(data: dict) -> None:
    _write_json(_overlay_layout_path(), data)


def load_overlay_layout(character: Optional[str] = None) -> dict:
    """Returns {"locked": bool, "frames": {key: {"x": int, "y": int}}} for
    the given character (a tank alt and a healer alt want different frames
    up), or the pre-per-character default when `character` is None -- e.g.
    at startup, before the local player has actually been identified from
    the log yet. A frame's mere presence in "frames" is what the picker's
    checkboxes read on startup to decide which boxes start ticked -- this
    is both the position store and the "what was open" store, so there's
    one source of truth instead of two files that could disagree."""
    data = _load_overlay_layout_root()
    if character:
        # A specific character with no saved layout yet gets clean empty
        # defaults -- NOT the "default" slot's frames, which would mean a
        # freshly-seen alt inherits whatever the pre-character-known state
        # happened to have up, rather than starting from a blank slate.
        return _normalize_layout(data["characters"].get(character, {}))
    return _normalize_layout(data["default"])


@_settings_update
def save_overlay_layout(layout: dict, character: Optional[str] = None) -> None:
    """Saves the parts given; any other part already saved is kept. The overlay
    side doesn't know about alacrity_pct, and used to erase it every time a
    frame was moved."""
    data = _read_overlay_layout_root()
    if character:
        data["characters"][character] = {**data["characters"].get(character, {}), **layout}
    else:
        data["default"] = {**data["default"], **layout}
    _write_overlay_layout_root(data)


AUTO_PROFILE_DIFFICULTIES = ("story", "veteran", "master")


def _clean_auto_rules(rules) -> list:
    """Normalizes rules to {"group_size": int|None, "difficulty": str|None,
    "profile": str} and drops anything malformed rather than failing the
    whole save over one bad row."""
    cleaned = []
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict):
            continue
        profile = str(rule.get("profile") or "").strip()
        if not profile:
            continue
        size = rule.get("group_size")
        if size in (None, ""):
            size = None
        else:
            try:
                size = int(size)
            except (TypeError, ValueError):
                continue
            if size <= 0:
                continue
        difficulty = str(rule.get("difficulty") or "").strip().lower() or None
        if difficulty is not None and difficulty not in AUTO_PROFILE_DIFFICULTIES:
            continue
        cleaned.append({"group_size": size, "difficulty": difficulty, "profile": profile})
    return cleaned


def load_auto_profile_rules() -> list:
    """Ordered rules for auto_profile.AreaProfileSwitcher: zone into an
    instance matching a rule's group size/difficulty and that profile is
    applied. Stored alongside the profiles themselves."""
    return _clean_auto_rules(_load_overlay_layout_root().get("auto_rules", []))


@_settings_update
def save_auto_profile_rules(rules) -> list:
    data = _read_overlay_layout_root()
    data["auto_rules"] = _clean_auto_rules(rules)
    _write_overlay_layout_root(data)
    return data["auto_rules"]


def list_overlay_profiles() -> list:
    """Names of saved overlay profiles (e.g. "Healing", "DPS Burn"),
    sorted -- a named, hand-saved snapshot a player switches to on
    purpose, distinct from the automatic per-character layout above."""
    return sorted(_load_overlay_layout_root()["profiles"].keys())


def load_overlay_profile(name: str) -> Optional[dict]:
    """Returns the saved layout for a named profile, or None if no
    profile by that name exists."""
    profiles = _load_overlay_layout_root()["profiles"]
    if name not in profiles:
        return None
    layout = _normalize_layout(profiles[name])
    # A character's own stat, not part of a profile: applying one must not reset it.
    layout.pop("alacrity_pct", None)
    return layout


@_settings_update
def save_overlay_profile(name: str, layout: dict) -> None:
    data = _read_overlay_layout_root()
    data["profiles"][name] = layout
    _write_overlay_layout_root(data)


@_settings_update
def delete_overlay_profile(name: str) -> None:
    data = _read_overlay_layout_root()
    data["profiles"].pop(name, None)
    _write_overlay_layout_root(data)
