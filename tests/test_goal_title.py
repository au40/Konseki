"""Title goals — "finish this by".

Stored as chunk_period='title' with `title` set. It runs as a regular goal whose
target is the title's length minus what was read before the start date, so these
pin both halves: the pacing IS a regular goal's (compared field by field), and
the characters are the title's own, matching its page.
"""
import sqlite3

import pytest

from test_goal_milestone import _PACING

H = 3600.0


def _length(db, title, n):
    db.db_set_media_char_count(title, n)


def _add(seed, db, title="Book", *, start=0, deadline=-9, label="T", **kw):
    db.db_add_goal(label, "chars_read", 0, seed.day(deadline), "title",
                   start_date=seed.day(start), title=title, **kw)
    return max(g["id"] for g in db.db_get_goals())


def _card(db, gid):
    return next(g for g in db.db_get_goal_progress() if g["id"] == gid)


def _book(seed, db, length=100_000):
    """40k read of a 100k book over the ten days before today, 5k today, and
    another title alongside that must never count."""
    for i in range(1, 11):
        seed.session(seed.day(i), chars=4_000, secs=H, source="ttsureader", title="Book")
        seed.session(seed.day(i), chars=9_000, secs=H, source="ttsureader", title="Other")
    seed.session(seed.day(0), chars=5_000, secs=H, source="ttsureader", title="Book")
    _length(db, "Book", length)


class TestRunsAsARegularGoal:
    def test_the_card_numbers(self, seed, db):
        _book(seed, db)
        g = _card(db, _add(seed, db))                    # today → 9 days out: 10 days
        assert g["milestone_baseline"] == 40_000         # today is in the window
        assert g["target"] == g["base_target"] == 60_000
        assert g["daily_plan"] == 6_000
        assert g["completed"] == g["today_completed"] == 5_000, "only this title"
        assert g["remaining"] == 55_000
        assert (g["title_read"], g["title_length"], g["title_completed"]) == (45_000, 100_000, False)

    @pytest.mark.parametrize("start", [0, 4, 9])
    def test_pacing_is_the_regular_goals(self, seed, db, start):
        """Against a plain chars goal in a database where only this title was read."""
        for i in range(0, 11):
            seed.gsm(seed.day(i), chars=4_000 + 100 * i, secs=H, title="Book")
        seed.displace(seed.day(5), seed.day(4), "g1", 1_500, 600)
        _length(db, "Book", 100_000)
        t = _card(db, _add(seed, db, start=start))
        db.db_add_goal("R", "chars_read", t["base_target"], seed.day(-9), "none", start_date=seed.day(start))
        r = _card(db, max(g["id"] for g in db.db_get_goals()))
        for k in _PACING:
            want = pytest.approx(r[k]) if isinstance(r[k], float) else r[k]
            assert t[k] == want, k

    def test_burnup_ends_on_the_cards_number(self, seed, db):
        _book(seed, db)
        gid = _add(seed, db, start=5)
        card, burn = _card(db, gid), db.db_get_goal_burnup(gid)
        assert burn["target"] == card["target"] == 80_000
        assert burn["actual"][0] == 4_000
        assert burn["actual"][-1] == card["completed"] == 25_000


class TestCountsTheTitleItself:
    def test_matches_the_titles_page_across_a_rollover(self, seed, db):
        """The displacement lands before the start date, so it belongs to the
        baseline; another game's on the same dates changes nothing."""
        a, b = seed.day(6), seed.day(5)
        seed.gsm(b, chars=10_000, secs=H, game_id="g1", title="Game")
        seed.gsm(b, chars=7_000, secs=H, game_id="g2", title="Else")
        seed.displace(a, b, "g1", 4_000, 1200)
        seed.displace(a, b, "g2", 7_000, 1200)
        _length(db, "Game", 50_000)
        g = _card(db, _add(seed, db, "Game", start=5))
        assert (g["milestone_baseline"], g["completed"]) == (4_000, 6_000)
        assert g["title_read"] == db.db_get_title_detail("Game")["total_chars"] == 10_000

    def test_a_chars_excluded_title_counts_in_full(self, seed, db):
        seed.gsm(seed.day(3), chars=10_000, secs=H, title="Game")
        seed.gsm(seed.day(0), chars=3_000, secs=H, title="Game")
        seed.displace(seed.day(4), seed.day(3), "g1", 2_000, 600)
        seed.exclude_chars("Game")
        _length(db, "Game", 50_000)
        g = _card(db, _add(seed, db, "Game", start=3))
        assert (g["milestone_baseline"], g["completed"]) == (2_000, 11_000)

    def test_chars_only_history_counts(self, seed, db):
        seed.session(seed.day(3), chars=30_000, secs=H, source="ttsureader", title="Book", time_excluded=1)
        _length(db, "Book", 50_000)
        assert _card(db, _add(seed, db))["target"] == 20_000


