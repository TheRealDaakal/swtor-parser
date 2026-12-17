"""
Covers analysis/effects.py -- per-entity buff/debuff uptime computed from an
encounter's events. Driven through compute_effect_uptime() with real parsed
log lines (no file), so the line-shape assumptions (holder = target on both
ApplyEffect and RemoveEffect) stay pinned to log_line()'s real format.
"""
from analysis.effects import compute_effect_uptime
from log_parser import parse_line
from conftest import log_line


def _ts(sec):
    return f"00:{int(sec // 60):02d}:{sec % 60:06.3f}"


def _apply(sec, holder, effect, source=None):
    return log_line(_ts(sec), source or holder, target=holder,
                    ability=f"{effect} {{1}}", effect_name=f"{effect} {{2}}")


def _remove(sec, holder, effect):
    return log_line(_ts(sec), holder, target=holder, ability=f"{effect} {{1}}",
                    effect_type="RemoveEffect", effect_name=f"{effect} {{2}}")


def _death(sec, victim):
    return log_line(_ts(sec), "Some Mob", target=victim, effect_type="Event",
                    effect_name="Death {2}")


def _tick(sec, source="@Pad#9"):
    """A filler event so the encounter spans a known length."""
    return log_line(_ts(sec), source, ability="Idle {1}", effect_type="Event",
                    effect_name="TargetSet {2}")


def _run(*lines):
    events = [parse_line(line, line_number=i) for i, line in enumerate(lines, 1)]
    return compute_effect_uptime(events)


def _effect(result, target, effect):
    t = next(t for t in result["targets"] if t["name"] == target)
    return next(e for e in t["effects"] if e["name"] == effect)


def test_apply_then_remove_gives_the_exact_interval():
    r = _run(_tick(0), _apply(10, "@Tank#1", "Shield"), _remove(30, "@Tank#1", "Shield"),
             _tick(100))
    e = _effect(r, "Tank", "Shield")
    assert e["applications"] == 1
    assert e["uptime_seconds"] == 20.0
    assert e["uptime_pct"] == 20.0          # 20s of a 100s pull
    assert e["longest_seconds"] == 20.0
    assert r["duration"] == 100.0


def test_a_refresh_counts_as_an_application_without_restarting_the_interval():
    r = _run(_tick(0), _apply(10, "@Tank#1", "Shield"), _apply(20, "@Tank#1", "Shield"),
             _remove(40, "@Tank#1", "Shield"), _tick(50))
    e = _effect(r, "Tank", "Shield")
    assert e["applications"] == 2
    assert e["uptime_seconds"] == 30.0      # one 10->40 stretch, not 10+20 or 20+30


def test_reapplying_after_a_remove_adds_a_second_interval():
    r = _run(_tick(0), _apply(0, "@Tank#1", "Shield"), _remove(10, "@Tank#1", "Shield"),
             _apply(30, "@Tank#1", "Shield"), _remove(35, "@Tank#1", "Shield"))
    e = _effect(r, "Tank", "Shield")
    assert e["applications"] == 2
    assert e["uptime_seconds"] == 15.0
    assert e["longest_seconds"] == 10.0


def test_an_effect_still_up_at_the_end_is_closed_at_the_last_event():
    r = _run(_tick(0), _apply(40, "@Tank#1", "Shield"), _tick(100))
    assert _effect(r, "Tank", "Shield")["uptime_seconds"] == 60.0


def test_a_death_closes_that_entitys_open_effects_but_not_anyone_elses():
    r = _run(_tick(0), _apply(0, "@Tank#1", "Shield"), _apply(0, "@Heal#2", "Shield"),
             _death(20, "@Tank#1"), _tick(100))
    assert _effect(r, "Tank", "Shield")["uptime_seconds"] == 20.0
    assert _effect(r, "Heal", "Shield")["uptime_seconds"] == 100.0


def test_a_remove_with_no_apply_in_range_credits_the_time_since_the_start():
    """It must have been up from the start of the range to be removed at all.
    Not counted as an application -- it wasn't applied here."""
    r = _run(_tick(0), _remove(25, "@Tank#1", "Pre-pull Buff"), _tick(100))
    e = _effect(r, "Tank", "Pre-pull Buff")
    assert e["applications"] == 0
    assert e["uptime_seconds"] == 25.0


