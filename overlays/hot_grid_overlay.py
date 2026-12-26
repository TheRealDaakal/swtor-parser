from .hot_overlay import HotOverlay
"""
overlay.py

Chrome-less, background-transparent bar overlays that float directly on the
game -- the ORBS/BARAS style -- rather than a window sitting on top of it.

The trick is Windows-only: `-transparentcolor` tells the window manager to
punch out every pixel of one exact colour. Paint the window and canvas that
colour and only the marks you draw remain visible, so there is no panel, no
border and no background at all. Those punched-out regions are also
click-through, so the overlay doesn't eat mouse input meant for the game.

Two deliberate departures from the chart palette used elsewhere:

- Colours are more saturated. The chart palette is validated against a known
  fixed surface; an overlay sits on whatever the game is rendering, which
  might be a white flash or a dark corridor a second later. Legibility on an
  unknown, moving backdrop wins.
- Every string is drawn with a 1px black outline (the same text stamped at
  eight offsets underneath). Canvas text has no stroke option, and without
  it light text vanishes the moment something bright passes behind it.

Falls back to a plain dark panel if `-transparentcolor` isn't supported, so
this degrades instead of breaking off-Windows.
"""

import ctypes
import os
import tkinter as tk
import tkinter.font as tkfont

# Any colour that will never be drawn deliberately. Pure magenta is the
# convention; a near-black is used here so the fallback (opaque) case still
# looks like a dark panel rather than a magenta slab.
TRANSPARENT_KEY = "#010203"

# Bars sit on a dim panel rather than bare game, so they don't need to shout.
DAMAGE_BAR = "#c2453c"
HEAL_BAR = "#2f8f63"
TAKEN_BAR = "#8d3b57"
ABSORBED_BAR = "#3170b8"  # same blue family as boss timers -- reads as "defence", not damage
THREAT_BAR = "#d9a53a"    # amber -- "you might pull this", distinct from damage/heal/defence colours
EFFECTIVE_HEAL_BAR = "#6fc79a"  # lighter shade of HEAL_BAR -- same family, distinct at a glance
BOSS_DAMAGE_BAR = "#dd7268"     # lighter shade of DAMAGE_BAR -- same family, distinct at a glance
NOTES_BAR = "#9a7fd1"           # soft lavender -- utility/info, not damage/heal/defence/threat
PANEL = "#15171d"        # cool charcoal, not flat black -- reads as "app", not "hole in the screen"
PANEL_EDGE = "#33363e"
LOCK_EDGE = "#4a9eff"  # panel border while locked -- the visual "don't touch"

# ---- Win32: true click-through while locked ---------------------------
# Disabling the drag/close handlers isn't enough on its own -- the window
# would still swallow the click (just do nothing with it), which means a
# locked frame sitting over a boss's clickable ground effect would eat the
# click instead of passing it to the game. WS_EX_TRANSPARENT makes Windows
# route mouse input straight through to whatever's underneath, regardless
# of what's drawn. -transparentcolor already implies WS_EX_LAYERED; adding
# WS_EX_TRANSPARENT on top is the standard, supported combination.
_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020
_GA_ROOT = 2


def _set_clickthrough(win: tk.Toplevel, enable: bool) -> None:
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        win.update_idletasks()
        hwnd = user32.GetAncestor(win.winfo_id(), _GA_ROOT)
        style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        style = (style | _WS_EX_TRANSPARENT) if enable else (style & ~_WS_EX_TRANSPARENT)
        user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, style)
    except Exception:
        pass  # visual lock indicator still applies; worst case it stays draggable

TEXT = "#ffffff"
TEXT_DIM = "#9a9890"
OUTLINE = "#000000"
DIVIDER = "#3a3d44"

ROW_H = 32
PAD_X = 16
PAD_TOP = 14
PAD_BOTTOM = 12
# Rounded-card chrome -- a flat-rectangle panel with a 1px border is what
# reads as a dated Windows utility; a rounded card with a coloured left
# accent stripe is the actual visual language BARAS/modern overlays use.
CORNER_RADIUS = 14
STRIPE_W = 4
HEADER_H = 34
TRACK_H = 3
FONT_TITLE = ("Segoe UI", 12, "bold")
FONT = ("Segoe UI", 10)
FONT_VALUE = ("Segoe UI", 10, "bold")
FONT_SMALL = ("Segoe UI", 9)
# Window alpha applies to everything NOT punched out by the colour key, so
# the panel reads as translucent while the region around it stays fully
# absent. Tk can't do per-pixel alpha, and this combination is the only way
# to get "dim slab, no window edges" -- which is what BARAS actually does.
PANEL_ALPHA = 0.85

