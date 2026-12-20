"""
Settings files must survive a save being cut off, the same as history.json.

Each was rewritten in place, and one that didn't parse was treated as empty,
so being closed part-way through a save (a crash, the updater's hard exit)
lost it. overlay_layout.json is the one that hurts: it holds every character's
overlays and every profile, and any one change rewrites all of it.
"""
import os
import threading

import pytest

import storage
from timers import TimerRule


def _rules(label):
    return [TimerRule(keyword=label, label=label, duration_seconds=5.0)]


# name: (file, save, load, two different values)
FILES = {
    "timers": ("timer_rules.json", lambda v: storage.save_timer_rules(_rules(v)),
               lambda: "".join(r.label for r in storage.load_timer_rules()), "a", "b"),
    "timer prefs": ("timer_prefs.json", storage.save_timer_prefs, storage.load_timer_prefs,
                    {"boss": {"t": {"enabled": False}}}, {"boss": {"t": {"enabled": True}}}),
    "layout": ("overlay_layout.json", lambda v: storage.save_overlay_layout({"notes": v}, "Tank"),
               lambda: storage.load_overlay_layout("Tank")["notes"], "a", "b"),
    "audio": ("audio_settings.json", lambda v: storage.save_audio_settings({"muted": v}),
              lambda: storage.load_audio_settings()["muted"], True, False),
    "parsely": ("parsely_settings.json", lambda v: storage.save_parsely_settings({"guild": v}),
                lambda: storage.load_parsely_settings()["guild"], "a", "b"),
    "cleanup": ("cleanup_settings.json", lambda v: storage.save_cleanup_settings({"retention_days": v}),
                lambda: storage.load_cleanup_settings()["retention_days"], 5, 9),
    "hotkey": ("hotkey_settings.json", lambda v: storage.save_hotkey_settings({"lock": v}),
               lambda: storage.load_hotkey_settings()["lock"], "ctrl+a", "ctrl+b"),
    "bundled bases": ("customised_from.json", storage.save_bundled_bases, storage.load_bundled_bases,
                      {"x": "1"}, {"x": "2"}),
}
each_file = pytest.mark.parametrize("name", FILES)


@pytest.fixture(autouse=True)
def _appdata(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)


def _aside(filename):
    return [p.read_bytes() for p in storage.data_dir().glob(filename + ".damaged-*")]


@each_file
def test_a_save_cut_off_midway_leaves_the_old_settings(name, monkeypatch):
    _file, save, load, old, new = FILES[name]
    save(old)

    def die(*_a):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(os, "fsync", die)
        with pytest.raises(KeyboardInterrupt):
            save(new)
    assert load() == old
    save(new)
    assert load() == new


@each_file
@pytest.mark.parametrize("damage", [b'{"a": {"b', b"\x00" * 40, b"\xff\xfe\x81", b"", b'"text"'])
def test_a_damaged_file_gives_defaults_and_is_kept_aside(name, damage):
    filename, save, load, _old, new = FILES[name]
    default = load()
    (storage.data_dir() / filename).write_bytes(damage)
    assert load() == default
    save(new)
    assert load() == new
    assert _aside(filename) == [damage]


def test_a_layout_file_that_cannot_be_read_is_not_overwritten(monkeypatch):
    storage.save_overlay_layout({"notes": "tank"}, "Tank")
    storage.save_overlay_profile("Raid", {"notes": "raid"})

    def locked(*_a, **_k):
        raise PermissionError("in use")
    with monkeypatch.context() as m:
        m.setattr(type(storage.data_dir()), "read_text", locked)
        assert storage.load_overlay_layout("Tank")["notes"] == "", "loading still works"
        with pytest.raises(OSError):
            storage.save_overlay_layout({"notes": "healer"}, "Healer")
    assert storage.load_overlay_layout("Tank")["notes"] == "tank"
    assert storage.list_overlay_profiles() == ["Raid"]


def test_simultaneous_layout_saves_keep_every_character():
    names = [f"Alt{i}" for i in range(20)]
    threads = [threading.Thread(target=storage.save_overlay_layout, args=({"notes": n}, n)) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [storage.load_overlay_layout(n)["notes"] for n in names] == names


def test_a_custom_encounter_with_unreadable_bytes_does_not_stop_the_app(tmp_path):
    from boss_definitions import load_definitions
    (tmp_path / "bad.json").write_bytes(b"\xff\xfe\x81")
    assert load_definitions(tmp_path) == {}


def test_moving_an_overlay_keeps_the_saved_alacrity():
    from app_runtime import CharacterSettingsHolder
    settings = CharacterSettingsHolder()
    settings.sync_for_character("Tank")
    settings.set_alacrity_pct(12.5)
    # what gui._current_layout_snapshot() hands over
    moved = {"locked": False, "frames": {"dps": {"x": 5, "y": 6}}, "notes": "", "hot_grid_slots": []}
    storage.save_overlay_layout(moved, "Tank")

    # and what applying a saved profile does
    storage.save_overlay_profile("Raid", moved)
    storage.save_overlay_layout(storage.load_overlay_profile("Raid"), "Tank")

    restarted = CharacterSettingsHolder()
    restarted.sync_for_character("Tank")
    assert restarted.alacrity_pct == 12.5
    settings.set_alacrity_pct(8.0)
    assert storage.load_overlay_layout("Tank")["frames"] == moved["frames"]
