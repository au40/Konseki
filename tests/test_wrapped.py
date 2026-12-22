"""get_wrapped — a year or month in review.

Wrapped derives nothing of its own: every figure is a slice of a whole-history
map the Stats page already uses. These pin that it stays that way — that a GSM
rollover displacement across a MONTH edge lands in the right month, the manual
shave comes off, chars-excluded titles keep their own count but leave the total,
and pooled sources (YouTube, Anki) count as time without ranking as titles.

Fixed dates in 2024 keep the month/year edges exact and safely in the past.
"""
import sqlite3

import pytest

H = 3600.0


def _complete(db, title, when="2030-01-01T12:00:00"):
    con = sqlite3.connect(db.DB_PATH)
    con.execute("INSERT INTO media_completions (title, completed_at) VALUES (?, ?)", (title, when))
    con.commit()
    con.close()


def test_totals_match_the_stats_day_map(seed, db):
    seed.gsm("2024-05-02", chars=10_000, secs=2 * H)
    seed.gsm("2024-05-20", chars=5_000, secs=1 * H)
    seed.session("2024-06-01", chars=0, secs=1 * H, source="manual", title="", atype="Listening")

    w = db.get_wrapped("2024-05")
    tot = db._adjusted_day_totals("2024-05-01", "2024-05-31")
    assert w["secs"] == sum(s for _c, s in tot.values()) == 3 * H
    assert w["chars"] == sum(c for c, _s in tot.values()) == 15_000
    assert w["active_days"] == 2
    assert w["elapsed_days"] == 31
    assert not w["in_progress"]


def test_rollover_displacement_crosses_the_month_edge(seed, db):
    # Read past midnight into June 1st; 1h / 3k chars of it belong to May 31st.
    seed.gsm("2024-05-31", chars=6_000, secs=2 * H)
    seed.gsm("2024-06-01", chars=4_000, secs=2 * H)
    seed.displace("2024-05-31", "2024-06-01", "g1", chars=3_000, secs=1 * H)

    may, june = db.get_wrapped("2024-05"), db.get_wrapped("2024-06")
    assert may["secs"] == 3 * H and may["chars"] == 9_000
    assert june["secs"] == 1 * H and june["chars"] == 1_000
    # Same for the per-title rail.
    assert may["top_titles"][0]["secs"] == 3 * H
    assert june["top_titles"][0]["chars"] == 1_000
    # And the year sees both halves, netted.
    assert db.get_wrapped("2024")["secs"] == 4 * H


def test_manual_shave_comes_off_totals_and_the_title(seed, db):
    seed.gsm("2024-03-10", chars=8_000, secs=3 * H)
    seed.shave("2024-03-10", "g1", -1 * H)

    w = db.get_wrapped("2024-03")
    assert w["secs"] == 2 * H
    assert w["top_titles"][0]["secs"] == 2 * H
    # Speed is chars over the shaved time — derived, never the stored column.
    assert w["top_titles"][0]["cph"] == 4_000
    assert w["cph"] == 4_000


def test_pooled_sources_count_as_time_but_never_rank(seed, db):
    seed.gsm("2024-02-05", chars=1_000, secs=1 * H)
    seed.session("2024-02-05", secs=5 * H, source="youtube", title="YouTube", atype="Listening")
    seed.session("2024-02-06", secs=2 * H, source="anki", title="Anki", atype="Vocabulary", cards=300)

    w = db.get_wrapped("2024-02")
    assert w["secs"] == 8 * H
    assert [t["display_title"] for t in w["top_titles"]] == ["Game One"]
    assert w["title_count"] == 1
    assert w["cards"] == 300
    assert {a["type"] for a in w["activity"]} == {"Reading", "Listening", "Vocabulary"}


def test_chars_excluded_title_leaves_the_total_but_keeps_its_count(seed, db):
    seed.gsm("2024-07-01", chars=10_000, secs=1 * H, game_id="g1", title="Counted")
    seed.gsm("2024-07-01", chars=50_000, secs=1 * H, game_id="g2", title="Hooked badly")
    seed.exclude_chars("Hooked badly")

    w = db.get_wrapped("2024-07")
    assert w["chars"] == 10_000
    assert w["secs"] == 2 * H                      # time is never affected
    assert w["cph"] == 10_000                      # dropped from BOTH sides
    by = {t["display_title"]: t for t in w["top_titles"]}
    assert by["Hooked badly"]["chars"] == 50_000   # per-title keeps the real count


