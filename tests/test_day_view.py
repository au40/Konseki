"""The day view — a clicked heatmap square.

Its rows come from get_recent_sessions(on_date=…), the same code History runs,
and its totals from the Stats page's per-day maps. These pin that the two halves
agree with each other and with the square that was clicked, including on days a
GSM rollover moved reading onto or off.
"""

H = 3600.0


def _rows(db, d):
    """(id, title, chars, secs) per row, in display order."""
    return [(r[0], r[3], r[5], r[7]) for r in db.get_recent_sessions(on_date=d)]


def _square(db, d):
    return db.get_heatmap_data(371).get(d, 0)


class TestRows:
    def test_only_that_day_and_all_of_it(self, seed, db):
        d = seed.day(40)
        for i in range(35):                      # more than History's 30-row page
            seed.session(d, secs=60, source="manual", title=f"S{i}", atype="Listening")
        seed.session(seed.day(39), secs=60, source="manual", title="After", atype="Listening")
        seed.session(seed.day(41), secs=60, source="manual", title="Before", atype="Listening")
        titles = {r[1] for r in _rows(db, d)}
        assert titles == {f"S{i}" for i in range(35)}

    def test_a_recent_day_matches_history(self, seed, db):
        d = seed.day(2)
        seed.gsm(d, chars=9_000, secs=1 * H, game_id="g1", title="One")
        seed.gsm(d, chars=4_000, secs=1 * H, game_id="g2", title="Two")
        seed.gsm(seed.day(1), chars=5_000, secs=1 * H, game_id="g1", title="One")
        seed.displace(d, seed.day(1), "g1", 2_000, 600)
        seed.displace(seed.day(3), d, "g2", 1_000, 300)
        seed.shave(d, "g1", -900)
        history = [r for r in db.get_recent_sessions(30) if r[1] == d]
        assert db.get_recent_sessions(on_date=d) == history
        assert len(history) == 3, "two real rows and the rolled-in one"

    def test_an_empty_day_is_empty(self, seed, db):
        seed.gsm(seed.day(5), chars=1_000, secs=600)
        assert db.get_recent_sessions(on_date=seed.day(6)) == []
        t = db.get_day_totals(seed.day(6))
        assert (t["chars"], t["secs"], t["cph"], t["cards"]) == (0, 0, 0, 0)

    def test_a_day_that_only_received_a_rollover_still_opens(self, seed, db):
        """Nothing is stored on the day itself; all of it was read after midnight."""
        d, nxt = seed.day(10), seed.day(9)
        seed.gsm(nxt, chars=3_000, secs=1 * H, title="Late")
        seed.displace(d, nxt, "g1", 3_000, 1 * H)
        assert _rows(db, d) == [(None, "Late", 3_000, 1 * H)]
        assert _rows(db, nxt) == [], "and the day it left has nothing"


class TestUntimedRows:
    def test_chars_only_history_shows_without_its_time(self, seed, db):
        d = seed.day(20)
        seed.session(d, chars=8_000, secs=2 * H, source="ttsureader", title="Book", time_excluded=1)
        rows = db.get_recent_sessions(on_date=d)
        assert [(r[3], r[5], r[7]) for r in rows] == [("Book", 8_000, 0)]
        t = db.get_day_totals(d)
        assert t["untimed_ids"] == {rows[0][0]}
        assert (t["chars"], t["secs"], t["cph"]) == (8_000, 0, 0), \
            "its time reaches neither the total nor the speed"

    def test_history_still_drops_them(self, seed, db):
        seed.session(seed.day(1), chars=8_000, secs=2 * H, source="ttsureader",
                     title="Book", time_excluded=1)
        assert db.get_recent_sessions(30) == []

    def test_a_suppressed_anki_day_shows_its_cards(self, seed, db):
        d = seed.day(3)
        seed.session(d, secs=900, source="manual", title="", atype="Vocabulary")
        seed.session(d, secs=700, source="anki", title="Anki", atype="Vocabulary",
                     time_excluded=1, cards=120)
        t = db.get_day_totals(d)
        assert (t["secs"], t["cards"]) == (900, 120)
        anki = next(r for r in db.get_recent_sessions(on_date=d) if r[2] == "anki")
        assert (anki[7], anki[9]) == (0, 120)


class TestTotals:
    def test_rows_total_and_square_agree_across_a_rollover(self, seed, db):
        a, b = seed.day(8), seed.day(7)
        seed.gsm(a, chars=6_000, secs=1 * H, title="G")
        seed.gsm(b, chars=9_000, secs=2 * H, title="G")
        seed.displace(a, b, "g1", 3_000, 0.5 * H)
        seed.shave(a, "g1", -600)
        for d, chars, secs in ((a, 9_000, 1.5 * H - 600), (b, 6_000, 1.5 * H)):
            t = db.get_day_totals(d)
            assert (t["chars"], t["secs"]) == (chars, secs)
            assert sum(r[2] for r in _rows(db, d)) == chars
            assert sum(r[3] for r in _rows(db, d)) == secs == _square(db, d)
            assert t["cph"] == int(chars / secs * 3600)

    def test_an_excluded_title_leaves_the_total_but_not_the_list(self, seed, db):
        d = seed.day(4)
        seed.session(d, chars=10_000, secs=1 * H, source="ttsureader", title="Counted")
        seed.session(d, chars=500, secs=1 * H, source="ttsureader", title="Patchy")
        seed.exclude_chars("Patchy")
        t = db.get_day_totals(d)
        assert (t["chars"], t["secs"], t["cph"]) == (10_000, 2 * H, 10_000)
        assert {r[1]: r[2] for r in _rows(db, d)} == {"Counted": 10_000, "Patchy": 500}
