# -*- coding: utf-8 -*-
"""The History page.

It is the day view for every day at once: rows from get_recent_sessions(on_date=…),
figures from the Stats page's day totals. These pin that, plus what is its own:
paging in whole days, finding a title, and the dates in Highlights.
"""
import sqlite3

H = 3600.0


def _pages(db, count, **kw):
    """Every day the page would show, scrolled to the end."""
    out, before = [], None
    while True:
        days, more = db.get_history_days(before, count, **kw)
        out += days
        if not more:
            return out
        before = days[-1][0]


def _dates(db, **kw):
    return [d for d, _rows in _pages(db, 50, **kw)]


def _titles(days):
    return sorted({r[3] for _d, rows in days for r in rows})


def _complete(db, *titles):
    for t in titles:
        db.db_set_media_status(t, "completed")


class TestDays:
    def test_each_day_is_the_day_view(self, seed, db):
        a, b, c = seed.day(8), seed.day(7), seed.day(30)
        seed.gsm(a, chars=6_000, secs=1 * H, title="G")
        seed.gsm(b, chars=9_000, secs=2 * H, title="G")
        seed.displace(a, b, "g1", 3_000, 0.5 * H)
        seed.shave(a, "g1", -600)
        seed.session(c, chars=8_000, secs=2 * H, source="ttsureader", title="Book", time_excluded=1)
        days = _pages(db, 50)
        assert [d for d, _r in days] == [b, a, c]
        for d, rows in days:
            assert rows == db.get_recent_sessions(on_date=d)

    def test_paging_covers_every_day_once_and_whole(self, seed, db):
        for i in range(10):
            for k in range(4):
                seed.session(seed.day(i * 3), secs=600, source="manual", title=f"S{k}", atype="Listening")
        days = _pages(db, 3)
        assert [d for d, _r in days] == [seed.day(i * 3) for i in range(10)]
        assert all(len(rows) == 4 for _d, rows in days)

    def test_more_is_only_said_when_there_is_more(self, seed, db):
        for i in range(3):
            seed.session(seed.day(i), secs=600, source="manual", title="S")
        assert db.get_history_days(None, 3)[1] is False
        assert db.get_history_days(None, 2)[1] is True

    def test_a_day_the_rollover_emptied_is_not_listed(self, seed, db):
        """And the day it all moved to is, with no session row of its own."""
        d, nxt = seed.day(10), seed.day(9)
        seed.gsm(nxt, chars=3_000, secs=1 * H, title="Late")
        seed.displace(d, nxt, "g1", 3_000, 1 * H)
        assert _dates(db) == [d]
        assert _dates(db, query="late") == [d]

    def test_nothing_after_logical_today(self, seed, db):
        seed.session(seed.day(-1), secs=600, source="manual", title="Tomorrow")
        seed.session(seed.day(0), secs=600, source="manual", title="Now")
        assert _dates(db) == [seed.day(0)]


class TestFinding:
    def _library(self, seed):
        seed.session(seed.day(1), chars=100, secs=600, source="ttsureader", title="Fate")
        seed.session(seed.day(1), secs=600, source="youtube", title="YouTube", atype="Listening")
        seed.session(seed.day(2), chars=100, secs=600, source="ttsureader", title="こころ")
        seed.session(seed.day(3), chars=100, secs=600, source="ttsureader", title="下剋上 2")

    def test_a_found_day_holds_only_what_matched(self, seed, db):
        self._library(seed)
        days = _pages(db, 50, query="fate")
        assert [d for d, _r in days] == [seed.day(1)] and _titles(days) == ["Fate"]

    def test_full_width_and_case_dont_matter(self, seed, db):
        self._library(seed)
        assert _titles(_pages(db, 50, query="ＦＡＴＥ ")) == ["Fate"]

    def test_by_alias_or_series(self, seed, db):
        self._library(seed)
        con = sqlite3.connect(db.DB_PATH)
        con.execute("INSERT INTO title_aliases (original_title, display_title, updated_at) "
                    "VALUES ('こころ', 'Kokoro', '')")
        con.commit()
        con.close()
        seed.series("本好き", "下剋上 2")
        assert _titles(_pages(db, 50, query="kokoro")) == ["こころ"]
        assert _titles(_pages(db, 50, query="こころ")) == ["こころ"]
        assert _titles(_pages(db, 50, query="本好き")) == ["下剋上 2"]

    def test_by_activity(self, seed, db):
        self._library(seed)
        assert _titles(_pages(db, 50, activity="Listening")) == ["YouTube"]
        assert _pages(db, 50, activity="Listening", query="fate") == []


