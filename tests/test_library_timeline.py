"""get_library_timeline — the week-by-week rows behind the Lifetime timeline.

It sits on _title_daily like the streams chart beside it, so what's pinned here
is the timeline's own part: which titles get a row, where a row starts and ends
(a rollover must not stretch it), and that its cells add back up to the title.
"""
from datetime import date, timedelta

H = 3600.0


def _monday(iso):
    d = date.fromisoformat(iso)
    return (d - timedelta(days=d.weekday())).isoformat()


def _rows(db):
    return {r["key"]: r for r in db.get_library_timeline()["rows"]}


def test_nothing_read(seed, db):
    assert db.get_library_timeline() == {"start": None, "weeks": 0, "rows": []}


def test_axis_runs_from_the_first_week_to_this_one(seed, db):
    seed.gsm(seed.day(30), chars=1_000, secs=H)
    t = db.get_library_timeline()
    assert t["start"] == _monday(seed.day(30))
    last = date.fromisoformat(t["start"]) + timedelta(weeks=t["weeks"] - 1)
    assert last.isoformat() == _monday(seed.day(0)), "a title you stopped reading still shows the time since"


def test_cells_are_weeks_with_reading_and_add_up(seed, db):
    for n in (0, 1, 2, 28, 29, 70):
        seed.gsm(seed.day(n), chars=1_000 + n, secs=600 + n)
    t = db.get_library_timeline()
    r = t["rows"][0]
    assert (r["first"], r["last"], r["days"]) == (seed.day(70), seed.day(0), 6)
    want = {}
    for n in (0, 1, 2, 28, 29, 70):
        w = (date.fromisoformat(seed.day(n)) - date.fromisoformat(t["start"])).days // 7
        s, c = want.get(w, (0, 0))
        want[w] = (s + 600 + n, c + 1_000 + n)
    assert {i: (s, c) for i, s, c in r["cells"]} == want
    assert r["cells"][0][0] == 0 and r["cells"][-1][0] == t["weeks"] - 1
    detail = db.db_get_title_detail("Game One")
    assert (r["chars"], r["secs"]) == (detail["total_chars"], detail["total_secs"])


def test_rows_start_order(seed, db):
    seed.gsm(seed.day(5), chars=1, secs=60, game_id="a", title="Later")
    seed.gsm(seed.day(50), chars=1, secs=60, game_id="b", title="Earlier")
    assert [r["key"] for r in db.get_library_timeline()["rows"]] == ["Earlier", "Later"]


def test_a_rollover_moves_the_start_and_leaves_no_husk(seed, db):
    """All of the first day's reading belonged to the day before."""
    a, b = seed.day(20), seed.day(19)
    seed.gsm(b, chars=3_000, secs=H)
    seed.displace(a, b, "g1", 3_000, H - 0.5)          # half a second of tail left behind
    r = _rows(db)["Game One"]
    assert (r["first"], r["last"], r["days"]) == (a, a, 1)


def test_the_manual_shave_comes_off(seed, db):
    seed.gsm(seed.day(3), chars=1_000, secs=H)
    seed.shave(seed.day(3), "g1", -1200)
    assert _rows(db)["Game One"]["secs"] == H - 1200


def test_a_series_is_one_row(seed, db):
    seed.gsm(seed.day(40), chars=1_000, secs=H, game_id="a", title="Vol 1")
    seed.gsm(seed.day(10), chars=2_000, secs=H, game_id="b", title="Vol 2")
    seed.gsm(seed.day(10), chars=2_000, secs=H, game_id="a", title="Vol 1")
    sid = seed.series("The Series", "Vol 1", "Vol 2")
    rows = _rows(db)
    assert list(rows) == [f"series:{sid}"]
    r = rows[f"series:{sid}"]
    assert (r["display_title"], r["days"], r["chars"]) == ("The Series", 2, 5_000)


def test_pooled_sources_are_not_titles(seed, db):
    seed.session(seed.day(1), secs=H, source="youtube", title="YouTube", atype="Listening")
    seed.session(seed.day(1), secs=H, source="anki", title="Anki", atype="Vocabulary", cards=50)
    seed.session(seed.day(1), secs=H, source="manual", title="", atype="Listening")
    seed.session(seed.day(1), secs=H, source="manual_media", title="An anime", atype="Listening")
    assert list(_rows(db)) == ["An anime"]


def test_time_held_out_of_totals_is_still_the_titles_own(seed, db):
    """An untitled CSV row counts the day; the title's row is excluded so the
    hours aren't added twice. The timeline shows the title's hours, as its
    Media page does, and the total stays the CSV's."""
    d = seed.day(9)
    seed.session(d, secs=2 * H, source="csv", title="")
    seed.session(d, chars=18_000, secs=2 * H, title="Game One", game_id="g1", time_excluded=1)
    r = _rows(db)["Game One"]
    assert (r["secs"], r["chars"]) == (2 * H, 18_000)
    assert r["secs"] == db.db_get_title_detail("Game One")["total_secs"]
    assert db._adjusted_day_totals()[d] == (18_000, 2 * H), "not 4h"


def test_reading_logged_without_a_time_still_makes_a_row(seed, db):
    seed.session(seed.day(9), chars=8_000, secs=0, source="ttsureader", title="Book")
    r = _rows(db)["Book"]
    assert (r["secs"], r["chars"], r["days"]) == (0, 8_000, 1)


def test_a_chars_excluded_title_keeps_its_count(seed, db):
    seed.gsm(seed.day(2), chars=1_000, secs=H)
    seed.exclude_chars("Game One")
    assert _rows(db)["Game One"]["chars"] == 1_000
