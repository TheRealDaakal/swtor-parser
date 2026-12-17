"""
Covers the Burst DPS / APM / Threat / Times Interrupted floating frames.
The numbers themselves come from PlayerStats (tested in test_stats.py);
this checks gui.player_metric_rows() -- the helper OverlayManager's refresh
tick hands to BarOverlay.render() -- ranks and filters them correctly, and
that each kind is registered in the picker.
"""
import overlay as ov
from gui import player_metric_rows
from log_parser import parse_line
from stats import Encounter
from conftest import log_line


def _enc(lines_with_times):
    enc = Encounter()
    for i, (t, line) in enumerate(lines_with_times, 1):
        enc.apply(parse_line(line, line_number=i), at_time=float(t))
    return enc


def _hit(ts, source, amount):
    return log_line(ts, source, target="Boss", ability="Smash {1}",
                    effect_name="Damage {2}", amount=amount)


def _cast(ts, source):
    return log_line(ts, source, ability="Smash {1}", effect_type="Event",
                    effect_name="AbilityActivate {2}")


def _threat(ts, source, delta):
    # ModifyThreat carries its value as a trailing "<N>", not "(N)".
    return log_line(ts, source, target="Boss", ability="Taunt {1}", effect_type="Event",
                    effect_name="ModifyThreat {2}") + f" <{delta}>"


def _interrupted(ts, source):
    return log_line(ts, source, ability="Cast {1}", effect_type="Event",
                    effect_name="AbilityInterrupt {2}")


def test_all_four_kinds_are_registered_in_the_picker():
    keys = {k for k, _label, _group in ov.AVAILABLE_OVERLAYS}
    assert {"burst_dps", "apm", "threat", "interrupted"} <= keys


def test_burst_dps_ranks_best_window_not_total_and_drops_zero_rows():
    # Spiker lands 30k inside one second; Steady lands 40k total but 15s
    # apart, so no single 10s window ever holds both hits.
    enc = _enc([
        (0, _hit("00:00:00.000", "@Spiker#1", "30000")),
        (5, _hit("00:00:05.000", "@Steady#2", "20000")),
        (20, _hit("00:00:20.000", "@Steady#2", "20000")),
        (20, _cast("00:00:20.000", "@Idle#3")),
    ])
    rows = player_metric_rows("burst_dps", enc, 20.0)
    assert [name for name, _v in rows] == ["Spiker", "Steady"]
    assert rows[0][1] > rows[1][1]


def test_apm_is_casts_per_minute_over_the_pull_duration():
    enc = _enc([(0, _cast("00:00:00.000", "@Fast#1")) for _ in range(1)] +
               [(i, _cast(f"00:00:{i:02d}.000", "@Fast#1")) for i in range(1, 30)] +
               [(5, _cast("00:00:05.000", "@Slow#2"))])
    rows = dict(player_metric_rows("apm", enc, 60.0))
    assert rows["Fast"] == 30.0
    assert rows["Slow"] == 1.0


def test_threat_keeps_negative_totals_out_of_the_zero_filter_but_ranks_them_last():
    enc = _enc([
        (0, _threat("00:00:00.000", "@Tank#1", "5000")),
        (1, _threat("00:00:01.000", "@Dumper#2", "-2000")),
    ])
    rows = player_metric_rows("threat", enc, 10.0)
    assert rows == [("Tank", 5000.0), ("Dumper", -2000.0)]


def test_interrupted_counts_per_player_and_skips_npcs():
    enc = _enc([
        (0, _interrupted("00:00:00.000", "@Caster#1")),
        (1, _interrupted("00:00:01.000", "@Caster#1")),
        (2, _interrupted("00:00:02.000", "Some Mob")),
    ])
    assert player_metric_rows("interrupted", enc, 10.0) == [("Caster", 2.0)]


def test_empty_encounter_yields_no_rows():
    for kind in ("burst_dps", "apm", "threat", "interrupted"):
        assert player_metric_rows(kind, Encounter(), 0.0) == []