class TestIndex:
    def test_months_add_up_to_their_days(self, seed, db):
        for i in range(0, 90, 7):
            seed.gsm(seed.day(i), chars=1_000 + i, secs=600 + i, title="G")
        seed.displace(seed.day(8), seed.day(7), "g1", 300, 60)
        months = db.get_history_index()["months"]
        assert [m["key"] for m in months] == sorted({m["key"] for m in months}, reverse=True)
        for m in months:
            days = [db.get_day_totals(d) for d in _dates(db) if d[:7] == m["key"]]
            assert (m["chars"], m["days"]) == (sum(t["chars"] for t in days), len(days))
            assert abs(m["secs"] - sum(t["secs"] for t in days)) < 1e-6

    def test_an_uncounted_titles_characters_stay_out_of_the_month(self, seed, db):
        seed.session(seed.day(0), chars=500, secs=600, source="ttsureader", title="Patchy")
        seed.exclude_chars("Patchy")
        assert [(m["chars"], m["secs"]) for m in db.get_history_index()["months"]] == [(0, 600)]


class TestMoments:
    def _of(self, db, *kinds):
        return [m for m in db.get_history_index()["moments"] if m["kind"] in kinds]

    def test_started_and_finished_on_reading_days(self, seed, db):
        for i in (20, 15, 10):
            seed.session(seed.day(i), chars=1_000, secs=1 * H, source="ttsureader", title="Done")
        seed.session(seed.day(5), chars=1_000, secs=1 * H, source="ttsureader", title="Reading")
        _complete(db, "Done")                 # pressed today; finished ten days ago
        got = [(m["date"], m["kind"], m["title"]) for m in self._of(db, "start", "finish")]
        assert got == [(seed.day(5), "start", "Reading"), (seed.day(10), "finish", "Done"),
                       (seed.day(20), "start", "Done")]
        done = self._of(db, "finish")[0]
        assert (done["secs"], done["chars"], done["days"]) == (3 * H, 3_000, 3)

    def test_read_in_a_day_is_just_finished(self, seed, db):
        seed.session(seed.day(4), secs=1 * H, source="mangawari", title="よつばと 1")
        _complete(db, "よつばと 1")
        assert [m["kind"] for m in self._of(db, "start", "finish")] == ["finish"]

    def test_pooled_buckets_are_not_titles(self, seed, db):
        for src in ("youtube", "anki", "manual"):
            seed.session(seed.day(1), secs=600, source=src, title=src, atype="Listening")
        assert self._of(db, "start", "finish") == []
        assert db.get_paged_titles() == set()

    def test_hours_are_the_block_charts(self, seed, db):
        for i in range(30, 0, -1):
            seed.session(seed.day(i), secs=9 * H, source="manual", title="S", atype="Listening")
        blocks = [(b["end_date"], b["index"] * 100) for b in db.get_hour_blocks(100) if b["complete"]]
        assert [(m["date"], m["count"]) for m in reversed(self._of(db, "hours"))] == blocks != []

    def test_millions_land_on_the_day_that_passed_them(self, seed, db):
        seed.session(seed.day(9), chars=999_999, source="ttsureader", title="A")
        seed.session(seed.day(8), chars=1, source="ttsureader", title="A")
        seed.session(seed.day(7), chars=2_500_000, source="ttsureader", title="A")   # two at once
        assert [(m["date"], m["count"]) for m in self._of(db, "chars")] == \
            [(seed.day(7), 3), (seed.day(8), 1)]

    def test_an_empty_library(self, seed, db):
        assert db.get_history_index() == {"months": [], "moments": [], "activities": []}
        assert db.get_history_days() == ([], False)