def test_time_excluded_rows_keep_chars_drop_time(seed, db):
    seed.session("2024-08-03", chars=20_000, secs=4 * H, source="ttsureader",
                 title="Backfill", time_excluded=1)
    seed.gsm("2024-08-04", chars=1_000, secs=1 * H)

    w = db.get_wrapped("2024-08")
    assert w["secs"] == 1 * H
    assert w["chars"] == 21_000
    assert w["active_days"] == 1                   # a chars-only day isn't a day of time


def test_series_volumes_rank_as_one(seed, db):
    seed.session("2024-09-01", chars=5_000, secs=1 * H, source="ttsureader", title="Vol 1")
    seed.session("2024-09-02", chars=5_000, secs=2 * H, source="ttsureader", title="Vol 2")
    seed.session("2024-09-03", chars=1_000, secs=2.5 * H, source="ttsureader", title="Other book")
    seed.series("The Series", "Vol 1", "Vol 2")

    top = db.get_wrapped("2024-09")["top_titles"]
    assert [t["display_title"] for t in top] == ["The Series", "Other book"]
    assert top[0]["secs"] == 3 * H and top[0]["volumes"] == 2 and top[0]["days"] == 2


def test_finished_goes_by_last_reading_day_not_the_click(seed, db):
    seed.session("2024-10-05", chars=5_000, secs=1 * H, source="ttsureader", title="Done in Oct")
    seed.session("2024-11-02", chars=5_000, secs=1 * H, source="ttsureader", title="Still reading")
    _complete(db, "Done in Oct")           # clicked years later — irrelevant

    assert [f["title"] for f in db.get_wrapped("2024-10")["finished"]] == ["Done in Oct"]
    assert db.get_wrapped("2024-11")["finished"] == []


def test_new_titles_and_streak(seed, db):
    seed.session("2023-12-30", chars=1_000, secs=1 * H, source="ttsureader", title="Old")
    for d in ("2024-01-01", "2024-01-02", "2024-01-03", "2024-01-05"):
        seed.session(d, chars=1_000, secs=1 * H, source="ttsureader", title="Old")
    seed.session("2024-01-05", chars=1_000, secs=1 * H, source="ttsureader", title="Fresh")

    w = db.get_wrapped("2024")
    assert w["new_titles"] == 1
    assert w["streak"] == {"days": 3, "start": "2024-01-01", "end": "2024-01-03"}
    assert w["prev"]["has_data"] and w["prev"]["period"] == "2023"


def test_year_buckets_and_best_month(seed, db):
    seed.gsm("2024-01-10", chars=1_000, secs=1 * H)
    seed.gsm("2024-04-10", chars=1_000, secs=5 * H)

    w = db.get_wrapped("2024")
    assert [b["key"] for b in w["buckets"]] == [f"2024-{m:02d}" for m in range(1, 13)]
    assert w["best_month"] == {"key": "2024-04", "secs": 5 * H}
    assert sum(b["secs"] for b in w["buckets"]) == w["secs"]


def test_current_month_is_in_progress_and_clamped(seed, db):
    today = db.get_today()
    seed.gsm(seed.day(0), chars=1_000, secs=1 * H)

    w = db.get_wrapped(today[:7])
    assert w["in_progress"] and w["through"] == today
    assert w["elapsed_days"] == int(today[8:])


def test_bad_and_future_periods(seed, db):
    with pytest.raises(ValueError):
        db.get_wrapped("2024-13")
    with pytest.raises(ValueError):
        db.get_wrapped("last year")
    assert db.get_wrapped("2999")["ok"] is False


def test_a_titles_hours_are_its_own_and_the_total_is_not_touched(seed, db):
    """The day's time is counted by a CSV row, so the title's is excluded from
    totals. Its Wrapped row still shows its real hours; the headline doesn't move."""
    seed.session("2024-03-04", secs=2 * H, source="csv", title="")
    seed.session("2024-03-04", chars=18_000, secs=2 * H, title="Game One", game_id="g1", time_excluded=1)
    seed.gsm("2024-03-05", chars=9_000, secs=1 * H)
    _complete(db, "Game One")
    w = db.get_wrapped("2024-03")
    top = w["top_titles"][0]
    assert (top["secs"], top["chars"], top["cph"]) == (3 * H, 27_000, 9_000)
    assert w["finished"][0]["secs"] == 3 * H
    assert w["secs"] == 3 * H, "CSV 2h + counted 1h, never 5h"