def test_a_second_stray_remove_does_not_credit_time_again():
    r = _run(_tick(0), _remove(25, "@Tank#1", "Buff"), _remove(60, "@Tank#1", "Buff"),
             _tick(100))
    assert _effect(r, "Tank", "Buff")["uptime_seconds"] == 25.0


def test_damage_and_heal_lines_are_not_treated_as_effects():
    dmg = log_line(_ts(5), "@Dps#1", target="Boss", ability="Smash {1}",
                   effect_name="Damage {2}", amount="1000")
    heal = log_line(_ts(6), "@Healer#2", target="@Tank#1", ability="Probe {1}",
                    effect_name="Heal {2}", amount="500")
    r = _run(_tick(0), dmg, heal, _tick(10))
    assert r["targets"] == []   # nothing but a damage hit and a heal tick -> no effect rows at all


def test_effect_applied_by_someone_else_is_credited_to_the_holder():
    r = _run(_tick(0), _apply(10, "Boss", "Sundered", source="@Tank#1"),
             _remove(50, "Boss", "Sundered"), _tick(100))
    tgt = next(t for t in r["targets"] if t["name"] == "Boss")
    assert tgt["is_player"] is False
    assert _effect(r, "Boss", "Sundered")["uptime_seconds"] == 40.0


def test_players_all_kept_and_npcs_trimmed_to_the_busiest():
    lines = [_tick(0)]
    for i in range(30):
        lines.append(_apply(1, f"Mob{i}", "Debuff"))
        for _ in range(i):
            lines.append(_apply(2, f"Mob{i}", "Debuff"))
    lines += [_apply(1, "@A#1", "Buff"), _tick(10)]
    events = [parse_line(l, line_number=i) for i, l in enumerate(lines, 1)]
    r = compute_effect_uptime(events, max_npc_targets=5)
    npcs = [t for t in r["targets"] if not t["is_player"]]
    assert [t["name"] for t in npcs] == ["Mob29", "Mob28", "Mob27", "Mob26", "Mob25"]
    assert any(t["name"] == "A" and t["is_player"] for t in r["targets"])
    assert r["npc_targets_total"] == 30


def test_effects_are_sorted_by_uptime_longest_first():
    r = _run(_tick(0), _apply(0, "@Tank#1", "Short"), _remove(5, "@Tank#1", "Short"),
             _apply(0, "@Tank#1", "Long"), _remove(50, "@Tank#1", "Long"), _tick(60))
    tank = next(t for t in r["targets"] if t["name"] == "Tank")
    assert [e["name"] for e in tank["effects"]] == ["Long", "Short"]


def test_empty_input_is_a_clean_empty_result():
    r = compute_effect_uptime([])
    assert r == {"duration": 0.0, "targets": [], "npc_targets_total": 0}


def _dmg(sec, source, amount):
    return log_line(_ts(sec), source, target="Dummy", ability="Smash {1}",
                    effect_name="Damage {2}", amount=str(amount))


def _damage_every_second(source, start, stop, amount):
    return [_dmg(s, source, amount) for s in range(start, stop)]


def test_dps_with_and_without_an_effect_compares_the_same_players_damage():
    # 100s pull. The buff is up 20s..40s (1000 dmg/s then, 100 dmg/s otherwise).
    lines = [_tick(0), _apply(20, "@Dps#1", "Recklessness"), _remove(40, "@Dps#1", "Recklessness"),
             *_damage_every_second("@Dps#1", 0, 20, 100),
             *_damage_every_second("@Dps#1", 20, 40, 1000),
             *_damage_every_second("@Dps#1", 40, 100, 100), _tick(100)]
    lines.sort(key=lambda l: l[1:13])                 # events must be in log order
    r = _run(*lines)
    e = _effect(r, "Dps", "Recklessness")
    assert e["uptime_seconds"] == 20.0
    assert e["dps_with"] == 1000
    assert 99 <= e["dps_without"] <= 102          # ~100, over the 79 s the player was hitting without it


