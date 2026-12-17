"""
hotkeys.py

A global hotkey for locking/unlocking the floating overlays without leaving
the game -- today that means alt-tabbing to the web UI's checkbox just to
nudge a frame. Registered with the OS's own RegisterHotKey, which only
delivers the one key combination WE register to this process: it doesn't
hook the keyboard, read other keystrokes, or touch the game.

Off by default and user-configurable, because any combination can collide
with a game keybind or another app (SWTOR binds a lot of Ctrl/Alt/Shift
combos). RegisterHotKey fails cleanly if the combo is already taken, and
that error is surfaced to the user instead of silently doing nothing.

RegisterHotKey ties a hotkey to the thread that registered it and that
thread's message queue, so a dedicated worker thread owns registration and
the message loop; configure() just posts it a message and waits for the
result.
"""
import os
import threading
from typing import Callable, Optional, Tuple

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
_MODIFIERS = {"alt": MOD_ALT, "ctrl": MOD_CONTROL, "control": MOD_CONTROL,
              "shift": MOD_SHIFT, "win": MOD_WIN}
_NAMED_KEYS = {"space": 0x20, "tab": 0x09, "enter": 0x0D, "return": 0x0D, "esc": 0x1B,
               "escape": 0x1B, "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23,
               "pageup": 0x21, "pagedown": 0x22, "up": 0x26, "down": 0x28, "left": 0x25,
               "right": 0x27}


def parse_combo(text: str) -> Tuple[int, int]:
    """'ctrl+alt+l' -> (modifier flags, virtual-key code). Requires at least
    one modifier (a bare letter would steal normal typing system-wide) and
    exactly one key. Raises ValueError with a message fit to show the user."""
    parts = [p.strip().lower() for p in (text or "").split("+") if p.strip()]
    if not parts:
        raise ValueError("Enter a combination like ctrl+alt+l.")
    mods, key = 0, None
    for part in parts:
        if part in _MODIFIERS:
            mods |= _MODIFIERS[part]
        elif key is not None:
            raise ValueError("Use one key plus modifiers, e.g. ctrl+alt+l.")
        elif len(part) == 1 and part.isalnum():
            key = ord(part.upper())
        elif part.startswith("f") and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            key = 0x70 + int(part[1:]) - 1
        elif part in _NAMED_KEYS:
            key = _NAMED_KEYS[part]
        else:
            raise ValueError(f"Don't know the key '{part}'.")
    if key is None:
        raise ValueError("Add a key as well as the modifier, e.g. ctrl+alt+l.")
    if not mods:
        raise ValueError("Add a modifier (ctrl, alt, shift or win) so it doesn't steal normal typing.")
    return mods, key


def normalize_combo(text: str) -> str:
    """Canonical display form: modifiers in a fixed order, then the key."""
    mods, key = parse_combo(text)
    names = [n for flag, n in ((MOD_CONTROL, "ctrl"), (MOD_ALT, "alt"), (MOD_SHIFT, "shift"),
                                (MOD_WIN, "win")) if mods & flag]
    key_name = next((n for n, v in _NAMED_KEYS.items() if v == key and n not in ("return", "escape")), None)
    if key_name is None:
        key_name = f"f{key - 0x70 + 1}" if 0x70 <= key <= 0x87 else chr(key).lower()
    return "+".join(names + [key_name])


class GlobalHotkey:
    """One global hotkey that calls `callback` (on the worker thread, so keep
    it quick and thread-safe -- OverlayManager.toggle_lock only flips a bool
    and queues work). Windows only; elsewhere configure() reports that."""

    _HOTKEY_ID = 0x5D50  # arbitrary, just has to be unique within this thread

    def __init__(self, callback: Callable[[], None]):
        self._callback = callback
        self._thread: Optional[threading.Thread] = None
        self._tid = 0
        self._ready = threading.Event()
        self._done = threading.Event()
        self._pending: Optional[str] = None
        self._error: Optional[str] = None
        self._lock = threading.Lock()
        self._registered = False

    def configure(self, combo: Optional[str]) -> Optional[str]:
        """Registers `combo` (or clears the hotkey for None/''). Returns an
        error message, or None on success."""
        if os.name != "nt":
            return "Global hotkeys are only supported on Windows."
        if combo:
            try:
                parse_combo(combo)
            except ValueError as exc:
                return str(exc)
        elif not self._thread:
            return None  # nothing registered, nothing to clear
        import ctypes
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="global-hotkey", daemon=True)
                self._thread.start()
                self._ready.wait(2.0)
            self._pending = combo or None
            self._error = None
            self._done.clear()
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x8000, 0, 0)  # WM_APP
            if not self._done.wait(2.0):
                return "The hotkey thread didn't respond."
            return self._error

    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        self._tid = kernel32.GetCurrentThreadId()
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create this thread's message queue
        self._ready.set()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                try:
                    self._callback()
                except Exception:
                    pass  # never let a callback bug kill the listener
            elif msg.message == 0x8000:  # WM_APP: (re)configure
                self._apply(user32, kernel32)
        if self._registered:
            user32.UnregisterHotKey(None, self._HOTKEY_ID)

    def _apply(self, user32, kernel32) -> None:
        if self._registered:
            user32.UnregisterHotKey(None, self._HOTKEY_ID)
            self._registered = False
        combo, self._error = self._pending, None
        if combo:
            mods, vk = parse_combo(combo)
            if user32.RegisterHotKey(None, self._HOTKEY_ID, mods | MOD_NOREPEAT, vk):
                self._registered = True
            elif kernel32.GetLastError() == 1409:  # ERROR_HOTKEY_ALREADY_REGISTERED
                self._error = "That combination is already used by another program. Pick a different one."
            else:
                self._error = "Windows wouldn't register that combination."
        self._done.set()
