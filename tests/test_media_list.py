"""Media list view — the per-day rows behind its start-to-latest speed column.

The column itself is computed in ui.js (speedGain, pinned by verify_ui.js).
What matters here is that the rows it's fed carry both display overlays, or the
list would disagree with the title page it opens.
"""


class TestTitleDailies:
    def test_matches_the_title_page(self, seed, db):
        src, roll = seed.day(3), seed.day(4)
        seed.gsm(src, chars=10_000, secs=3600, game_id="g1", title="One")
        seed.displace(roll, src, "g1", chars=4_000, secs=1200)
        seed.shave(src, "g1", -300)

        [got] = db.db_get_title_dailies(["One"])
        page = db.db_get_title_detail("One")
        assert got["daily"] == [
            {"date": d["date"], "chars": d["chars"], "seconds": d["seconds"]}
            for d in page["daily"]]
        assert [(d["date"], d["chars"], d["seconds"]) for d in got["daily"]] == [
            (roll, 4_000, 1200), (src, 6_000, 3600 - 1200 - 300)]
        assert got["total_chars"] == page["total_chars"]
        assert got["days_count"] == page["days_count"]

    def test_every_title_asked_for_comes_back(self, seed, db):
        """The portal capped a request at 60 titles. The list asks for the whole
        library, where a cap would leave the rest reading 'Not enough yet'."""
        titles = [f"Book {i}" for i in range(75)]
        for t in titles:
            seed.session(seed.day(1), chars=1_000, secs=600, source="ttsureader", title=t)
        assert [r["title"] for r in db.db_get_title_dailies(titles)] == titles

    def test_an_unknown_title_is_skipped(self, seed, db):
        seed.session(seed.day(1), chars=1_000, secs=600, source="ttsureader", title="Book")
        assert [r["title"] for r in db.db_get_title_dailies(["gone", "Book"])] == ["Book"]