def test_dps_comparison_is_withheld_when_either_side_is_too_short_to_mean_anything():
    lines = [_tick(0), _apply(10, "@Dps#1", "Blink"), _remove(12, "@Dps#1", "Blink"),   # 2s up
             *_damage_every_second("@Dps#1", 0, 60, 100), _tick(60)]
    lines.sort(key=lambda l: l[1:13])
    e = _effect(_run(*lines), "Dps", "Blink")
    assert e["dps_with"] is None and e["dps_without"] is None


def test_dps_comparison_needs_the_player_to_have_dealt_damage_and_isnt_given_for_enemies():
    r = _run(_tick(0), _apply(0, "@Healer#2", "Buff"), _remove(30, "@Healer#2", "Buff"),
             _apply(0, "Boss", "Debuff", source="@Dps#1"), _remove(30, "Boss", "Debuff"), _tick(60))
    assert _effect(r, "Healer", "Buff")["dps_with"] is None        # dealt no damage at all
    assert _effect(r, "Boss", "Debuff")["dps_with"] is None        # an enemy's debuff


def test_two_separate_stretches_of_the_same_effect_both_count_toward_dps_with():
    lines = [_tick(0),
             _apply(0, "@Dps#1", "Burst"), _remove(10, "@Dps#1", "Burst"),
             _apply(50, "@Dps#1", "Burst"), _remove(60, "@Dps#1", "Burst"),
             *_damage_every_second("@Dps#1", 0, 10, 500), *_damage_every_second("@Dps#1", 10, 50, 100),
             *_damage_every_second("@Dps#1", 50, 60, 500), *_damage_every_second("@Dps#1", 60, 100, 100),
             _tick(100)]
    lines.sort(key=lambda l: l[1:13])
    e = _effect(_run(*lines), "Dps", "Burst")
    assert e["uptime_seconds"] == 20.0 and e["dps_with"] == 500 and 99 <= e["dps_without"] <= 102


def test_time_before_and_after_the_players_own_damage_isnt_counted_as_the_effect_being_down():
    """Idle time (pre-pull, post-pull, dead) used to inflate every "without"
    window. The player only hit between 30 and 60 and the effect covered half
    of that; damage per second was identical either way, so the two numbers
    match to within a hit -- not 100 vs ~18."""
    lines = [_tick(0), _apply(30, "@Dps#1", "Cooldown"), _remove(45, "@Dps#1", "Cooldown"),
             *_damage_every_second("@Dps#1", 30, 61, 100), _tick(100)]
    lines.sort(key=lambda l: l[1:13])
    e = _effect(_run(*lines), "Dps", "Cooldown")
    assert e["dps_with"] == 100
    assert 95 <= e["dps_without"] <= 110     # ~100 (one extra hit at the window's end), nowhere near ~18


def test_an_effect_up_for_nearly_the_whole_damage_window_gets_no_comparison():
    lines = [_tick(0), _apply(0, "@Dps#1", "Always On"), _remove(95, "@Dps#1", "Always On"),
             *_damage_every_second("@Dps#1", 0, 100, 100), _tick(100)]
    lines.sort(key=lambda l: l[1:13])
    e = _effect(_run(*lines), "Dps", "Always On")
    assert e["uptime_pct"] == 95.0 and e["dps_with"] is None and e["dps_without"] is None


def test_a_side_with_too_few_hits_gets_no_number():
    # Up 20s..40s with plenty of hits inside, but only 3 hits anywhere else.
    lines = [_tick(0), _apply(20, "@Dps#1", "Proc"), _remove(40, "@Dps#1", "Proc"),
             _dmg(1, "@Dps#1", 500), _dmg(2, "@Dps#1", 500), _dmg(80, "@Dps#1", 500),
             *_damage_every_second("@Dps#1", 20, 40, 1000), _tick(100)]
    lines.sort(key=lambda l: l[1:13])
    e = _effect(_run(*lines), "Dps", "Proc")
    assert e["dps_with"] is None and e["dps_without"] is None