class TestLength:
    def test_correcting_it_moves_the_target(self, seed, db):
        _book(seed, db)
        gid = _add(seed, db)
        _length(db, "Book", 140_000)
        g = _card(db, gid)
        assert (g["target"], g["daily_plan"]) == (100_000, 10_000)

    def test_removing_it_falls_back_to_the_length_it_was_made_with(self, seed, db):
        _book(seed, db)
        gid = _add(seed, db)
        _length(db, "Book", 0)
        assert _card(db, gid)["target"] == 60_000

    def test_the_users_length_wins_over_gsms(self, seed, db):
        seed.gsm(seed.day(1), chars=1_000, secs=H, title="Game")
        con = sqlite3.connect(db.DB_PATH)
        con.execute("INSERT INTO gsm_games (game_id, game_name, last_updated, char_count) VALUES ('g1','Game','x',80000)")
        con.commit(); con.close()
        assert db.db_goal_title_basis("Game")["length"] == 80_000
        _length(db, "Game", 60_000)
        assert db.db_goal_title_basis("Game")["length"] == 60_000


class TestFinishing:
    def test_marking_the_title_completed_finishes_the_goal(self, seed, db):
        """45k read of a listed 100k: the listing was wrong, and it's done."""
        _book(seed, db)
        gid = _add(seed, db)
        db.db_set_media_status("Book", "completed")
        g = _card(db, gid)
        assert g["is_complete"] and not g["is_overdue"]
        assert (g["pct"], g["remaining"], g["title_length"]) == (100.0, 0, 45_000)
        db.db_set_media_status("Book", "in_progress")
        assert not _card(db, gid)["is_complete"], "and undoing it reopens the goal"

    def test_completed_with_nothing_read_since_the_start(self, seed, db):
        seed.session(seed.day(3), chars=30_000, secs=H, source="ttsureader", title="Book")
        _length(db, "Book", 50_000)
        gid = _add(seed, db)
        db.db_set_media_status("Book", "completed")
        g = _card(db, gid)
        assert g["is_complete"] and g["pct"] == 100.0

    def test_finishing_late_is_still_late(self, seed, db):
        seed.session(seed.day(8), chars=10_000, secs=H, source="ttsureader", title="Book")
        seed.session(seed.day(1), chars=20_000, secs=H, source="ttsureader", title="Book")
        _length(db, "Book", 31_000)
        gid = _add(seed, db, start=9, deadline=4)
        db.db_set_media_status("Book", "completed")
        g = _card(db, gid)
        assert g["is_overdue"] and g["title_completed"], "the card words it as finished late"

    def test_auto_raise_never_applies(self, seed, db):
        _book(seed, db)
        gid = _add(seed, db, start=9, raise_cap_days=0)
        g = _card(db, gid)
        assert g["raise_cap_days"] is None and g["raised_by"] == 0


class TestPicking:
    def test_only_unfinished_titles_with_a_length(self, seed, db):
        for t, chars, length in (("Reading", 10, 100), ("No length", 10, 0), ("All read", 100, 100), ("Done", 10, 100)):
            seed.session(seed.day(2), chars=chars, secs=60, source="ttsureader", title=t)
            _length(db, t, length)
        seed.session(seed.day(1), chars=5, secs=60, source="ttsureader", title="Newer")
        _length(db, "Newer", 50)
        db.db_set_media_status("Done", "completed")
        assert [t["title"] for t in db.db_goal_titles()] == ["Newer", "Reading"]

    @pytest.mark.parametrize("title,why", [
        (None, "Pick a title"), ("Nobody", "no length"), ("All read", "full length"), ("Done", "already finished")])
    def test_the_rest_are_refused(self, seed, db, title, why):
        for t in ("All read", "Done"):
            seed.session(seed.day(2), chars=100, secs=60, source="ttsureader", title=t)
            _length(db, t, 100 if t == "All read" else 500)
        db.db_set_media_status("Done", "completed")
        with pytest.raises(ValueError, match=why):
            _add(seed, db, title)
        assert db.db_get_goals() == []


class TestEditing:
    def _edit(self, seed, db, gid, target=0, **kw):
        db.db_update_goal(gid, "E", target, seed.day(-9), None, **kw)
        return _card(db, gid)

    def test_renaming_one_whose_title_is_finished_is_fine(self, seed, db):
        _book(seed, db)
        gid = _add(seed, db)
        db.db_set_media_status("Book", "completed")
        g = self._edit(seed, db, gid, chunk_period="title", title="Book", metric="chars_read")
        assert g["label"] == "E" and g["is_complete"]

    def test_a_pace_becomes_a_title_goal_and_back(self, seed, db):
        _book(seed, db)
        db.db_add_goal("P", "time_seconds", 10 * H, seed.day(-9), "daily", "Reading", True, None, 3)
        gid = db.db_get_goals()[-1]["id"]
        g = self._edit(seed, db, gid, chunk_period="title", title="Book")
        assert (g["metric"], g["activity_type"], g["track_chars"], g["raise_cap_days"], g["target"]) == \
            ("chars_read", None, False, None, 60_000)
        g = self._edit(seed, db, gid, 5 * H, chunk_period="none", metric="time_seconds")
        assert g["title"] is None and g["target"] == 5 * H and "title_length" not in g

    def test_moving_to_another_title_is_checked(self, seed, db):
        _book(seed, db)
        gid = _add(seed, db)
        with pytest.raises(ValueError, match="no length"):
            self._edit(seed, db, gid, title="Other")
        assert _card(db, gid)["title"] == "Book", "a refused edit changes nothing"
