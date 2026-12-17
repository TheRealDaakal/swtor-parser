"""
Covers hotkeys.py's pure parts and the paths that never touch the OS: combo
parsing/normalizing, input errors reported before any thread starts, and the
persisted setting. Actually registering a key and pressing it needs a live
desktop session, so that was verified by hand rather than in this suite.
"""
import os

import pytest

import storage
from hotkeys import GlobalHotkey, normalize_combo, parse_combo


class TestParseCombo:
    def test_modifiers_and_a_letter(self):
        mods, vk = parse_combo("ctrl+alt+l")
        assert mods == 0x2 | 0x1 and vk == ord("L")

    def test_function_and_named_keys(self):
        assert parse_combo("ctrl+shift+f12")[1] == 0x7B
        assert parse_combo("alt+space")[1] == 0x20

    def test_case_and_spacing_do_not_matter(self):
        assert parse_combo(" Alt + CTRL + l ") == parse_combo("ctrl+alt+l")

    @pytest.mark.parametrize("bad, fragment", [
        ("", "Enter a combination"),
        ("l", "modifier"),                  # a bare key would steal normal typing system-wide
        ("ctrl", "key as well"),
        ("ctrl+a+b", "one key"),
        ("ctrl+f99", "f99"),
        ("ctrl+??", "??"),
    ])
    def test_bad_input_gets_a_message_fit_to_show_the_user(self, bad, fragment):
        with pytest.raises(ValueError) as exc:
            parse_combo(bad)
        assert fragment in str(exc.value)


def test_normalize_gives_one_canonical_spelling():
    assert normalize_combo("Alt + Ctrl + L") == "ctrl+alt+l"
    assert normalize_combo("shift+ctrl+F12") == "ctrl+shift+f12"
    assert normalize_combo("ctrl+space") == "ctrl+space"


@pytest.mark.skipif(os.name != "nt", reason="the hotkey listener is Windows-only")
class TestConfigureWithoutTheOS:
    def test_an_invalid_combo_is_reported_before_any_thread_starts(self):
        hk = GlobalHotkey(lambda: None)
        assert "modifier" in hk.configure("l")
        assert hk._thread is None

    def test_clearing_when_nothing_was_registered_is_a_no_op(self):
        hk = GlobalHotkey(lambda: None)
        assert hk.configure(None) is None
        assert hk._thread is None


class TestHotkeySettings:
    def test_defaults_to_no_hotkey(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        assert storage.load_hotkey_settings() == {"lock": None}

    def test_round_trip_and_clearing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        storage.save_hotkey_settings({"lock": "ctrl+alt+l"})
        assert storage.load_hotkey_settings() == {"lock": "ctrl+alt+l"}
        storage.save_hotkey_settings({"lock": ""})
        assert storage.load_hotkey_settings() == {"lock": None}

    def test_a_corrupt_file_falls_back_to_off(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APPDATA", str(tmp_path))
        storage._hotkey_settings_path().write_text("{not json", encoding="utf-8")
        assert storage.load_hotkey_settings() == {"lock": None}