KIND_COLOURS = {"dps": DAMAGE_BAR, "hps": HEAL_BAR, "taken": TAKEN_BAR,
                "absorbed": ABSORBED_BAR, "alerts": "#ff7a68", "threat": THREAT_BAR,
                "effective_hps": EFFECTIVE_HEAL_BAR, "boss_dps": BOSS_DAMAGE_BAR,
                "notes": NOTES_BAR, "hots_grid": "#3aa876", "boss_hp": BOSS_DAMAGE_BAR,
                # Matches TimerOverlay.render()'s own internal row palette
                # (boss/cooldown/dot categories) -- without these, all three
                # of "timers"/"cooldowns"/"dots" fell back to the same red
                # DAMAGE_BAR stripe, on top of already sharing the same
                # "Timers" header text (see KIND_TITLES).
                "timers": "#3170b8", "cooldowns": "#d9a53a", "dots": "#3aa876"}
KIND_TITLES = {
    # "hps" is raw healing power output, overheal included -- see
    # PlayerStats.healing_done. Used to be mislabeled "Effective Healing"
    # here despite never having subtracted overheal; "effective_hps" below
    # is the real thing, added once overheal parsing existed to compute it.
    "dps": "Damage", "hps": "Healing (Raw)", "taken": "Damage Taken",
    # Raw absorbed magnitude, not a percentage -- see gui.py's
    # _refresh_bar_overlays for why (bars need a comparable quantity; the
    # live table's "Mitigated" column already carries the per-person %).
    "absorbed": "Shield Absorbed",
    "alerts": "Alerts",
    "effective_hps": "Healing (Effective)",
    "boss_dps": "Boss DPS",
    "notes": "Notes",
    "hots_grid": "HoTs expiring (grid)",
    "boss_hp": "Boss Health",
    "timers": "Timers",
    "cooldowns": "Cooldowns",
    "dots": "DoT Tracker",
}

# Which frames can be toggled, grouped the way BARAS groups them. Each entry
# is (key, label, group). The key is what gui.py switches on when building
# and refreshing the frame.
AVAILABLE_OVERLAYS = [
    ("boss_hp",       "Boss Health + Target",       "Encounter"),
    ("dps",           "Damage (Raw, all targets)", "Metrics"),
    ("boss_dps",      "Boss DPS (no fluff)",        "Metrics"),
    ("hps",           "Healing (Raw)",              "Metrics"),
    ("effective_hps", "Healing (Effective)",        "Metrics"),
    ("taken",         "Damage Taken",                "Metrics"),
    ("absorbed",      "Shield Absorbed",             "Metrics"),
    ("timers",        "Timers",                      "Encounter"),
    ("alerts",        "Mechanic Alerts (Stack/Move/Spread)", "Encounter"),
    ("cooldowns",     "Cooldowns",                    "Effects"),
    ("hots",          "HoTs expiring",                "Effects"),
    ("hots_grid",     "HoTs expiring (grid)",         "Effects"),
    ("dots",          "DoT tracker",                  "Effects"),
    ("notes",         "Notes",                        "Effects"),
]
OVERLAY_GROUPS = ["Metrics", "Encounter", "Effects"]


def compact(v):
    """23,540 -> 23.54K. Overlay columns are narrow and a raid's numbers run
    to six digits; full separators don't fit and aren't read at a glance."""
    if v is None:
        return "-"
    a = abs(v)
    if a >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if a >= 1_000:
        return f"{v / 1_000:.2f}K"
    return f"{v:,.0f}"


