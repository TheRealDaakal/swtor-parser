"""
Covers analysis/log_view.py -- the searchable, paged raw-event view of a
pull: kind classification, multi-word search, kind filter, paging, time
offsets, and the clamped limit.
"""
from analysis.log_view import compute_log_page, event_kind, MAX_LIMIT
from conftest import log_line
from log_parser import parse_line


def _ev(*lines):
    return [parse_line(l, line_number=i) for i, l in enumerate(lines, 1)]


HIT = log_line("00:00:01.000", "@Dps#1", target="Boss", ability="Smash {1}",
               effect_name="Damage {2}", amount="12345*")
HEAL = log_line("00:00:02.500", "@Healer#2", target="@Dps#1", ability="Kolto Probe {1}",
                effect_name="Heal {2}", amount="800")
CAST = log_line("00:00:03.000", "@Dps#1", ability="Smash {1}", effect_type="Event",
                effect_name="AbilityActivate {2}")
BUFF = log_line("00:00:04.000", "@Dps#1", target="@Dps#1", ability="Adrenal {1}",
                effect_name="Adrenal {2}")
DEATH = log_line("00:00:05.000", "Boss", target="@Dps#1", effect_type="Event", effect_name="Death {2}")
EVENTS = _ev(HIT, HEAL, CAST, BUFF, DEATH)


def test_kinds_are_classified():
    assert [event_kind(e) for e in EVENTS] == ["damage", "heal", "cast", "effect", "death"]


def test_rows_carry_time_since_the_pull_started_and_the_amount():
    page = compute_log_page(EVENTS)
    assert page["total"] == 5
    first, second = page["rows"][0], page["rows"][1]
    assert first["t"] == 0.0 and first["amount"] == 12345 and first["crit"] is True
    assert (first["source"], first["target"], first["ability"]) == ("Dps", "Boss", "Smash")
    assert second["t"] == 1.5 and second["amount"] == 800 and second["crit"] is False
    assert page["rows"][2]["amount"] is None        # a cast has no amount


def test_every_search_word_must_match_in_any_order_and_any_field():
    assert compute_log_page(EVENTS, q="smash boss")["total"] == 1          # ability + target
    assert compute_log_page(EVENTS, q="BOSS smash")["total"] == 1          # order and case free
    assert compute_log_page(EVENTS, q="smash")["total"] == 2               # the hit and the cast
    assert compute_log_page(EVENTS, q="smash healer")["total"] == 0        # nothing has both


def test_kind_filter_and_search_combine():
    assert [r["kind"] for r in compute_log_page(EVENTS, kind="heal")["rows"]] == ["heal"]
    assert compute_log_page(EVENTS, q="smash", kind="cast")["total"] == 1
    assert compute_log_page(EVENTS, kind="not-a-kind")["total"] == 5       # unknown kind = no filter


def test_paging_reports_the_full_match_count_but_returns_only_the_page():
    page = compute_log_page(EVENTS, offset=1, limit=2)
    assert page["total"] == 5 and len(page["rows"]) == 2
    assert [r["kind"] for r in page["rows"]] == ["heal", "cast"]
    assert compute_log_page(EVENTS, offset=4, limit=10)["rows"][0]["kind"] == "death"
    assert compute_log_page(EVENTS, offset=99)["rows"] == []


def test_limit_is_clamped_and_junk_offsets_are_safe():
    assert compute_log_page(EVENTS, limit=10**9)["limit"] == MAX_LIMIT
    assert compute_log_page(EVENTS, limit=0)["limit"] == 1
    assert compute_log_page(EVENTS, offset=-5)["offset"] == 0


def test_empty_input_is_a_clean_empty_page():
    assert compute_log_page([]) == {"total": 0, "offset": 0, "limit": 200, "rows": []}
