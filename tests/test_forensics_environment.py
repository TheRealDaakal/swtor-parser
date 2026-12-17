"""
Covers fall damage in the death recap. SWTOR logs it as the victim acting on
nobody ("[@Tank] [] [] [Event: FallingDamage] (27427.0)": source = victim,
empty target, empty ability), and analyze_deaths() only used to count damage
whose TARGET was the victim, so a fall never showed up in "what killed you".
"""
from analysis import forensics
from conftest import log_line


def _write(tmp_path, lines):
    path = tmp_path / "fall.txt"
    path.write_text("\n".join(lines) + "\n", encoding="cp1252")
    return str(path)


def _fall(ts, victim, amount):
    return log_line(ts, victim, effect_type="Event", effect_name="FallingDamage {2}",
                    amount=f"{amount}")


def _hit(ts, source, victim, amount):
    return log_line(ts, source, target=victim, ability="Smash {1}", effect_name="Damage {2}",
                    amount=str(amount))


def _death(ts, victim):
    return log_line(ts, "Boss", target=victim, effect_type="Event", effect_name="Death {2}")


def test_a_fall_that_kills_is_the_killing_blow(tmp_path):
    path = _write(tmp_path, [
        _hit("00:00:01.000", "Boss", "@Tank#1", 1000),
        _fall("00:00:05.000", "@Tank#1", 27000),
        _death("00:00:05.100", "@Tank#1"),
    ])
    report = forensics.analyze_deaths(path, 1, 3)[0]
    assert report["victim"] == "Tank"
    abilities = {a["ability"]: a for a in report["by_ability"]}
    assert abilities["Falling damage"]["total"] == 27000
    assert abilities["Falling damage"]["sources"] == ["Environment"]
    assert report["damage_in_window"] == 28000
    assert report["killing_blow"]["ability"] == "Falling damage"


def test_another_players_fall_is_not_counted_against_this_victim(tmp_path):
    path = _write(tmp_path, [
        _fall("00:00:03.000", "@Other#2", 50000),
        _hit("00:00:04.000", "Boss", "@Tank#1", 1000),
        _death("00:00:05.000", "@Tank#1"),
    ])
    report = forensics.analyze_deaths(path, 1, 3)[0]
    assert [a["ability"] for a in report["by_ability"]] == ["Smash"]
    assert report["damage_in_window"] == 1000


def test_a_normal_death_is_unchanged(tmp_path):
    path = _write(tmp_path, [
        _hit("00:00:04.000", "Boss", "@Tank#1", 5000),
        _death("00:00:05.000", "@Tank#1"),
    ])
    report = forensics.analyze_deaths(path, 1, 2)[0]
    assert report["killing_blow"]["ability"] == "Smash"
    assert report["by_source"][0]["source"] == "Boss"
