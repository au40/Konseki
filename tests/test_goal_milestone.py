"""Milestone goals — "2,000h lifetime by the end of 2027".

A milestone is stored as chunk_period='milestone' with target_value = the
lifetime total. It runs as a regular goal over start → deadline whose target is
milestone − baseline, the baseline being everything the goal's metric counted
before the start date on the goal's own basis. These tests pin both halves:
the pacing IS a regular goal's (compared field by field), and the baseline is
on the same basis as every other goal figure, so baseline + completed is the
lifetime total with no seam at the start date.
"""
import sqlite3

import pytest

H = 3600.0

# Every pacing figure the card, the dashboard tile and the burn-up read. A
# milestone must produce exactly what the equivalent regular goal produces.
_PACING = ("target", "base_target", "raised_by", "completed", "remaining", "pct",
           "daily_plan", "plan_expected", "days_left", "total_days",
           "today_completed", "week_completed", "month_completed",
           "week_raise", "month_raise", "banked_amount", "banked_days",
           "projected_end", "projected_days_delta", "is_complete", "is_overdue")


def _add(seed, db, target, *, metric="time_seconds", start=0, deadline=-99,
         atype=None, chunk="milestone", cap=None, label="M"):
    db.db_add_goal(label, metric, float(target), seed.day(deadline), chunk,
                   atype, False, seed.day(start), cap)
    return db.db_get_goals()[-1]["id"]


def _card(db, gid):
    return next(g for g in db.db_get_goal_progress() if g["id"] == gid)


def _history(seed):
    """100h of reading spread over the 20 days before today, plus 2h today."""
    for i in range(1, 21):
        seed.gsm(seed.day(i), chars=50_000, secs=5 * H, game_id="g1")
    seed.gsm(seed.day(0), chars=10_000, secs=2 * H, game_id="g1")


class TestSplitsLikeARegularGoal:

    def test_the_card_numbers(self, seed, db):
        _history(seed)
        g = _card(db, _add(seed, db, 200 * H))        # today → 99 days out: 100 days
        assert g["milestone"] == 200 * H
        assert g["milestone_baseline"] == 100 * H      # today is in the window
        assert g["base_target"] == 100 * H             # what was left at the start
        assert g["total_days"] == 100
        assert g["daily_plan"] == pytest.approx(1 * H)
        assert g["completed"] == 2 * H
        assert g["remaining"] == 98 * H
        # The milestone only sets the target: the bar is the goal's own window,
        # 2h of the 100h left at the start — not 102h of the 200h lifetime.
        assert g["pct"] == 2.0

    @pytest.mark.parametrize("start", [0, 7])
    def test_pacing_is_the_regular_goals(self, seed, db, start):
        """Field by field against a plain goal whose target is the milestone
        minus the baseline — that's the whole definition, so nothing may drift."""
        _history(seed)
        ms  = _card(db, _add(seed, db, 250 * H, start=start))
        reg = _card(db, _add(seed, db, 250 * H - ms["milestone_baseline"],
                             start=start, chunk="none", label="R"))
        for k in _PACING:
            want = pytest.approx(reg[k]) if isinstance(reg[k], float) else reg[k]
            assert ms[k] == want, k

    def test_auto_raise_works_off_the_window(self, seed, db):
        """The raise series reads the goal's target as its base. A milestone's
        base is what was left at the start, not the lifetime number — feeding it
        the milestone would make the plan line 2.5x too steep."""
        _history(seed)
        ms_id = _add(seed, db, 250 * H, start=10, cap=0)
        base  = _card(db, ms_id)["milestone_baseline"]
        reg_id = _add(seed, db, 250 * H - base, start=10, chunk="none", cap=0, label="R")
        con = sqlite3.connect(db.DB_PATH)     # let the last 10 closed days raise
        con.execute("UPDATE goals SET raise_cap_from=?", (seed.day(10),))
        con.commit(); con.close()
        ms, reg = _card(db, ms_id), _card(db, reg_id)
        assert reg["raised_by"] > 0, "scenario must actually raise"
        assert ms["raised_by"] == pytest.approx(reg["raised_by"])
        assert ms["target"] == pytest.approx(reg["target"])
        assert ms["pct"] == reg["pct"]

    def test_burnup_is_the_window(self, seed, db):
        """Charted like any goal: from zero at the start date to what was left
        to go, not on the lifetime scale."""
        _history(seed)
        gid  = _add(seed, db, 200 * H, start=5)
        card = _card(db, gid)
        burn = db.db_get_goal_burnup(gid)
        assert burn["target"] == card["target"] == card["base_target"]
        assert burn["actual"][0] == 5 * H, "the first day is that day's reading, not the lifetime"
        assert burn["actual"][-1] == pytest.approx(card["completed"])

    def test_a_regular_goal_has_no_baseline(self, seed, db):
        _history(seed)
        g = _card(db, _add(seed, db, 10 * H, chunk="daily"))
        assert g["milestone"] is None and g["milestone_baseline"] == 0.0

    def test_editing_keeps_it_a_milestone(self, seed, db):
        _history(seed)
        gid = _add(seed, db, 200 * H)
        db.db_update_goal(gid, "M", 300 * H, seed.day(-99), None)
        g = _card(db, gid)
        assert g["milestone"] == 300 * H and g["base_target"] == 200 * H


