"""Milestones on days with characters but no time.

A GSM or ttsu day can come in with characters and no reading time. Milestones are
sliced by minutes, so such a day used to fall out of all of them: a title with
only days like that opened every milestone empty. They are split by characters.
"""
import pytest

T = "Book"


def add(db, name, start, end, unit="chars"):
    r = db.db_add_milestone(T, name, unit, start, end)
    assert r["ok"], r
    return r["id"]


def three_views(db, mid):
    """(list chars, page chars, split-chart chars) for one milestone."""
    listed = next(m for m in db.db_list_milestones(T) if m["id"] == mid)
    page   = db.db_get_milestone_detail(mid)
    chart  = sum(d["by_milestone"].get(str(mid), {}).get("chars", 0)
                 for d in db.db_get_title_detail(T)["daily"])
    return listed["total_chars"], page["total_chars"], round(chart)


def untimed(seed, *chars):
    for i, c in enumerate(chars):
        seed.session(seed.day(20 - i), chars=c, secs=0, source="ttsureader", title=T)


def test_a_title_with_no_time_fills_its_milestones(db, seed):
    untimed(seed, 9000, 8000, 7000)
    a, b = add(db, "One", 0, 12000), add(db, "Two", 12000, 24000)
    assert three_views(db, a) == (12000,) * 3
    assert three_views(db, b) == (12000,) * 3


def test_the_day_on_a_boundary_is_split_by_characters(db, seed):
    untimed(seed, 9000, 8000, 7000)
    a, b = add(db, "One", 0, 12000), add(db, "Two", 12000, None)
    assert [d["chars"] for d in db.db_get_milestone_detail(a)["daily"]] == [9000, 3000]
    assert [d["chars"] for d in db.db_get_milestone_detail(b)["daily"]] == [5000, 7000]


def test_one_day_covering_many_chapters_fills_each(db, seed):
    untimed(seed, 30000)
    ids = [add(db, f"Ch {i}", i * 10000, (i + 1) * 10000) for i in range(4)]
    assert [three_views(db, i) for i in ids] == [(10000,) * 3] * 3 + [(0,) * 3]


def test_no_time_means_no_time_and_no_speed(db, seed):
    untimed(seed, 9000)
    d = db.db_get_milestone_detail(add(db, "One", 0, 9000))
    assert (d["total_secs"], d["avg_speed"], d["session_count"]) == (0, 0, 1)


def test_no_time_days_among_timed_ones(db, seed):
    """Every character lands in exactly one milestone, and time stays put."""
    seed.session(seed.day(9), chars=6000, secs=3600, title=T)
    seed.session(seed.day(8), chars=4000, secs=0,    title=T)
    seed.session(seed.day(7), chars=6000, secs=3600, title=T)
    a, b = add(db, "One", 0, 8000), add(db, "Two", 8000, None)
    assert three_views(db, a) == (8000,) * 3
    assert three_views(db, b) == (8000,) * 3
    assert db.db_get_milestone_detail(a)["total_secs"] == pytest.approx(3600)
    assert db.db_get_milestone_detail(b)["total_secs"] == pytest.approx(3600)


def test_hours_milestones_take_the_no_time_day_once(db, seed):
    seed.session(seed.day(9), chars=6000, secs=3600, title=T)
    seed.session(seed.day(8), chars=4000, secs=0,    title=T)
    seed.session(seed.day(7), chars=6000, secs=3600, title=T)
    a, b = add(db, "One", 0, 1, "hours"), add(db, "Two", 1, None, "hours")
    got = [three_views(db, a), three_views(db, b)]
    assert all(len(set(v)) == 1 for v in got)
    assert sum(v[0] for v in got) == 16000


def test_reading_outside_every_milestone_stays_uncovered(db, seed):
    untimed(seed, 9000)
    add(db, "One", 0, 5000)
    day = db.db_get_title_detail(T)["daily"][0]["by_milestone"]
    assert day["_uncovered"]["chars"] == 4000


def test_overlap_on_no_time_days_is_refused(db, seed):
    untimed(seed, 9000, 8000)
    add(db, "One", 0, 12000)
    assert not db.db_add_milestone(T, "Two", "chars", 8000, 17000)["ok"]
    assert db.db_add_milestone(T, "Two", "chars", 12000, 17000)["ok"]


def test_timed_days_are_sliced_exactly_as_before(db, seed):
    seed.session(seed.day(9), chars=6000, secs=3600, title=T)
    seed.session(seed.day(8), chars=9000, secs=3600, title=T)
    a, b = add(db, "One", 0, 1.5, "hours"), add(db, "Two", 1.5, None, "hours")
    assert (three_views(db, a), three_views(db, b)) == ((10500,) * 3, (4500,) * 3)
    assert db.db_get_milestone_detail(a)["total_secs"] == pytest.approx(5400)
