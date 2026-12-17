"""
Covers gui.pin_local_player(): a meter frame only fits its top few rows, so
the viewer's own row has to be pulled back on screen when they're ranked
past that -- tagged with their real rank, replacing the last visible row.
"""
from gui import pin_local_player

ROWS = [(f"P{i}", 1000.0 - i) for i in range(1, 13)]          # P1 (best) .. P12


def test_fewer_rows_than_slots_is_left_alone():
    assert pin_local_player(ROWS[:4], "P4", 6) == ROWS[:4]


def test_you_already_in_the_visible_rows_changes_nothing():
    assert pin_local_player(ROWS, "P3", 5) == ROWS


def test_you_ranked_past_the_visible_rows_replace_the_last_one_with_your_true_rank():
    out = pin_local_player(ROWS, "P11", 5)
    assert [r[0] for r in out] == ["P1", "P2", "P3", "P4", "#11 P11"]
    assert out[-1][1] == ROWS[10][1]            # your own value, not the row you replaced


def test_extra_tuple_items_such_as_crit_pct_survive():
    rows = [(f"P{i}", 100.0 - i, 25.0) for i in range(1, 9)]
    assert pin_local_player(rows, "P8", 3)[-1] == ("#8 P8", 92.0, 25.0)


def test_unknown_or_missing_local_player_changes_nothing():
    assert pin_local_player(ROWS, None, 5) == ROWS
    assert pin_local_player(ROWS, "Nobody", 5) == ROWS     # not in this pull at all


def test_a_one_row_frame_shows_just_you():
    assert pin_local_player(ROWS, "P9", 1) == [("#9 P9", ROWS[8][1])]