class TestBaselineBasis:
    """baseline + completed must be the lifetime total on the goal's own basis,
    or the card would jump the day a milestone is created."""

    def test_derived_on_read_so_a_backfill_lowers_what_is_left(self, seed, db):
        _history(seed)
        gid = _add(seed, db, 200 * H)
        seed.session(seed.day(400), secs=30 * H, source="manual", title="Old")
        g = _card(db, gid)
        assert g["milestone_baseline"] == 130 * H
        assert g["base_target"] == 70 * H

    def test_seamless_across_a_displacement_at_the_start(self, seed, db):
        """Chars displaced from the start date onto the day before belong to the
        baseline — that's where the per-day series puts them."""
        start = seed.day(5)
        seed.gsm(start, chars=10_000, secs=H, game_id="g1")
        seed.displace(seed.day(6), start, "g1", chars=4_000, secs=1200)
        g = _card(db, _add(seed, db, 50_000, metric="chars_read", start=5))
        assert g["milestone_baseline"] == 4_000
        assert g["completed"] == 6_000
        life = db.db_goal_milestone_basis("chars_read")["lifetime"]
        assert g["milestone_baseline"] + g["completed"] == life == 10_000

    def test_time_excluded_rows_do_not_count(self, seed, db):
        seed.gsm(seed.day(3), chars=0, secs=5 * H, game_id="g1")
        seed.session(seed.day(3), secs=9 * H, source="ttsu", time_excluded=1)
        assert _card(db, _add(seed, db, 100 * H))["milestone_baseline"] == 5 * H

    def test_manual_shave_comes_off_the_baseline(self, seed, db):
        seed.gsm(seed.day(3), chars=0, secs=5 * H, game_id="g1")
        seed.shave(seed.day(3), "g1", -1800)
        assert _card(db, _add(seed, db, 100 * H))["milestone_baseline"] == 4.5 * H

    def test_activity_filter(self, seed, db):
        seed.gsm(seed.day(3), chars=0, secs=5 * H, game_id="g1")
        seed.session(seed.day(3), secs=7 * H, source="manual", title="Pod", atype="Listening")
        assert _card(db, _add(seed, db, 100 * H, atype="Reading"))["milestone_baseline"] == 5 * H
        assert _card(db, _add(seed, db, 100 * H, atype="Listening"))["milestone_baseline"] == 7 * H
        assert _card(db, _add(seed, db, 100 * H))["milestone_baseline"] == 12 * H

    def test_chars_excluded_title_is_withheld(self, seed, db):
        seed.session(seed.day(3), chars=8_000, secs=H, source="manual", title="Kept")
        seed.session(seed.day(3), chars=5_000, secs=H, source="manual", title="Junk")
        seed.exclude_chars("Junk")
        assert _card(db, _add(seed, db, 50_000, metric="chars_read"))["milestone_baseline"] == 8_000

    def test_notes_milestone(self, seed, db):
        seed.session(seed.day(3), source="anki", title="Anki", atype="Vocabulary")
        con = sqlite3.connect(db.DB_PATH)
        con.execute("UPDATE sessions SET notes_added=40")
        con.commit(); con.close()
        assert _card(db, _add(seed, db, 1_000, metric="notes_added"))["milestone_baseline"] == 40

    def test_lifetime_stops_at_logical_today(self, seed, db):
        """GSM writes rollover-window rows at a future calendar date; the
        lifetime figure (and so the 'already past it' check) must not see them."""
        seed.gsm(seed.day(1), chars=0, secs=H, game_id="g1")
        seed.gsm(seed.day(-2), chars=0, secs=50 * H, game_id="g1")
        basis = db.db_goal_milestone_basis("time_seconds")
        assert basis["lifetime"] == H
        assert basis["baseline"] == H and basis["start_date"] == seed.day(0)


