"""
Covers analysis/burndown.py -- boss HP against time for one pull: which
entity counts as "the boss", per-second sampling, collapsing of repeated
values, and the empty cases (a pull with no big-HP enemy gives no curve).
"""
from analysis.burndown import MIN_BOSS_HP, compute_burndown, primary_entity
from conftest import log_line
from log_parser import parse_line


def _ts(sec):
    return f"00:{int(sec // 60):02d}:{sec % 60:06.3f}"


def _hit(sec, target, hp, hp_max, source="@Dps#1", target_hp=None):
    return log_line(_ts(sec), source, target=target, ability="Smash {1}", effect_name="Damage {2}",
                    amount="1000", target_hp=target_hp or f"{hp}/{hp_max}")


def _events(*lines):
    return [parse_line(l, line_number=i) for i, l in enumerate(lines, 1)]


def test_the_boss_is_the_biggest_non_player_hp_pool_not_an_add():
    ev = _events(_hit(1, "Add", 900_000, 2_000_000), _hit(2, "Boss", 9_000_000, 10_000_000))
    assert primary_entity(ev) == "Boss"


def test_players_and_small_enemies_are_never_the_boss():
    ev = _events(_hit(1, "@Tank#2", 400_000, 450_000), _hit(2, "Trash", 500_000, 600_000))
    assert primary_entity(ev) is None
    assert compute_burndown(ev) == {"entity": None, "duration": 0.0, "end": 0.0, "series": [],
                                    "lowest_pct": None}


def test_series_is_hp_percent_by_second_since_the_pull_started():
    ev = _events(
        _hit(0, "Boss", 10_000_000, 10_000_000),
        _hit(5, "Boss", 8_000_000, 10_000_000),
        _hit(10, "Boss", 5_000_000, 10_000_000),
    )
    out = compute_burndown(ev)
    assert out["entity"] == "Boss"
    assert out["series"] == [[0, 100.0], [5, 80.0], [10, 50.0]]
    assert out["duration"] == 10.0
    assert out["lowest_pct"] == 50.0


def test_several_hits_in_one_second_keep_the_last_value_and_repeats_collapse():
    ev = _events(
        _hit(0.0, "Boss", 10_000_000, 10_000_000),
        _hit(0.9, "Boss", 9_500_000, 10_000_000),      # same second: this value wins
        _hit(2.0, "Boss", 9_500_000, 10_000_000),      # unchanged: collapsed
        _hit(3.0, "Boss", 9_000_000, 10_000_000),
    )
    assert compute_burndown(ev)["series"] == [[0, 95.0], [3, 90.0]]


def test_pinning_an_entity_follows_that_enemy_even_if_it_is_not_the_biggest_here():
    ev = _events(_hit(1, "Boss", 9_000_000, 10_000_000), _hit(2, "Other Boss", 4_000_000, 5_000_000))
    out = compute_burndown(ev, entity="Other Boss")
    assert out["entity"] == "Other Boss" and out["lowest_pct"] == 80.0


def test_a_pull_that_never_touches_the_pinned_entity_has_an_empty_series():
    ev = _events(_hit(1, "Boss", 9_000_000, 10_000_000))
    assert compute_burndown(ev, entity="Someone Else")["series"] == []


def test_min_boss_hp_is_a_real_floor():
    assert MIN_BOSS_HP >= 500_000


def test_a_wipe_is_cut_at_its_lowest_point_so_the_boss_reset_isnt_drawn_as_a_spike():
    ev = _events(
        _hit(0, "Boss", 10_000_000, 10_000_000),
        _hit(8, "Boss", 3_000_000, 10_000_000),         # the raid dies around here
        _hit(12, "Boss", 10_000_000, 10_000_000),       # boss resets to full
    )
    out = compute_burndown(ev)
    assert out["series"] == [[0, 100.0], [8, 30.0]]
    assert out["lowest_pct"] == 30.0
    assert out["end"] == 12.0          # it sat at 30% until the reset, then the curve stops


def test_a_kill_ends_at_the_moment_the_boss_hits_zero_not_the_end_of_the_range():
    ev = _events(
        _hit(0, "Boss", 10_000_000, 10_000_000),
        _hit(6, "Boss", 0, 10_000_000),
        _hit(30, "@Dps#1", 1, 450_000),                 # long tail of post-fight lines
    )
    out = compute_burndown(ev)
    assert out["lowest_pct"] == 0.0 and out["end"] == 6.0 and out["duration"] == 30.0


def test_a_pull_that_just_ends_mid_fight_runs_to_its_last_line():
    ev = _events(_hit(0, "Boss", 10_000_000, 10_000_000), _hit(10, "Boss", 5_000_000, 10_000_000))
    assert compute_burndown(ev)["end"] == 10.0
