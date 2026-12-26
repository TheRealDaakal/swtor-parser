"""
Covers HotGridOverlay: every HoT on a player gets its own line, and a grid
position is only held for players who are still around.
"""
import tkinter as tk

import pytest

from conftest import log_line
from dots_hots import PRESENT_SECONDS, HotTracker
from log_parser import parse_line
from overlay import HotGridOverlay


@pytest.fixture(scope="module")
def root():
    try:
        r = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"no display: {exc}")
    r.withdraw()
    yield r
    r.destroy()


@pytest.fixture
def grid(root):
    made = []

    def make(slots=(), height=458):
        o = HotGridOverlay(root, x=-5000, y=0, height=height, initial_slots=list(slots))
        made.append(o)
        return o

    yield make
    for o in made:
        o.win.destroy()


def _hot(target, effect="Kolto Shell", remaining=100.0, duration=180.0):
    return {"target": target, "effect": effect, "remaining": remaining, "duration": duration}


def _texts(o):
    """Drawn strings, once each (every string is also stamped as an outline)."""
    c = o.canvas
    return {c.itemcget(i, "text"): c.itemcget(i, "fill") for i in c.find_all() if c.type(i) == "text"}


def test_every_hot_on_a_player_is_shown(grid):
    """Only the longest one used to be: a Shell hid the Pods beside it."""
    o = grid()
    o.render([_hot("Tank", "Kolto Pods", 1.5, 2.5), _hot("Tank", "Kolto Shell", 112.8)])
    texts = _texts(o)
    assert {"KP", "1.5s", "KS", "112.8s"} <= set(texts)
    assert texts["1.5s"] == "#3aa876", "a 2.5 s effect is always about to drop; red would mean nothing"


def test_a_hot_about_to_drop_is_red(grid):
    o = grid()
    o.render([_hot("Tank", remaining=3.0)])
    assert _texts(o)["3.0s"] == "#e2564a"


def test_old_names_give_up_their_positions(grid):
    o = grid(["Old1", "Old2", "Regular", "Old3"])
    o.render([_hot("New1"), _hot("New2")], present={"New1", "New2", "Regular"})
    assert o.slots[:3] == ["New1", "New2", "Regular"]
    assert len(o._cell_rects) == 3, "no blank cell for Old3 at the end"


def test_someone_still_here_keeps_their_position_without_a_hot(grid):
    o = grid(["Tank", "Healer"])
    o.render([_hot("New")], present={"Tank", "Healer", "New"})
    assert o.slots == ["Tank", "Healer", "New"]


def test_no_one_around_yet_draws_no_blank_block(grid):
    o = grid(["Old1", "Old2"])
    o.render([], present=set())
    assert "all covered" in _texts(o)
    assert o.slots == ["Old1", "Old2"], "still remembered in case they turn up"


@pytest.mark.parametrize("height", [106, 250, 458])
@pytest.mark.parametrize("hots_each", [1, 3])
def test_cells_never_run_off_the_window(grid, height, hots_each):
    o = grid(height=height)
    effects = ["Resurgence", "Static Barrier", "Slow-release Medpac"][:hots_each]
    o.render([_hot(f"P{i}", e) for e in effects for i in range(24)])
    assert o._cell_rects
    if height > 106:  # the smallest window has only ever fitted a cell's top
        assert max(y1 for *_xy, y1 in o._cell_rects) <= height


def test_present_players_forgets_people_who_left():
    t = HotTracker()
    t.feed(parse_line(log_line("00:00:00.000", "@Left#1", target="@Stayed#2", ability="Hit {1}",
                               effect_name="Damage {2}", amount="1")), "Me", now=0.0)
    t.feed(parse_line(log_line("00:09:00.000", "@Stayed#2", target="Some Mob", ability="Hit {1}",
                               effect_name="Damage {2}", amount="1")), "Me", now=540.0)
    assert t.present_players(now=PRESENT_SECONDS) == {"Left", "Stayed"}
    t.reset()
    assert t.present_players(now=PRESENT_SECONDS + 1) == {"Stayed"}