class TestAdding:

    def test_a_milestone_already_behind_you_is_refused(self, seed, db):
        _history(seed)                                            # 102h so far
        for target in (50 * H, 102 * H):
            with pytest.raises(ValueError, match="already past"):
                _add(seed, db, target)
        _add(seed, db, 103 * H)

    def test_the_check_uses_the_goals_own_filter(self, seed, db):
        _history(seed)
        seed.session(seed.day(2), secs=5 * H, source="manual", title="Pod", atype="Listening")
        _add(seed, db, 10 * H, atype="Listening")                 # 5h of Listening so far

    def test_an_unknown_kind_is_refused(self, seed, db):
        with pytest.raises(ValueError, match="goal kind"):
            _add(seed, db, 10 * H, chunk="fortnightly")


def _edit(seed, db, gid, target, *, label="E", deadline=-99, atype=None,
          track_chars=False, metric=None, chunk=None, start=None):
    db.db_update_goal(gid, label, float(target), seed.day(deadline), atype, track_chars,
                      seed.day(start) if start is not None else None,
                      metric=metric, chunk_period=chunk)
    return _card(db, gid)


class TestEditingChangesKind:
    """The goal dialog can turn any goal into any other kind, or make it count
    something else. The form converts the number; the store just takes it."""

    def test_a_pace_becomes_a_milestone(self, seed, db):
        _history(seed)                                            # 100h before today
        gid = _add(seed, db, 200 * H, chunk="daily")              # 2h/day for 100 days
        g = _edit(seed, db, gid, 300 * H, chunk="milestone")      # what the form sends: 100h + 200h
        assert g["chunk_period"] == "milestone" and g["milestone"] == 300 * H
        assert g["base_target"] == 200 * H, "the same goal, written as a lifetime total"

    def test_a_milestone_becomes_a_total(self, seed, db):
        _history(seed)
        gid = _add(seed, db, 300 * H)
        g = _edit(seed, db, gid, 200 * H, chunk="none")
        assert g["chunk_period"] == "none" and g["milestone"] is None
        assert g["target"] == 200 * H and g["milestone_baseline"] == 0.0

    def test_metric_can_change_and_drops_the_chars_companion(self, seed, db):
        _history(seed)
        gid = _add(seed, db, 200 * H, chunk="daily")
        db.db_update_goal(gid, "E", 200 * H, seed.day(-99), None, True)   # turn on chars
        assert _card(db, gid)["track_chars"] is True
        g = _edit(seed, db, gid, 2_000_000, metric="chars_read", track_chars=True)
        assert g["metric"] == "chars_read" and g["track_chars"] is False
        assert g["completed"] == 10_000                           # today's chars

    def test_leaving_kind_and_metric_out_keeps_them(self, seed, db):
        _history(seed)
        gid = _add(seed, db, 300 * H)
        g = _edit(seed, db, gid, 310 * H)
        assert (g["metric"], g["chunk_period"], g["milestone"]) == ("time_seconds", "milestone", 310 * H)

    def test_turning_into_a_milestone_behind_you_is_refused(self, seed, db):
        _history(seed)                                            # 102h so far
        gid = _add(seed, db, 50 * H, chunk="none")
        with pytest.raises(ValueError, match="already past"):
            _edit(seed, db, gid, 90 * H, chunk="milestone")
        assert _card(db, gid)["chunk_period"] == "none", "a refused edit changes nothing"

    def test_renaming_a_milestone_you_have_since_passed_is_fine(self, seed, db):
        _history(seed)                                            # 102h so far
        gid = _add(seed, db, 103 * H)
        seed.gsm(seed.day(0), chars=0, secs=5 * H, game_id="g2", title="Other")   # now 107h
        g = _edit(seed, db, gid, 103 * H, label="Renamed")
        assert g["label"] == "Renamed" and g["is_complete"]
        with pytest.raises(ValueError, match="already past"):
            _edit(seed, db, gid, 105 * H)                         # but moving it is checked

    def test_a_vanished_goal_says_so(self, seed, db):
        with pytest.raises(ValueError, match="no longer exists"):
            db.db_update_goal(999, "E", 1.0, seed.day(-5), None)
