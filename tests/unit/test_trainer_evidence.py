"""Every rule of the trainer says what it rests on, and says which part is nobody's but
ours (docs/TRAINER.md). And the exercises it chooses from are a list that holds
together."""

from collections import Counter
from datetime import date

from core.trainer import conditioning, log, moves, plan, progression, schedule
from core.trainer.evidence import READ_ON, RULES, SOURCES, ReadAs, rule
from core.trainer.exercises import BY_ID, GYM, LIBRARY, MAIN, Muscle, Pattern, available, choices
from core.trainer.models import Area, Equipment

# The days on which sources were read. One read later, or read again for something
# more, is dated when it was last read.
READ_DAYS = {READ_ON, date(2026, 12, 26), date(2026, 12, 27), date(2027, 1, 1)}


def test_every_rule_names_sources_that_are_here_or_says_it_is_ours() -> None:
    assert RULES
    for name, one in RULES.items():
        assert one.does.strip(), name
        assert set(one.sources) <= set(SOURCES), name
        # A rule rests on something: a source, or our own choice said in words.
        assert one.sources or one.ours.strip(), name
    assert rule("volume") is RULES["volume"]


def test_no_source_is_listed_that_no_rule_uses() -> None:
    used = {source for one in RULES.values() for source in one.sources}
    assert used == set(SOURCES)


def test_every_source_says_where_it_was_read_and_how_much_of_it() -> None:
    for name, source in SOURCES.items():
        assert source.url.startswith("https://"), name
        assert " " not in source.url, name
        assert source.citation.strip().endswith((".", ")")) or "doi.org" in source.citation, name
        assert source.says.strip(), name
        assert source.read_on in READ_DAYS, name
        assert isinstance(source.read_as, ReadAs), name
    # What was read as somebody else's account of a publication is marked as that.
    summaries = {name for name, source in SOURCES.items() if source.read_as is ReadAs.SUMMARY}
    assert summaries == {"acsm_2026", "garber_2011", "ingram_2025"}


def test_the_code_applies_every_rule_and_no_rule_that_is_not_written_down() -> None:
    applied = [
        *plan.USES,
        *progression.USES,
        *schedule.USES,
        *log.USES,
        *conditioning.USES,
        *moves.USES,
    ]
    assert set(applied) == set(RULES)
    assert Counter(applied).most_common(1)[0][1] == 1


def test_the_weakest_ground_is_said_in_the_rule_itself() -> None:
    # Agility is the rule with the least under it, and it says so.
    assert "not known" in RULES["agility"].ours
    # A rule whose every figure is a source's has nothing of ours to declare.
    for name in (
        "rest",
        "cardio_target",
        "longest_run",
        "full_range",
        "fits_the_person",
        "aerobic_effort",
    ):
        assert RULES[name].ours == ""
        assert RULES[name].sources
    # How a session is divided is nobody's but ours, and the rule says that and no more.
    assert RULES["session_share"].sources == ()
    assert RULES["session_share"].ours.startswith("All of it.")
    # The source of how hard was read again for it, in full.
    assert SOURCES["who_2020"].read_on == date(2026, 12, 27)
    assert SOURCES["who_2020"].read_as is ReadAs.FULL_TEXT
    assert "5 or 6" in SOURCES["who_2020"].says


def test_what_aerobic_work_may_take_from_the_lifting_is_said_with_every_source_read_on_it() -> None:
    """Some of the sources found nothing and some found a little. The rule names them all
    and says that they do not agree, and the two that put aerobic work on days of its own
    say for whom it was found to matter."""
    both = RULES["concurrent"]
    assert set(both.sources) == {"schumann_2022", "petre_2021", "huiberts_2024", "lundberg_2022"}
    assert "do not agree" in both.ours
    apart = RULES["aerobic_days"]
    assert {"petre_2021", "schumann_2022"} < set(apart.sources)
    assert "for the rest it made no difference" in apart.ours
    # Nothing says that a day of rest or its number comes from a source.
    assert "the day of rest" in apart.ours
    assert "trained people" in SOURCES["petre_2021"].says


def test_the_library_holds_together() -> None:
    assert len(BY_ID) == len(LIBRARY) >= 50
    assert len({one.name for one in LIBRARY}) == len(LIBRARY)
    for one in LIBRARY:
        assert one.direct, one.id
        assert not set(one.direct) & set(one.indirect), one.id
        assert one.cue.strip(), one.id
        assert Equipment.GYM not in one.needs, one.id
        assert Equipment.BODYWEIGHT not in one.needs, one.id
        assert one.main == (one.pattern in MAIN), one.id
        assert one.small != one.main, one.id
    assert [one.id for one in LIBRARY if one.hold] == ["side_plank", "plank", "suitcase_carry"]
    # Every exercise that is held still is trunk work held against a load.
    assert {one.pattern for one in LIBRARY if one.hold} == {Pattern.BRACE}
    # Every muscle group is trained directly by something.
    assert {muscle for one in LIBRARY for muscle in one.direct} == set(Muscle)


def test_a_full_gym_has_every_movement_and_other_exercises_for_other_days() -> None:
    assert available([Equipment.GYM]) == GYM
    assert available([Equipment.GYM, Equipment.BODYWEIGHT]) == GYM
    assert available([]) == frozenset()
    for pattern in Pattern:
        assert choices(pattern, [Equipment.GYM], []), pattern
    for pattern in MAIN:
        assert len(choices(pattern, [Equipment.GYM], [])) >= 3, pattern


def test_only_what_he_has_and_nothing_that_loads_what_hurts() -> None:
    home = [Equipment.DUMBBELLS, Equipment.BENCH]
    for pattern in Pattern:
        for one in choices(pattern, home, []):
            assert one.needs <= {Equipment.DUMBBELLS, Equipment.BENCH}, one.id
    assert [one.id for one in choices(Pattern.SQUAT, home, [])] == [
        "goblet_squat",
        "bodyweight_squat",
    ]
    assert choices(Pattern.PULL_VERTICAL, home, []) == ()
    # With nothing at all there is still something for the legs, the chest and the trunk.
    # With nothing but his body the trunk can still be trained both ways.
    assert [one.id for one in choices(Pattern.CORE, [], [])] == ["reverse_crunch"]
    assert [one.id for one in choices(Pattern.BRACE, [], [])] == ["side_plank", "plank", "dead_bug"]
    assert choices(Pattern.SQUAT, [Equipment.GYM], [Area.KNEE]) == ()
    sore_shoulder = choices(Pattern.PUSH_HORIZONTAL, [Equipment.GYM], [Area.SHOULDER])
    assert sore_shoulder == ()
    spared = choices(Pattern.PULL_HORIZONTAL, [Equipment.GYM], [Area.LOWER_BACK])
    assert "barbell_row" not in [one.id for one in spared]
    assert spared