class HotGridOverlay(HotOverlay):
    """Same HotTracker.expiring() data as HotOverlay, laid out as a grid of
    per-player cells instead of a sorted list -- one cell per raid member
    recently seen, with a line for each of your HoTs on them, coloured by
    how soon it expires (same URGENT/SOON thresholds as the list version).

    This is deliberately NOT BARAS's full raid-frame grid (every buff/debuff
    per player) -- that needs a whole per-player effect-tracking subsystem
    and icon assets this project doesn't have. It answers the same "who
    needs healing" question the list already does, just scannable as a
    block instead of read top-to-bottom -- a real layout upgrade, not a
    reimplementation of the bigger BARAS feature.

    Cell positions are user-assigned (click a cell, then click another to
    swap), not urgency-sorted -- see self.slots. Deliberately NOT a full
    raid-roster overlay: a player only gets a slot the first time one of
    your HoTs is tracked on them, and their cell disappears again (leaving
    its position reserved, not backfilled by anyone else) whenever they
    have nothing active, exactly like the old auto-sorted version did --
    the only change is WHERE a given player's cell lives.

    A position is kept for someone only while they're around: once they've
    been missing from the log for a while (HotTracker.present_players), the
    next new player may take it. Otherwise last week's group, restored from
    the saved layout, held the first cells of tonight's grid as blanks.
    """

    GRID_COLS = 3
    CELL_H = 40  # name + one HoT line
    LINE_H = 15  # each further HoT line
    CELL_GAP = 6
    CLICK_SLOP = 4  # px -- release within this of the press = a click, not a drag
    SELECTED_EDGE = LOCK_EDGE  # reuse the existing "interactive state" blue, not a new colour

    def __init__(self, root, x=40, y=760, width=280, rows=12, on_close=None,
                 on_move=None, within_seconds=None, height=None, initial_slots=None):
        super().__init__(root, x=x, y=y, width=width, rows=rows,
                         on_close=on_close, on_move=on_move,
                         within_seconds=within_seconds, height=height)
        self.kind = "hots_grid"
        # index = grid position, value = assigned player name (or None for
        # an unassigned/reserved-but-empty slot). Restored from the saved
        # per-character layout so positions survive a restart.
        self.slots: list = [s if s else None for s in (initial_slots or [])]
        self._selected_slot = None
        self._lines = 1  # most HoTs seen on one player; only grows, so cells don't jump in size
        self._cell_rects = []  # [(slot_index, x0, y0, x1, y1), ...] from the last render(), for hit-testing
        self._click_origin = None

    def _content_height(self) -> int:
        return self.height - PAD_TOP - HEADER_H - PAD_BOTTOM

    def _capacity(self) -> int:
        """How many cells fit in the window at their smallest size."""
        fit = (self._content_height() + self.CELL_GAP) // (self.CELL_H + self.CELL_GAP)
        return self.GRID_COLS * max(1, fit)

    def _slot_for(self, name: str, keep: set) -> int:
        """Returns name's existing slot, or assigns one: the first empty
        slot or one whose player isn't in `keep`, else a new one at the end.
        -1 if the window has no room (resize the panel bigger to fit more)."""
        capacity = self._capacity()
        old = self.slots.index(name) if name in self.slots else None
        if old is not None and old < capacity:
            return old
        idx = next((i for i, held_by in enumerate(self.slots[:capacity])
                    if held_by is None or held_by not in keep), None)
        if idx is None:
            if len(self.slots) >= capacity:
                return -1
            self.slots.append(None)
            idx = len(self.slots) - 1
        if old is not None:
            self.slots[old] = None
        self.slots[idx] = name
        return idx

    @staticmethod
    def _tag(effect: str) -> str:
        """Kolto Shell -> KS. A cell is too narrow for the full name."""
        words = effect.split()
        return "".join(w[0] for w in words).upper() if len(words) > 1 else effect[:2]

    def _colour(self, r) -> str:
        # Something this short (Kolto Pods, 2.5 s) is always "about to drop".
        # Red would mean nothing, and hide the state of the shell beside it.
        if r["duration"] > self.SOON:
            if r["remaining"] <= self.URGENT:
                return "#e2564a"
            if r["remaining"] <= self.SOON:
                return "#d9a53a"
        return "#3aa876"

    def render(self, rows, total=None, subtitle=None, present=None):
        """rows: dicts from HotTracker.expiring() -- identical input shape
        to HotOverlay.render(), just drawn at each player's assigned
        position instead of urgency-sort order.

        present: names of the players around right now. None = not known, so
        every position is kept."""
        self._last_render = ((rows,), {"total": total, "subtitle": subtitle, "present": present})
        c = self.canvas
        c.delete("all")
        self._cell_rects = []
        cx = self.content_x()
        cols = self.GRID_COLS

        by_player = {}
        for r in rows:  # soonest to drop first
            by_player.setdefault(r["target"], []).append(r)
        keep = (set(by_player) | set(self.slots if present is None else present)) - {None}
        by_slot = {}
        for name, hots in by_player.items():
            idx = self._slot_for(name, keep)
            if idx >= 0:
                by_slot[idx] = hots
        # Grid footprint covers every slot being KEPT for someone (even with
        # nothing active right now), not just the ones with data this tick --
        # a player's position must stay put while they have no HoT, not
        # collapse and reappear somewhere else next time they do.
        slot_count = max((i + 1 for i, name in enumerate(self.slots[:self._capacity()])
                          if name in keep), default=0)
        if self._selected_slot is not None and self._selected_slot >= slot_count:
            self._selected_slot = None
        grid_rows = max(1, -(-slot_count // cols))

        self._lines = max([self._lines] + [len(hots) for hots in by_slot.values()])
        row_room = (self._content_height() + self.CELL_GAP) // grid_rows - self.CELL_GAP
        lines = max(1, min(self._lines, 1 + (row_room - self.CELL_H) // self.LINE_H))
        cell_h = self.CELL_H + (lines - 1) * self.LINE_H

        content_h = grid_rows * cell_h + (grid_rows - 1) * self.CELL_GAP
        h = PAD_TOP + HEADER_H + content_h + PAD_BOTTOM

        if self.locked:
            self.canvas.create_rectangle(0, 0, self.width, h, fill=PANEL, outline=LOCK_EDGE, width=2)
        else:
            self.canvas.create_rectangle(0, 0, self.width, h, fill=PANEL, outline="")
        self.canvas.create_line(cx, PAD_TOP + HEADER_H - 6, self.width - PAD_X,
                                PAD_TOP + HEADER_H - 6, fill=DIVIDER)

        head = "\U0001F512 HoTs expiring" if self.locked else "HoTs expiring"
        self._text(cx, PAD_TOP + 12, head, fill=TEXT, font=FONT_TITLE)

        y0 = PAD_TOP + HEADER_H
        if not slot_count:
            self._text(cx, y0 + 12, "all covered", fill=TEXT_DIM, font=FONT_SMALL)
            return

        cell_w = (self.width - PAD_X - cx - (cols - 1) * self.CELL_GAP) / cols
        for idx in range(slot_count):
            col, row_i = idx % cols, idx // cols
            x0 = cx + col * (cell_w + self.CELL_GAP)
            y = y0 + row_i * (cell_h + self.CELL_GAP)
            self._cell_rects.append((idx, x0, y, x0 + cell_w, y + cell_h))

            hots = by_slot.get(idx)
            if hots:
                # The cell takes the colour of the first one that needs you.
                colours = [self._colour(r) for r in hots]
                colour = next((k for k in colours if k != "#3aa876"), colours[0])
                self._rounded_rect(x0, y, x0 + cell_w, y + cell_h, 8,
                                   fill=colour, outline="", stipple="gray25")
                hidden = len(hots) - lines
                more = f"+{hidden}" if hidden > 0 else ""
                name_room = cell_w - 12 - (18 if more else 0)
                self._text(x0 + 6, y + 12,
                           self._truncate_to_width(hots[0]["target"], name_room, font=FONT_SMALL),
                           font=FONT_SMALL)
                if more:
                    self._text(x0 + cell_w - 6, y + 12, more, fill=TEXT_DIM, anchor="e", font=FONT_SMALL)
                # If they don't all fit, the soonest to drop win; what is
                # shown keeps one order, so lines don't swap places.
                shown = sorted(hots[:lines], key=lambda r: (-r["duration"], r["effect"]))
                for n, r in enumerate(shown):
                    line_y = y + 28 + n * self.LINE_H
                    self._text(x0 + 6, line_y, self._tag(r["effect"]), fill=TEXT_DIM, font=FONT_SMALL)
                    self._text(x0 + cell_w - 6, line_y, f"{r['remaining']:.1f}s",
                               fill=self._colour(r), anchor="e", font=FONT_VALUE)
            if idx == self._selected_slot:
                # Selection highlight draws regardless of whether the slot
                # currently has data -- you can select an empty reserved
                # slot as the swap target too.
                self._rounded_rect(x0, y, x0 + cell_w, y + cell_h, 8,
                                   fill="", outline=self.SELECTED_EDGE, width=2)

    # ------------------------------------------------------- click-to-swap

    def _slot_at(self, x, y):
        for idx, x0, y0, x1, y1 in self._cell_rects:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return idx
        return None

    def _drag_start(self, e):
        super()._drag_start(e)
        self._click_origin = (e.x, e.y)

    def _drag_end(self, e=None):
        super()._drag_end(e)
        if self.locked or self._click_origin is None or e is None:
            self._click_origin = None
            return
        ox, oy = self._click_origin
        self._click_origin = None
        if abs(e.x - ox) > self.CLICK_SLOP or abs(e.y - oy) > self.CLICK_SLOP:
            return  # a real drag -- already handled by the base class's move
        slot = self._slot_at(e.x, e.y)
        if slot is None:
            return
        if self._selected_slot is None:
            self._selected_slot = slot
        elif self._selected_slot == slot:
            self._selected_slot = None  # clicked the same cell again -- deselect
        else:
            a, b = self._selected_slot, slot
            self.slots[a], self.slots[b] = self.slots[b], self.slots[a]
            self._selected_slot = None
        self._redraw()
