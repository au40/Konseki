"""
db.py  —  Database layer for Konseki
All schema setup, settings helpers, ingestion, and query functions.
"""

import sqlite3
import unicodedata
import json
import csv
import math
import os
import re
from datetime import datetime, date, timedelta
from pathlib import Path

# ── Config ────────────────────────────────────────────────────────────────────
APP_NAME     = "Konseki"
DATA_DIR     = Path(os.environ.get("IMMERSION_TRACKER_DATA_DIR") or (Path.home() / "immersion-tracker"))
DB_PATH      = DATA_DIR / "tracker.db"

SAFE_METRICS  = {'time_seconds', 'chars_read', 'lines_read', 'notes_added'}
BUILTIN_CATS  = ['Reading', 'Listening', 'Watching', 'Speaking', 'Vocabulary', 'Other']

# ── Database setup ────────────────────────────────────────────────────────────
def init_db():
    DATA_DIR.mkdir(exist_ok=True)
    con = sqlite3.connect(DB_PATH)

    con.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            source        TEXT NOT NULL,
            title         TEXT,
            activity_type TEXT DEFAULT 'Reading',
            session_date  TEXT NOT NULL,
            started_at    TEXT,
            ended_at      TEXT,
            chars_read    INTEGER DEFAULT 0,
            lines_read    INTEGER DEFAULT 0,
            time_seconds  REAL DEFAULT 0,
            raw_file      TEXT,
            ingested_at   TEXT NOT NULL
        )
    """)

    cols = [r[1] for r in con.execute("PRAGMA table_info(sessions)").fetchall()]

    if "activity_type" not in cols:
        con.execute("ALTER TABLE sessions ADD COLUMN activity_type TEXT DEFAULT 'Reading'")

    # Migrate: add GSM-specific columns if missing
    for col_name, col_def in [
        ("reading_speed",  "REAL DEFAULT 0"),
        ("sentences_read", "INTEGER DEFAULT 0"),
        ("cards_mined",    "INTEGER DEFAULT 0"),
        ("game_id",        "TEXT"),
        ("time_excluded",  "INTEGER DEFAULT 0"),
        # Idempotency key supplied by a network client (see the index below).
        ("client_id",      "TEXT"),
        # Reviews answered, from the Anki addon. NOT `cards_mined`, which means
        # GSM's "cards mined from this game" and is inert; conflating the two
        # would make `_compute_title_core` report Anki reviews as mined cards.
        ("cards_done",     "INTEGER DEFAULT 0"),
        # Anki notes added that logical day, from the same addon and on the same
        # pooled row. Notes, not cards: one mined word is one note however many
        # card templates its note type makes. Read only by goals.
        ("notes_added",    "INTEGER DEFAULT 0"),
    ]:
        if col_name not in cols:
            con.execute(f"ALTER TABLE sessions ADD COLUMN {col_name} {col_def}")

    # Obsolete: the sessions/ drop-folder pipeline is gone. It existed to
    # de-duplicate JSON files ingested from disk; every import path now writes
    # to `sessions` directly, so nothing reads or writes this. Dropped on sight,
    # same as the pre-per-game manual_time_adjust shape below.
    con.execute("DROP TABLE IF EXISTS ingested_files")

    con.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    # Private baselines for the "Total time log" box (Log entry page). These store
    # the user's last-entered external cumulative total so the next entry can log
    # the *difference*. They are NOT stats and no read path consults them — only
    # the computed delta is inserted as a normal manual session. media_key='' is
    # the global bucket; a non-empty key is a per-media baseline.
    con.execute("""
        CREATE TABLE IF NOT EXISTS total_log_baselines (
            media_key  TEXT PRIMARY KEY,
            base_secs  REAL    NOT NULL DEFAULT 0,
            base_chars INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS goals (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            label         TEXT NOT NULL,
            metric        TEXT NOT NULL,
            target_value  REAL NOT NULL,
            deadline      TEXT NOT NULL,
            chunk_period  TEXT NOT NULL DEFAULT 'daily',
            activity_type TEXT,
            start_date    TEXT NOT NULL,
            created_at    TEXT NOT NULL
        )
    """)

    goal_cols = [r[1] for r in con.execute("PRAGMA table_info(goals)").fetchall()]
    if "user_finished" not in goal_cols:
        con.execute("ALTER TABLE goals ADD COLUMN user_finished INTEGER NOT NULL DEFAULT 0")
    # track_chars: for time_seconds goals, also tally chars_read in the same
    # window as a passive companion stat (graded on time, chars shown only).
    if "track_chars" not in goal_cols:
        con.execute("ALTER TABLE goals ADD COLUMN track_chars INTEGER NOT NULL DEFAULT 0")
    # Auto-raise: the most days ahead the goal lets you get (NULL = off), and
    # the logical date it was switched on — raises only look at days from
    # then. The raise itself is never stored; db_get_goal_progress derives it.
    if "raise_cap_days" not in goal_cols:
        con.execute("ALTER TABLE goals ADD COLUMN raise_cap_days REAL")
    if "raise_cap_from" not in goal_cols:
        con.execute("ALTER TABLE goals ADD COLUMN raise_cap_from TEXT")
    # The one title a "finish this by" goal (chunk_period='title') is about;
    # NULL on every other kind.
    if "title" not in goal_cols:
        con.execute("ALTER TABLE goals ADD COLUMN title TEXT")

    # GSM game metadata table — stores cover images, descriptions, genres etc.
    con.execute("""
        CREATE TABLE IF NOT EXISTS gsm_games (
            game_id      TEXT PRIMARY KEY,
            game_name    TEXT NOT NULL,
            description  TEXT,
            image_data   TEXT,
            genres       TEXT,
            first_date   TEXT,
            last_updated TEXT NOT NULL
        )
    """)

    gsm_game_cols = [r[1] for r in con.execute("PRAGMA table_info(gsm_games)").fetchall()]
    for col_name, col_def in [
        ("track",         "INTEGER NOT NULL DEFAULT 0"),
        ("count_as_time", "INTEGER NOT NULL DEFAULT 0"),
        ("char_count",    "INTEGER NOT NULL DEFAULT 0"),
    ]:
        if col_name not in gsm_game_cols:
            con.execute(f"ALTER TABLE gsm_games ADD COLUMN {col_name} {col_def}")

    # Backfill: any game that already has GSM sessions in the tracker should be
    # marked as tracked, so the new delta path keeps refreshing it on pulls.
    con.execute("""
        UPDATE gsm_games SET track=1
         WHERE track=0 AND game_id IN (
            SELECT DISTINCT game_id FROM sessions
             WHERE source='gsm' AND game_id IS NOT NULL AND game_id != ''
         )
    """)

    # GSM rollover attributions: when a pull happens during the rollover window,
    # we capture (chars, time, cards) for that GSM real_date so they display under
    # the rollover_date instead of source_date. Keyed PER GAME (game_id in the PK):
    # a displacement belongs to the specific game that was being read at pull time,
    # so a *different* game read later on the same real date can't inherit or clobber
    # it. Without game_id, reading game A pre-rollover then game B post-rollover
    # deducted A's displacement off B's row (zeroing B) and stranded A — see the
    # multi-game section of CLAUDE.md.
    con.execute("""
        CREATE TABLE IF NOT EXISTS gsm_rollover_attributions (
            rollover_date TEXT NOT NULL,
            source_date   TEXT NOT NULL,
            game_id       TEXT NOT NULL DEFAULT '',
            chars         INTEGER NOT NULL DEFAULT 0,
            time_seconds  REAL    NOT NULL DEFAULT 0,
            cards         INTEGER NOT NULL DEFAULT 0,
            updated_at    TEXT    NOT NULL,
            PRIMARY KEY (rollover_date, source_date, game_id)
        )
    """)

    # Migrate the pre-game_id shape (PK was (rollover_date, source_date)). Rebuild
    # with game_id in the PK, backfilling each old row's game_id from the GSM
    # session row that lived on its source_date. Under the old model there was one
    # GSM row per real date (the pull path delete-then-inserted by date alone), so
    # that lookup is unambiguous for historical data; rows with no surviving source
    # row backfill to '' and behave exactly as before (game-agnostic net-per-day
    # math is unchanged by the added column).
    attr_cols = [r[1] for r in con.execute("PRAGMA table_info(gsm_rollover_attributions)").fetchall()]
    if "game_id" not in attr_cols:
        con.execute("""
            CREATE TABLE gsm_rollover_attributions_new (
                rollover_date TEXT NOT NULL,
                source_date   TEXT NOT NULL,
                game_id       TEXT NOT NULL DEFAULT '',
                chars         INTEGER NOT NULL DEFAULT 0,
                time_seconds  REAL    NOT NULL DEFAULT 0,
                cards         INTEGER NOT NULL DEFAULT 0,
                updated_at    TEXT    NOT NULL,
                PRIMARY KEY (rollover_date, source_date, game_id)
            )
        """)
        con.execute("""
            INSERT INTO gsm_rollover_attributions_new
              (rollover_date, source_date, game_id, chars, time_seconds, cards, updated_at)
            SELECT a.rollover_date, a.source_date,
                   COALESCE((SELECT s.game_id FROM sessions s
                             WHERE s.source='gsm' AND s.session_date=a.source_date
                               AND s.game_id IS NOT NULL AND s.game_id<>''
                             ORDER BY s.ingested_at DESC LIMIT 1), ''),
                   a.chars, a.time_seconds, a.cards, a.updated_at
            FROM gsm_rollover_attributions a
        """)
        con.execute("DROP TABLE gsm_rollover_attributions")
        con.execute("ALTER TABLE gsm_rollover_attributions_new "
                    "RENAME TO gsm_rollover_attributions")

    # Per-sitting evidence from GSM's /api/today-stats. This is the INPUT the
    # attribution writer above has always been missing: GSM's other surfaces
    # (/api/stats, gsm.db's game_daily_rollup) are real-calendar only, so the
    # live pull could only snapshot a whole day's total and guess how much of it
    # belonged to the previous logical day. today-stats reports each sitting with
    # start/end timestamps, which makes that split a computation instead.
    #
    # `logical_date` is computed ONCE at ingest and stored, never re-derived on
    # read. Two reasons: a DST shift would otherwise silently re-bucket a stored
    # sitting, and changing rollover_hour would retroactively rewrite history as
    # a side effect of a read. Re-bucketing should be a deliberate migration.
    #
    # PK is (game_id, start_ts) — today-stats returns one entry per sitting and
    # the same game can legitimately appear twice in a window, so the date alone
    # is not a key.
    con.execute("""
        CREATE TABLE IF NOT EXISTS gsm_session_evidence (
            game_id      TEXT NOT NULL DEFAULT '',
            start_ts     REAL NOT NULL,
            end_ts       REAL,
            real_date    TEXT NOT NULL,
            logical_date TEXT NOT NULL,
            chars        INTEGER NOT NULL DEFAULT 0,
            secs         REAL    NOT NULL DEFAULT 0,
            lines        INTEGER NOT NULL DEFAULT 0,
            updated_at   TEXT    NOT NULL,
            PRIMARY KEY (game_id, start_ts)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_evidence_real_date "
                "ON gsm_session_evidence(real_date)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_evidence_logical_date "
                "ON gsm_session_evidence(logical_date)")

    # Manual time correction overlay, keyed by (DISPLAY date, game_id). secs_delta
    # is signed; negative shaves dead/AFK time GSM stranded on a specific game that
    # day. Applied at read time alongside GSM rollover attribution (see CLAUDE.md),
    # so it survives GSM re-ingests that rewrite the underlying session rows. The
    # first cut of this table was day-level (PRIMARY KEY (date), no game_id); drop
    # that obsolete shape so the per-game schema below takes effect (the feature is
    # new — any early test value is simply re-entered via the per-game UI).
    if con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                   "AND name='manual_time_adjust'").fetchone():
        mta_cols = [r[1] for r in con.execute("PRAGMA table_info(manual_time_adjust)")]
        if "game_id" not in mta_cols:
            con.execute("DROP TABLE manual_time_adjust")
    con.execute("""
        CREATE TABLE IF NOT EXISTS manual_time_adjust (
            date        TEXT NOT NULL,
            game_id     TEXT NOT NULL,
            secs_delta  REAL NOT NULL DEFAULT 0,
            note        TEXT,
            updated_at  TEXT NOT NULL,
            PRIMARY KEY (date, game_id)
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS title_aliases (
            original_title TEXT PRIMARY KEY,
            display_title  TEXT NOT NULL,
            updated_at     TEXT NOT NULL
        )
    """)

    # Audit log for GSM reconciliation that refused to overwrite an existing
    # session row because the rollup value would have zeroed it out. Surfaced
    # in the UI so the user can decide whether to apply, ignore, or investigate.
    con.execute("""
        CREATE TABLE IF NOT EXISTS gsm_sync_anomalies (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            detected_at    TEXT NOT NULL,
            game_id        TEXT NOT NULL,
            game_name      TEXT,
            session_date   TEXT NOT NULL,
            existing_chars INTEGER NOT NULL DEFAULT 0,
            existing_time  REAL    NOT NULL DEFAULT 0,
            rollup_chars   INTEGER NOT NULL DEFAULT 0,
            rollup_time    REAL    NOT NULL DEFAULT 0,
            acknowledged   INTEGER NOT NULL DEFAULT 0
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS book_covers (
            title      TEXT PRIMARY KEY,
            image_data TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS custom_categories (
            name       TEXT PRIMARY KEY,
            color      TEXT NOT NULL DEFAULT '#6B6B8A',
            created_at TEXT NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS dev_notes (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            body       TEXT NOT NULL,
            created_at TEXT NOT NULL,
            importance INTEGER NOT NULL DEFAULT 0,
            tab_id     INTEGER
        )
    """)
    dev_cols = [r[1] for r in con.execute("PRAGMA table_info(dev_notes)").fetchall()]
    if "importance" not in dev_cols:
        con.execute("ALTER TABLE dev_notes ADD COLUMN importance INTEGER NOT NULL DEFAULT 0")
    if "tab_id" not in dev_cols:
        con.execute("ALTER TABLE dev_notes ADD COLUMN tab_id INTEGER")
    # User-defined note tabs (bugs / ideas / whatever the user names them).
    con.execute("""
        CREATE TABLE IF NOT EXISTS dev_tabs (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            position   INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS series (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT,
            created_at TEXT NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS series_members (
            series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
            title     TEXT NOT NULL,
            position  INTEGER NOT NULL DEFAULT 0,
            added_at  TEXT NOT NULL,
            PRIMARY KEY (series_id, title)
        )
    """)

    # Milestones: subdivisions of a single media item (e.g. trilogy parts, arcs).
    # Bounds are stored in native unit ('hours' or 'chars'); empties resolve at
    # query time. Each milestone slices the parent's session history.
    con.execute("""
        CREATE TABLE IF NOT EXISTS milestones (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            title      TEXT NOT NULL,
            name       TEXT NOT NULL,
            unit       TEXT NOT NULL,
            start_val  REAL,
            end_val    REAL,
            position   INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_milestones_title ON milestones(title)")

    # Per-milestone display color (hex). Added late; backfilled from the palette
    # by position so existing milestones get distinct defaults on next list.
    milestone_cols = [r[1] for r in con.execute("PRAGMA table_info(milestones)").fetchall()]
    if "color" not in milestone_cols:
        con.execute("ALTER TABLE milestones ADD COLUMN color TEXT")

    # Manual ordering of media-grid cards. key = "t:<title>" for individual
    # titles, "s:<series_id>" for series stacks. Items not present fall back
    # to the default sort (series first, then titles by total_secs DESC).
    con.execute("""
        CREATE TABLE IF NOT EXISTS media_card_order (
            key        TEXT PRIMARY KEY,
            position   INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    # Media entries the user has declared finished ("Complete game"): presence
    # of a row = complete. Keyed by title like title_aliases/book_covers so it
    # survives GSM re-ingests (which churn session rows but keep titles). It is
    # a display-only flag — the completion bar's denominator becomes the chars
    # actually read instead of GSM's game length, pinning the bar at 100%.
    con.execute("""
        CREATE TABLE IF NOT EXISTS media_completions (
            title        TEXT PRIMARY KEY,
            completed_at TEXT NOT NULL
        )
    """)

    # The other two media statuses, On hold and Dropped. In progress is the
    # ABSENCE of any status row, so every title from every import path starts
    # there with nothing written; Completed stays in media_completions above,
    # which the catalog and the completion bar already read. The setter keeps a
    # title in at most one of the two tables. chars/secs_at_set snapshot the
    # title's raw totals so new reading can resume an on-hold title on read —
    # see the "Media status" section of CLAUDE.md.
    con.execute("""
        CREATE TABLE IF NOT EXISTS media_status (
            title        TEXT PRIMARY KEY,
            status       TEXT NOT NULL CHECK (status IN ('on_hold', 'dropped')),
            set_at       TEXT NOT NULL,
            chars_at_set INTEGER NOT NULL DEFAULT 0,
            secs_at_set  REAL    NOT NULL DEFAULT 0
        )
    """)

    # Media whose character counts the user has declared unrepresentative
    # ("Don't count chars"): presence of a row = excluded. Same title-keyed,
    # display-only pattern as media_completions above — it survives GSM
    # re-ingests (which churn session rows but keep titles) and never mutates
    # `sessions`, so toggling it is instant, retroactive and reversible.
    #
    # It suppresses the title's chars in GLOBAL figures only; every per-title
    # surface (detail pane, progress bar, milestones, media grid card) still
    # shows them in full. Time is untouched everywhere — only chars come out.
    # See the "Per-title chars exclusion" section of CLAUDE.md.
    con.execute("""
        CREATE TABLE IF NOT EXISTS media_chars_excluded (
            title       TEXT PRIMARY KEY,
            excluded_at TEXT NOT NULL
        )
    """)

    # User-entered total length in characters, for media GSM has no length for
    # (books, manual media) — powers the same completion bar as gsm_games
    # .char_count. When both exist the user's value wins (it's their
    # correction). Same title-keyed, display-only pattern as media_completions.
    con.execute("""
        CREATE TABLE IF NOT EXISTS media_char_counts (
            title      TEXT PRIMARY KEY,
            char_count INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    # To-read list: media the user intends to start. Purely a backlog — no chars,
    # time or dates, and no session rows — so none of the GSM attribution /
    # manual-overlay rules apply. Categories are seeded (Games/Books/Manga/Anime)
    # but user-editable, same shape as dev_tabs.
    con.execute("""
        CREATE TABLE IF NOT EXISTS toread_categories (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            position   INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS toread_items (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            title       TEXT NOT NULL,
            category_id INTEGER,
            difficulty  INTEGER,
            created_at  TEXT NOT NULL
        )
    """)

    # Enforce the GSM invariant at the DB level: exactly one GSM session row per
    # (game_id, session_date). The pull path is delete-then-insert and assumes
    # this, but pull_gsm_now() has callers outside the WAL handler's _pull_lock
    # (startup pull, tray "Pull GSM Now", JS Api.pull_gsm), so two pulls can race
    # — both DELETE today's row, then both INSERT — and leave a duplicate. This
    # partial unique index makes the second insert collide instead, so a race
    # silently keeps one row rather than double-counting the day. Partial (WHERE
    # source='gsm') so manual/ttsu rows with NULL game_id are unaffected.
    con.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_gsm_one_row_per_day
            ON sessions(game_id, session_date) WHERE source='gsm'
    """)

    # Idempotency for network-delivered sessions. A manual/stopwatch session has
    # NO natural key — two separate 30-minute Listening sessions on one day are
    # byte-identical to one logged twice — so a client that retries after a lost
    # response would double-count. ttsu needs none of this: import_ttsu_entries
    # upserts on (title, session_date), which is a real natural key.
    #
    # Partial, so the overwhelming majority of rows (locally created, client_id
    # NULL) are simply not in the index and can never collide with each other.
    # NOTE: a partial unique index REQUIRES its WHERE clause to be repeated in
    # any ON CONFLICT target — a bare `ON CONFLICT(client_id)` raises "does not
    # match any PRIMARY KEY or UNIQUE constraint". See log_manual_session.
    #
    # The safety of this rests entirely on clients minting a FRESH id per
    # session. An id reused across two genuinely different sessions silently
    # drops the second — losing data in a new way, which is the one real risk
    # here.
    con.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_client_id
            ON sessions(client_id) WHERE client_id IS NOT NULL
    """)

    con.commit()
    con.close()


# ── Settings ──────────────────────────────────────────────────────────────────
def get_setting(key, default=""):
    r = _q1("SELECT value FROM settings WHERE key=?", key) if Path(DB_PATH).exists() else None
    return r[0] if r else default

def set_setting(key, value):
    con = sqlite3.connect(DB_PATH)
    con.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)", (key, str(value)))
    con.commit()
    con.close()

# ── Total-time-log baselines ──────────────────────────────────────────────────
# Private logging aid for the "Total time log" box; see init_db. Never read by a
# stats query — only used to diff the user's externally-entered cumulative total.
def get_total_log_baseline(media_key=""):
    r = _q1(
        "SELECT base_secs, base_chars, updated_at FROM total_log_baselines WHERE media_key=?",
        media_key or "",
    ) if Path(DB_PATH).exists() else None
    if not r:
        return None
    return {"base_secs": r[0], "base_chars": int(r[1] or 0), "updated_at": r[2]}

def set_total_log_baseline(media_key, base_secs, base_chars):
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT OR REPLACE INTO total_log_baselines (media_key, base_secs, base_chars, updated_at) "
        "VALUES (?,?,?,?)",
        (media_key or "", float(base_secs or 0), int(base_chars or 0), datetime.now().isoformat()),
    )
    con.commit()
    con.close()

def get_today():
    rollover = int(get_setting("rollover_hour", "0"))
    now      = datetime.now()
    if rollover > 0 and now.hour < rollover:
        return str(date.today() - timedelta(days=1))
    return str(date.today())

def get_today_date():
    return datetime.strptime(get_today(), "%Y-%m-%d").date()


def logical_date_for(when):
    """The logical (display) date a given LOCAL timestamp belongs to.

    get_today() is exactly this evaluated at `now`; this variant exists because a
    payload that sat in the always-on inbox must be dated by when it was
    CAPTURED, not by when the desktop got around to applying it. Something logged
    at 01:00 with rollover_hour=4 belongs to the previous logical day, and that
    stays true whether it's applied a second later or the next morning.

    This is the capture-time trap: the applier must never re-decide a date the
    capturer already decided."""
    rollover = int(get_setting("rollover_hour", "0"))
    if rollover > 0 and when.hour < rollover:
        return str(when.date() - timedelta(days=1))
    return str(when.date())


def in_rollover_window():
    """True when the rollover hour shifts get_today() to the previous calendar date."""
    return get_today() != str(date.today())


def window_bounds(n=None):
    """Canonical logical-day bounds for date-ranged queries over the sessions table.

    Returns (since, today) as 'YYYY-MM-DD' strings; since is None when n is None
    (all-time). The upper bound is required because GSM imports write
    session_date at the real calendar date, which can exceed logical today
    during the rollover window — any aggregation over a fixed window must clamp
    or it will leak future-dated rows."""
    today = get_today_date().isoformat()
    since = None if n is None else (get_today_date() - timedelta(days=n - 1)).isoformat()
    return since, today


def upsert_gsm_attribution(rollover_date, source_date, game_id, chars, time_seconds, cards):
    """Record (or refresh) chars/time/cards from GSM source_date that should display under rollover_date.
    Keyed per game so a later pull of a *different* game on the same source_date can't
    overwrite this displacement. Called only when pulling during the rollover window."""
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        INSERT INTO gsm_rollover_attributions
          (rollover_date, source_date, game_id, chars, time_seconds, cards, updated_at)
        VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(rollover_date, source_date, game_id) DO UPDATE SET
          chars=excluded.chars,
          time_seconds=excluded.time_seconds,
          cards=excluded.cards,
          updated_at=excluded.updated_at
    """, (rollover_date, source_date, game_id or '', int(chars), float(time_seconds),
          int(cards), datetime.now().isoformat()))
    con.commit()
    con.close()


def refresh_gsm_attribution_tail(rollover_date, source_date, game_id, chars, time_seconds, cards):
    """Tail-settle refresh of an EXISTING attribution row, used when a post-rollover
    settle pull finds GSM has flushed additional tail time for pre-rollover reading.

    Matched per game: only the row for THIS game_id is refreshed. A post-rollover
    pull of a different game finds no matching row and no-ops (its reading correctly
    stays on today), so it can't graft the prior game's displacement onto itself.

    Guard: chars must not exceed what's already stored. If they grew, real new
    reading has happened post-rollover and the snapshot must not absorb it.
    Returns True if the row was refreshed, False otherwise."""
    con = sqlite3.connect(DB_PATH)
    row = con.execute(
        "SELECT chars, time_seconds, cards FROM gsm_rollover_attributions "
        "WHERE rollover_date=? AND source_date=? AND game_id=?",
        (rollover_date, source_date, game_id or ''),
    ).fetchone()
    if row is None:
        con.close()
        return False
    if int(chars) > row[0]:
        con.close()
        return False
    con.execute(
        "UPDATE gsm_rollover_attributions SET time_seconds=?, cards=?, updated_at=? "
        "WHERE rollover_date=? AND source_date=? AND game_id=?",
        (float(time_seconds), int(cards), datetime.now().isoformat(),
         rollover_date, source_date, game_id or ''),
    )
    con.commit()
    con.close()
    return True


def get_rollover_attribution(game_id, source_date):
    """Current rollover displacement moving this GSM game's reading from source_date
    to the previous logical day (source_date - 1). Returns {chars, minutes} — the
    amount currently shown on the previous day (0/0 if none). Backs the per-row
    rollover-edit control."""
    roll = (date.fromisoformat(source_date) - timedelta(days=1)).isoformat()
    r = _q1("SELECT chars, time_seconds FROM gsm_rollover_attributions "
            "WHERE rollover_date=? AND source_date=? AND game_id=?",
            roll, source_date, game_id or '')
    if not r:
        return {"chars": 0, "minutes": 0}
    return {"chars": int(r[0] or 0), "minutes": round(float(r[1] or 0) / 60.0, 2)}


def set_rollover_attribution(game_id, source_date, chars, minutes):
    """Manually set how much of a GSM game's reading on source_date belongs to the
    previous logical day (source_date - 1) — the rollover displacement. This is the
    same row the live pull captures automatically during the rollover window; the
    control exists for cases it missed (app closed at the rollover hour, or data
    corrected after the fact).

    Clamped to the row's own raw totals so a displacement never exceeds what was
    read (mirrors the _sync_rollover_attribution_to invariant). Setting both to 0
    clears the displacement (deletes the row). Returns the applied {chars, minutes}."""
    gid   = game_id or ''
    roll  = (date.fromisoformat(source_date) - timedelta(days=1)).isoformat()
    chars = max(0, int(chars or 0))
    secs  = max(0.0, float(minutes or 0) * 60.0)
    # Clamp to the raw session totals when the source row exists (the attribution is
    # an overlay and never mutates sessions, so chars_read is the true ceiling).
    row = _q1("SELECT chars_read, time_seconds FROM sessions "
              "WHERE source='gsm' AND game_id=? AND session_date=?", gid, source_date)
    if row:
        chars = min(chars, int(row[0] or 0))
        secs  = min(secs, float(row[1] or 0))
    con = sqlite3.connect(DB_PATH)
    if chars <= 0 and secs <= 0:
        con.execute("DELETE FROM gsm_rollover_attributions "
                    "WHERE rollover_date=? AND source_date=? AND game_id=?",
                    (roll, source_date, gid))
    else:
        con.execute("""
            INSERT INTO gsm_rollover_attributions
              (rollover_date, source_date, game_id, chars, time_seconds, cards, updated_at)
            VALUES (?,?,?,?,?,0,?)
            ON CONFLICT(rollover_date, source_date, game_id) DO UPDATE SET
              chars=excluded.chars, time_seconds=excluded.time_seconds,
              cards=excluded.cards, updated_at=excluded.updated_at
        """, (roll, source_date, gid, chars, secs, datetime.now().isoformat()))
    con.commit()
    con.close()
    return {"chars": chars, "minutes": round(secs / 60.0, 2)}


# ── GSM per-sitting evidence (/api/today-stats) ───────────────────────────────
# Shadow-phase plumbing for the per-sitting evidence work. NOTHING here feeds a
# display path yet. Evidence is recorded and compared against what the snapshot writer
# produced, so the Phase 2 cut-over rests on observed data rather than a guess —
# in particular whether GSM's measured per-sitting seconds agree with the time
# the live pull derives as chars ÷ speed.

def replace_gsm_evidence(rows):
    """Record per-sitting evidence, replacing everything from the payload's own
    earliest sitting forward.

    The replacement floor is min(start_ts) across `rows` — the span GSM is
    currently claiming authority over. Evidence older than that is never touched,
    which is what lets us ignore GSM's own rollover-hour setting entirely: we
    overwrite exactly what GSM just re-reported and keep whatever has since aged
    out of its window. GSM merging or re-timing sittings inside the window is
    handled; nothing outside it can be clobbered.

    Known limit: if GSM deletes the EARLIEST sitting of a window, the floor moves
    later and that stale row survives. Accepted — it fails toward keeping data,
    and the attribution clamp bounds what a stale row can do.

    Returns the number of rows written."""
    rows = list(rows or [])
    if not rows:
        return 0                      # empty payload deletes nothing
    floor = min(float(r["start_ts"]) for r in rows)
    now   = datetime.now().isoformat()
    con   = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM gsm_session_evidence WHERE start_ts >= ?", (floor,))
    con.executemany("""
        INSERT OR REPLACE INTO gsm_session_evidence
          (game_id, start_ts, end_ts, real_date, logical_date,
           chars, secs, lines, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, [
        (r.get("game_id") or "", float(r["start_ts"]),
         float(r["end_ts"]) if r.get("end_ts") else None,
         r["real_date"], r["logical_date"],
         int(r.get("chars") or 0), float(r.get("secs") or 0),
         int(r.get("lines") or 0), now)
        for r in rows
    ])
    con.commit()
    con.close()
    return len(rows)


def get_gsm_evidence_attributions():
    """{(rollover_date, source_date, game_id): (chars, secs)} implied by evidence.

    Exactly the shape gsm_rollover_attributions stores — that correspondence is
    the whole design: Phase 2 writes this map into that table and every existing
    read path keeps working untouched. Only sittings whose logical date differs
    from their real date are a displacement; the rest are no-ops by definition."""
    con  = sqlite3.connect(DB_PATH)
    rows = con.execute("""
        SELECT logical_date, real_date, game_id,
               COALESCE(SUM(chars),0), COALESCE(SUM(secs),0)
        FROM gsm_session_evidence
        WHERE logical_date <> real_date
        GROUP BY logical_date, real_date, game_id
    """).fetchall()
    con.close()
    return {(ld, rd, g): (int(c or 0), float(s or 0)) for ld, rd, g, c, s in rows}


def get_gsm_evidence_day_totals():
    """{(real_date, game_id): (chars, secs, sittings)} — evidence rolled up to the
    real calendar date, which is the grain the sessions table stores."""
    con  = sqlite3.connect(DB_PATH)
    rows = con.execute("""
        SELECT real_date, game_id, COALESCE(SUM(chars),0),
               COALESCE(SUM(secs),0), COUNT(*)
        FROM gsm_session_evidence
        GROUP BY real_date, game_id
    """).fetchall()
    con.close()
    return {(d, g): (int(c or 0), float(s or 0), int(n or 0))
            for d, g, c, s, n in rows}


def get_gsm_evidence_report():
    """Shadow-phase comparison: what the snapshot writer recorded vs what the
    per-sitting evidence says it should have been. One entry per (real_date,
    game_id) that has evidence, newest first.

    `complete` is the load-bearing field. Characters are reported unambiguously
    by both sources, so evidence chars == the stored row's chars means evidence
    saw the whole day and its measured seconds can be trusted for that date. When
    it's false, evidence is partial: it can only ever UNDER-attribute, which is
    the current behaviour, never a new failure.

    `secs_delta` is measured-minus-stored on complete days — the number that
    answers whether GSM's per-sitting seconds agree with chars ÷ speed."""
    ev_days = get_gsm_evidence_day_totals()
    if not ev_days:
        return []
    ev_attr = get_gsm_evidence_attributions()

    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT session_date, COALESCE(game_id,''), chars_read, time_seconds, title "
        "FROM sessions WHERE source='gsm'"
    ).fetchall()
    stored_attr = {
        (rd, sd, g): (int(c or 0), float(s or 0))
        for rd, sd, g, c, s in con.execute(
            "SELECT rollover_date, source_date, game_id, chars, time_seconds "
            "FROM gsm_rollover_attributions WHERE rollover_date <> source_date"
        ).fetchall()
    }
    # Evidence can name a game the sessions table hasn't got a row for yet (a
    # game read today but not yet pulled), so fall back to gsm_games rather than
    # showing a bare UUID in the readout.
    names = {g: n for g, n in con.execute(
        "SELECT game_id, game_name FROM gsm_games").fetchall()}
    con.close()
    sess = {(d, g): (int(c or 0), float(s or 0), t) for d, g, c, s, t in rows}

    out = []
    for (d, g), (ev_c, ev_s, n) in ev_days.items():
        row_c, row_s, title = sess.get((d, g), (0, 0.0, None))
        # Displacements OUT of this real date, both as recorded and as implied.
        st_c = st_s = 0
        for (rd, sd, gg), (c, s) in stored_attr.items():
            if sd == d and gg == g:
                st_c += c; st_s += s
        iv_c = iv_s = 0
        for (rd, sd, gg), (c, s) in ev_attr.items():
            if sd == d and gg == g:
                iv_c += c; iv_s += s
        complete = (ev_c == row_c)
        out.append({
            "real_date":    d,
            "game_id":      g,
            "title":        title or names.get(g) or g or "(unknown)",
            "sittings":     n,
            "row_chars":    row_c,
            "row_secs":     round(row_s, 1),
            "ev_chars":     ev_c,
            "ev_secs":      round(ev_s, 1),
            "complete":     complete,
            "secs_delta":   round(ev_s - row_s, 1) if complete else None,
            # Inferred, not stored: if evidence covers the day and the row's time
            # already equals the measured figure, the live pull used it. Saves a
            # sessions column for a purely diagnostic readout.
            "time_source":  ("measured" if complete and abs(ev_s - row_s) <= 1.0
                             else "derived"),
            "attr_chars_stored":  st_c,
            "attr_chars_implied": iv_c,
            "attr_secs_stored":   round(st_s, 1),
            "attr_secs_implied":  round(iv_s, 1),
            "agrees": st_c == iv_c and abs(st_s - iv_s) <= 1.0,
        })
    out.sort(key=lambda r: (r["real_date"], r["title"]), reverse=True)
    return out


def get_gsm_day_adjustment(d, drop_excluded_secs=False):
    """Return (chars, time_seconds, cards) net adjustment to apply to date d's GSM totals.
    Adds attributions where rollover_date=d (chars belonging to d from another source_date),
    subtracts attributions where source_date=d (chars belonging elsewhere).

    Chars-excluded titles (see `_counted_chars`) contribute no CHARS here: the raw
    per-day sum already zeroes them, so letting their displacement through the
    delta would leak them straight back in. Their SECONDS still count, because
    the exclusion is about chars only — except for the reading-speed basis, which
    drops such a title from both sides of the ratio and passes
    `drop_excluded_secs=True` to get the same treatment out of this helper."""
    excl = _chars_excluded_game_ids()
    con = sqlite3.connect(DB_PATH)

    def _split(where, params):
        """(chars, secs, cards) for one side, partitioned by exclusion."""
        rows = con.execute(
            "SELECT game_id, COALESCE(SUM(chars),0), COALESCE(SUM(time_seconds),0), "
            "COALESCE(SUM(cards),0) FROM gsm_rollover_attributions "
            f"WHERE {where} GROUP BY game_id", params).fetchall()
        c, t, k = 0, 0.0, 0     # keep chars/cards integral, as SUM() returned
        for gid, ch, sec, cd in rows:
            if gid in excl:
                if not drop_excluded_secs:
                    t += sec
                continue
            c += ch; t += sec; k += cd
        return (c, t, k)

    add = _split("rollover_date=? AND source_date<>?", (d, d))
    sub = _split("source_date=? AND rollover_date<>?", (d, d))
    man_sql, man_params = (
        "SELECT COALESCE(SUM(secs_delta),0) FROM manual_time_adjust WHERE date=?", [d])
    if drop_excluded_secs and excl:
        man_sql += f" AND game_id NOT IN ({','.join('?' * len(excl))})"
        man_params += sorted(excl)
    man = con.execute(man_sql, man_params).fetchone()
    con.close()
    man_secs = float(man[0]) if man else 0.0
    return (add[0] - sub[0], add[1] - sub[1] + man_secs, add[2] - sub[2])


def get_gsm_day_adjustments(drop_excluded_secs=False):
    """Batch form of get_gsm_day_adjustment: {date: (chars, time_seconds, cards)}
    net adjustment for every date a GSM rollover displacement touches.

    One table scan instead of two queries per day. The per-day form opens a
    fresh SQLite connection on each call, so any loop over a date range (the
    Stats "All" range loops over every calendar day of history, several times
    over) churned thousands of connections — the dominant cost there. The math
    is identical: each displacement row (rollover_date<>source_date) ADDS its
    chars/time/cards to rollover_date and SUBTRACTS them from source_date,
    exactly mirroring get_gsm_day_adjustment's add/sub split. Dates absent from
    the returned dict have a zero adjustment; callers default with
    `adj.get(d, (0, 0, 0))`."""
    excl = _chars_excluded_game_ids()
    con  = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT rollover_date, source_date, game_id, chars, time_seconds, cards "
        "FROM gsm_rollover_attributions WHERE rollover_date<>source_date"
    ).fetchall()
    con.close()
    adj = {}
    for rd, sd, gid, ch, sec, cd in rows:
        # A chars-excluded title contributes no chars (the raw per-day sums it is
        # added to have already zeroed them, so passing the displacement through
        # would put them back), but its time still moves — the exclusion is about
        # chars only. drop_excluded_secs=True suppresses the time too, for the
        # reading-speed basis, which drops such a title from both sides.
        if gid in excl:
            if drop_excluded_secs:
                continue
            ch = cd = 0
        c, s, k = adj.get(rd, (0, 0, 0))
        adj[rd] = (c + ch, s + sec, k + cd)
        c, s, k = adj.get(sd, (0, 0, 0))
        adj[sd] = (c - ch, s - sec, k - cd)
    # Fold in the manual overlay (summed across games per date) so every
    # net-per-day consumer picks it up for free (this helper is the chokepoint —
    # see CLAUDE.md). Manual edits only touch time, never chars/cards.
    for d, secs in get_manual_time_adjusts_by_day(
            skip_games=excl if drop_excluded_secs else None).items():
        c, s, k = adj.get(d, (0, 0, 0))
        adj[d] = (c, s + secs, k)
    return adj


def get_manual_time_adjusts_by_day(skip_games=None):
    """{date: summed secs_delta} across all games — the day-level rollup used by
    net-per-day consumers (aggregates don't care which game was shaved).

    `skip_games` omits those game_ids entirely. Used by the reading-speed basis,
    which drops a chars-excluded title's rows from both sides of the ratio: its
    seconds were never in the denominator, so its shave must not come off one."""
    sql = ("SELECT date, COALESCE(SUM(secs_delta),0) FROM manual_time_adjust "
           "WHERE secs_delta <> 0")
    params = []
    if skip_games:
        params = sorted(skip_games)
        sql += f" AND game_id NOT IN ({','.join('?' * len(params))})"
    sql += " GROUP BY date"
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(sql, params).fetchall()
    con.close()
    return {d: s for d, s in rows}


def get_manual_time_adjusts_all():
    """{(date, game_id): secs_delta} for every live override — used by the per-row
    paths to shave the specific game's row rather than draining in order."""
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT date, game_id, secs_delta FROM manual_time_adjust WHERE secs_delta <> 0"
    ).fetchall()
    con.close()
    return {(d, g): s for d, g, s in rows}


def get_manual_time_adjusts_for_date(d):
    """{game_id: secs_delta} for one display date (for the dashboard row indicator)."""
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT game_id, secs_delta FROM manual_time_adjust WHERE date=? AND secs_delta<>0",
        (d,)
    ).fetchall()
    con.close()
    return {g: s for g, s in rows}


def get_manual_time_adjust(d, game_id):
    """Signed secs_delta for one (date, game_id) (0 if none)."""
    con = sqlite3.connect(DB_PATH)
    row = con.execute(
        "SELECT secs_delta FROM manual_time_adjust WHERE date=? AND game_id=?",
        (d, game_id)
    ).fetchone()
    con.close()
    return float(row[0]) if row else 0.0


def set_manual_time_adjust(d, game_id, secs_delta, note=None):
    """Upsert a manual per-game time adjustment. secs_delta is signed seconds.
    A zero delta deletes the row so the table only holds live overrides."""
    con = sqlite3.connect(DB_PATH)
    if not secs_delta:
        con.execute("DELETE FROM manual_time_adjust WHERE date=? AND game_id=?",
                    (d, game_id))
    else:
        con.execute("""
            INSERT INTO manual_time_adjust (date, game_id, secs_delta, note, updated_at)
            VALUES (?,?,?,?,?)
            ON CONFLICT(date, game_id) DO UPDATE SET
              secs_delta=excluded.secs_delta,
              note=excluded.note,
              updated_at=excluded.updated_at
        """, (d, game_id, float(secs_delta), note, datetime.now().isoformat()))
    con.commit()
    con.close()


def _manual_secs_sum(since=None):
    """Total signed manual time delta over [since, ∞) (all-time if since is None).
    Used to keep reading-speed denominators and the all-time total consistent with
    the per-day overlay applied everywhere else."""
    con = sqlite3.connect(DB_PATH)
    if since:
        row = con.execute(
            "SELECT COALESCE(SUM(secs_delta),0) FROM manual_time_adjust WHERE date>=?",
            (since,)).fetchone()
    else:
        row = con.execute(
            "SELECT COALESCE(SUM(secs_delta),0) FROM manual_time_adjust").fetchone()
    con.close()
    return float(row[0]) if row else 0.0


def get_manual_secs_by_title():
    """{title: summed secs_delta} for per-title TOTALS (media grid, top titles).

    Only the manual overlay matters for an all-time title total: GSM rollover
    attribution merely relabels which day a game's time displays on — both ends of
    a displacement belong to the same title, so it nets to zero across the title's
    own days. A manual shave is a true reduction, so it must be subtracted. Maps
    each shave's game_id to its title via the game's sessions (one title per game)."""
    rows = _q(
        "SELECT s.title, COALESCE(SUM(m.secs_delta),0) "
        "FROM manual_time_adjust m "
        "JOIN (SELECT game_id, MAX(title) AS title FROM sessions "
        "      WHERE source='gsm' AND game_id IS NOT NULL GROUP BY game_id) s "
        "  ON s.game_id = m.game_id "
        "WHERE m.secs_delta <> 0 GROUP BY s.title"
    )
    return {t: s for t, s in rows}


# ── Ingestion ─────────────────────────────────────────────────────────────────
def insert_manual_session(atype, minutes, title, session_date, chars=0):
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        INSERT INTO sessions
          (source,title,activity_type,session_date,chars_read,lines_read,time_seconds,ingested_at)
        VALUES (?,?,?,?,?,?,?,?)
    """, ("manual", title or "", atype, session_date, int(chars or 0), 0,
          minutes * 60, datetime.now().isoformat()))
    con.commit()
    con.close()

def create_manual_media(title, atype, minutes, session_date, chars=0):
    """Create a hand-added media entry. Same shape as insert_manual_session but with
    source='manual_media' so the title surfaces on the media grid — quick-log
    source='manual' rows are deliberately hidden there (see get_media_stats and the
    grid filter in ui.js). A title is required (an untitled media card is meaningless)."""
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        INSERT INTO sessions
          (source,title,activity_type,session_date,chars_read,lines_read,time_seconds,ingested_at)
        VALUES (?,?,?,?,?,?,?,?)
    """, ("manual_media", title, atype, session_date, int(chars or 0), 0,
          minutes * 60, datetime.now().isoformat()))
    con.commit()
    con.close()

def update_manual_session(session_id, atype, minutes, title, session_date, chars=0):
    """Edit an existing hand-entered row in place. Guarded to the manual sources so
    GSM/ttsu/anki rows (which are re-ingested, not hand-edited) can't be clobbered.
    'manual_media' is included so an Add Media seed row stays editable via the pencil.
    Returns the number of rows changed (0 = id missing or not a manual entry)."""
    con = sqlite3.connect(DB_PATH)
    cur = con.execute("""
        UPDATE sessions
        SET activity_type=?, title=?, session_date=?, chars_read=?, time_seconds=?
        WHERE id=? AND source IN ('manual','manual_media')
    """, (atype, title or "", session_date, int(chars or 0), float(minutes) * 60, int(session_id)))
    con.commit()
    changed = cur.rowcount
    con.close()
    return changed

def import_csv_file(fp):
    imported = skipped = 0
    try:
        con = sqlite3.connect(DB_PATH)
        for row in csv.DictReader(open(fp, encoding="utf-8-sig")):
            try:
                ms = row.get("Time (minutes)", "").strip()
                ds = row.get("Date", "").strip()
                if not ms or not ds:
                    skipped += 1
                    continue
                datetime.strptime(ds, "%Y-%m-%d")
                con.execute("""
                    INSERT INTO sessions
                      (source,title,activity_type,session_date,
                       chars_read,lines_read,time_seconds,ingested_at)
                    VALUES (?,?,?,?,?,?,?,?)
                """, (
                    "csv",
                    row.get("Activity", "").strip(),
                    row.get("Activity Type", "Reading").strip() or "Reading",
                    ds, 0, 0, float(ms) * 60, datetime.now().isoformat()
                ))
                imported += 1
            except Exception:
                skipped += 1
        con.commit()
        con.close()
    except Exception as e:
        print(f"[csv] {e}")
    return imported, skipped

# ── DB helpers ────────────────────────────────────────────────────────────────
def _q(sql, *args):
    con = sqlite3.connect(DB_PATH)
    r   = con.execute(sql, args).fetchall()
    con.close()
    return r

def _q1(sql, *args):
    con = sqlite3.connect(DB_PATH)
    r   = con.execute(sql, args).fetchone()
    con.close()
    return r

def _get_aliases():
    """Return {original_title: display_title} for all user-set aliases."""
    if not Path(DB_PATH).exists():
        return {}
    rows = _q("SELECT original_title, display_title FROM title_aliases")
    return {r[0]: r[1] for r in rows}


# ── Per-title chars exclusion ─────────────────────────────────────────────────
# The user can mark a title's character counts unrepresentative (a game whose
# text hooks catch a fraction of what's actually read). Its chars then drop out
# of every GLOBAL figure while staying intact on every per-title surface. Time
# is never affected — only chars. See CLAUDE.md.

def _counted_chars(alias=""):
    """SQL expression for chars_read with excluded titles zeroed.

    Drop-in replacement for a bare `chars_read` inside any global aggregate,
    mirroring the `CASE WHEN time_excluded ... THEN time_seconds ELSE 0 END`
    idiom already used for time. Keeping it as one expression is deliberate:
    the exclusion is a cross-cutting concern like GSM rollover attribution, and
    the way it stays consistent is that every global chars sum spells it the
    same way. `alias` is the table alias when the query joins (e.g. "s")."""
    p = f"{alias}." if alias else ""
    return (f"CASE WHEN {p}title IN (SELECT title FROM media_chars_excluded) "
            f"THEN 0 ELSE {p}chars_read END")


def get_chars_excluded_titles():
    """Set of raw session titles excluded from global char figures."""
    if not Path(DB_PATH).exists():
        return set()
    return {r[0] for r in _q("SELECT title FROM media_chars_excluded")}


def _chars_excluded_game_ids():
    """Set of GSM game_ids belonging to excluded titles.

    Rollover attribution and the manual overlay are keyed by game_id, not title,
    so the per-day adjustment helpers need the exclusion translated into game
    ids before they can honour it.

    Short-circuited on an empty table: the day-adjustment helpers below are
    called several times per Stats render, and the join is over `sessions.title`,
    which carries no index. With nothing excluded (the usual case) that scan
    would be pure overhead."""
    if not (_q1("SELECT 1 FROM media_chars_excluded LIMIT 1")):
        return set()
    rows = _q(
        "SELECT DISTINCT s.game_id FROM sessions s "
        "JOIN media_chars_excluded x ON x.title = s.title "
        "WHERE s.source='gsm' AND s.game_id IS NOT NULL AND s.game_id <> ''"
    )
    return {r[0] for r in rows}


def db_set_media_chars_excluded(title, excluded):
    """Toggle a title's exclusion from global char figures. Presence = excluded."""
    if not title:
        return {"ok": False, "error": "no title"}
    con = sqlite3.connect(DB_PATH)
    if excluded:
        con.execute(
            "INSERT OR REPLACE INTO media_chars_excluded (title, excluded_at) VALUES (?, ?)",
            (title, datetime.now().isoformat()))
    else:
        con.execute("DELETE FROM media_chars_excluded WHERE title=?", (title,))
    con.commit()
    con.close()
    return {"ok": True, "chars_excluded": bool(excluded)}


# ── Queries ───────────────────────────────────────────────────────────────────
def get_today_stats():
    # Today's bucket = get_today(). When rollover is active, also include sessions at
    # real calendar date — attributions between those two dates cancel out within the bucket
    # (chars stay accounted for in the listed rows). For attributions where only one of
    # rollover_date/source_date falls in the bucket, adjust per-row or synthesize phantom rows.
    today = get_today()
    real  = str(date.today())
    bucket = (today,) if today == real else (today, real)
    placeholders = ",".join("?" * len(bucket))
    rows = _q(f"""
        SELECT id,source,title,activity_type,chars_read,lines_read,time_seconds,session_date,game_id,
               COALESCE(cards_done,0)
        FROM sessions WHERE session_date IN ({placeholders})
          AND (time_excluded IS NULL OR time_excluded=0)
        ORDER BY session_date DESC, ingested_at DESC
    """, *bucket)

    # Outgoing attributions per (source_date, game_id): chars leaving a bucket date
    # toward a date outside. Keyed per game so each displacement is deducted from
    # the SAME game's row on its OWN source_date — a different game read on that
    # date (e.g. post-rollover) keeps its full total instead of eating this shave.
    out_rows = _q(
        f"SELECT source_date, game_id, COALESCE(SUM(chars),0), COALESCE(SUM(time_seconds),0) "
        f"FROM gsm_rollover_attributions WHERE source_date IN ({placeholders}) "
        f"AND rollover_date NOT IN ({placeholders}) GROUP BY source_date, game_id",
        *bucket, *bucket
    )
    out_by = {(sd, gid): (c, s) for sd, gid, c, s in out_rows}
    deducted_for = set()   # (source_date, game_id) already deducted

    result = []
    for r in rows:
        rid, src, title, atype, chars, lines, secs, sd, gid, cards = r
        key = (sd, gid)
        if src == 'gsm' and key not in deducted_for and key in out_by:
            oc, os_ = out_by[key]
            if oc or os_:
                chars = max(0, chars - int(oc))
                secs  = max(0, secs - float(os_))
                deducted_for.add(key)
        # Drop sessions whose displayed values are all zero (e.g. fully attributed-away GSM rows).
        # `cards` joins the test so an Anki row that is all cards and no time survives;
        # GSM rows carry cards_done=0, so their behaviour is unchanged.
        if chars == 0 and secs == 0 and (lines or 0) == 0 and (cards or 0) == 0:
            continue
        result.append((rid, src, title, atype, chars, lines, secs, gid, sd, cards))

    # Incoming attributions: chars coming from outside the bucket → add phantom rows,
    # per (source_date, game_id) so each phantom borrows the title of the SPECIFIC
    # game it displaced (not whichever game happens to sort first on that date).
    in_rows = _q(
        f"SELECT source_date, game_id, SUM(chars), SUM(time_seconds) "
        f"FROM gsm_rollover_attributions WHERE rollover_date IN ({placeholders}) "
        f"AND source_date NOT IN ({placeholders}) GROUP BY source_date, game_id",
        *bucket, *bucket
    )
    for sd, gid, ch, sec in in_rows:
        if (ch or 0) > 0 or (sec or 0) > 0:
            game_row = _q1(
                "SELECT title FROM sessions WHERE source='gsm' AND session_date=? AND game_id=? "
                "ORDER BY ingested_at DESC LIMIT 1", sd, gid
            )
            game_name = (game_row[0] if game_row and game_row[0] else 'GSM')
            # sd=None: phantom rows aren't a logical-day-native row, so they're
            # lowest priority for the manual shave below.
            result.append((None, 'gsm', game_name, 'Reading', int(ch or 0), 0, float(sec or 0), gid, None, 0))

    # Manual overlay: shave secs off the SPECIFIC game's row(s) for this display
    # date, so the right game absorbs the dead time (the user picks which). Tracked
    # per game so multiple rows of one game across the rollover bucket share its
    # budget; max(0,…) floors over-subtraction.
    #
    # Priority: shave the row whose session_date IS the logical day (today) first,
    # so a shave set on day D lands on D's own row — not on a post-midnight session
    # that merged into D's bucket during the rollover window. This mirrors
    # get_recent_sessions (History), keeping the dashboard and History consistent.
    # The overlay is signed. A NEGATIVE delta shaves dead time and is spread
    # across the game's rows until the budget runs out (the rollover bucket can
    # hold more than one row for a game), floored at zero per row. A POSITIVE
    # delta credits time GSM under-measured; it needs no budget-spreading and no
    # floor, so it lands whole on the highest-priority row.
    day_adj     = get_manual_time_adjusts_for_date(today)
    rem_by_game = {g: -s for g, s in day_adj.items() if s < 0}
    add_by_game = {g: s for g, s in day_adj.items() if s > 0}
    if rem_by_game or add_by_game:
        for i in sorted(range(len(result)), key=lambda i: 0 if result[i][8] == today else 1):
            rid, src, title, atype, chars, lines, secs, gid, sd, cards = result[i]
            if src != 'gsm':
                continue
            rem = rem_by_game.get(gid, 0)
            if rem > 0 and secs > 0:
                take = min(secs, rem)
                secs -= take
                rem_by_game[gid] = rem - take
            add = add_by_game.get(gid, 0)
            if add > 0:
                secs += add
                add_by_game[gid] = 0
            result[i] = (rid, src, title, atype, chars, lines, secs, gid, sd, cards)

    # Keep session_date as the trailing element: the dashboard needs each real
    # row's true source_date to target the rollover-edit control (phantom rows carry
    # sd=None and get no control). Drop rows zeroed by the shave.
    return [(rid, src, title, atype, chars, lines, secs, gid, sd, cards)
            for (rid, src, title, atype, chars, lines, secs, gid, sd, cards) in result
            if not (chars == 0 and secs == 0 and (lines or 0) == 0 and (cards or 0) == 0)]

def get_weekly_summary():
    days = [(get_today_date() - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    con  = sqlite3.connect(DB_PATH)
    adj  = get_gsm_day_adjustments()
    out  = []
    for d in days:
        chars, secs = con.execute(
            f"SELECT COALESCE(SUM({_counted_chars()}),0), "
            "COALESCE(SUM(CASE WHEN time_excluded=0 OR time_excluded IS NULL THEN time_seconds ELSE 0 END),0) "
            "FROM sessions WHERE session_date=?", (d,)).fetchone()
        adj_c, adj_t, _ = adj.get(d, (0, 0, 0))
        out.append((d, max(0, chars + adj_c), max(0, secs + adj_t)))
    con.close()
    return out

def get_all_time_totals():
    chars, lines, secs, days = _q1(f"""
        SELECT COALESCE(SUM({_counted_chars()}),0), COALESCE(SUM(lines_read),0),
               COALESCE(SUM(CASE WHEN time_excluded=0 OR time_excluded IS NULL THEN time_seconds ELSE 0 END),0),
               COUNT(DISTINCT CASE WHEN (time_excluded=0 OR time_excluded IS NULL)
                                    -- A day you only mined on: an Anki row holding
                                    -- notes added and nothing else. Not a day of
                                    -- immersion, same as the streak and consistency
                                    -- figures, which count days with time.
                                    AND NOT (COALESCE(notes_added,0)>0
                                             AND COALESCE(time_seconds,0)=0
                                             AND COALESCE(chars_read,0)=0
                                             AND COALESCE(lines_read,0)=0
                                             AND COALESCE(cards_done,0)=0)
                                   THEN session_date END)
        FROM sessions
    """)
    # GSM rollover attribution nets to zero over all-time (both endpoints are in
    # range), so it's ignored here — but the manual overlay is a TRUE reduction
    # and must be applied or the dashboard all-time total drifts from the daily
    # views (see CLAUDE.md). chars/days are unaffected (only time is shaved).
    return (chars, lines, max(0, secs + _manual_secs_sum()), days)

def get_range_totals(n):
    """(chars, secs, active_days) over the range, GSM-attribution-adjusted.
    Raw per-date sums mis-count at the window's lower edge (time displaced
    across the `since` boundary) and leak rollover-window future-dated rows;
    _adjusted_day_totals reconciles both and clamps to logical today."""
    since = None if n is None else (get_today_date() - timedelta(days=n - 1)).isoformat()
    tot = _adjusted_day_totals(since)
    chars = sum(c for c, s in tot.values())
    secs  = sum(s for c, s in tot.values())
    active = sum(1 for c, s in tot.values() if s > 0 or c > 0)
    return (chars, secs, active)

def get_prev_range_totals(n):
    """(chars, secs, active_days) for the period immediately BEFORE the current
    n-day window — the comparison basis for the Stats page's delta chips.

    Current window is [today-n+1, today]; this one is [today-2n+1, today-n], the
    same length and immediately preceding, so "+18% vs prior 30d" is like for
    like. Goes through _adjusted_day_totals, which is the shared chokepoint for
    GSM rollover attribution and the manual overlay, so it can't drift from the
    current-period number it's compared against (see CLAUDE.md).

    n=None (All) has no earlier period; returns zeros."""
    if n is None:
        return (0, 0.0, 0)
    end   = get_today_date() - timedelta(days=n)
    start = end - timedelta(days=n - 1)
    tot   = _adjusted_day_totals(start.isoformat(), end.isoformat())
    chars = sum(c for c, s in tot.values())
    secs  = sum(s for c, s in tot.values())
    active = sum(1 for c, s in tot.values() if s > 0 or c > 0)
    return (chars, secs, active)


def get_prev_range_speed_basis(n):
    """(spd_chars, spd_secs) for the previous n-day window, so the chars/hour
    delta divides the same way the displayed figure does — totals first, then
    divide. Never sessions.reading_speed."""
    if n is None:
        return (0, 0.0)
    end   = get_today_date() - timedelta(days=n)
    start = end - timedelta(days=n - 1)
    basis = get_daily_reading_speed_basis(None)
    tot_c = tot_s = 0.0
    s_iso, e_iso = start.isoformat(), end.isoformat()
    for d, (c, s) in basis.items():
        if s_iso <= d <= e_iso:
            tot_c += c
            tot_s += s
    return (tot_c, tot_s)


def get_recent_sessions(limit=30, on_date=None):
    """History's rows, newest first — or, with `on_date`, everything on that one
    display date (the day view; `limit` is ignored).

    The day view also keeps time_excluded rows, with their time zeroed: a day of
    chars-only history has real characters on it and would otherwise open empty.
    History goes on dropping them."""
    # Mirrors get_today_stats attribution handling, but generalized across every date
    # in the history window: deduct outgoing attributions from the first GSM row on
    # each date, drop fully-zeroed rows, and synthesize phantom rows for incoming
    # attributions. Over-fetch raw to absorb drops before slicing to `limit`.
    if on_date:
        raw = _q("""
            SELECT id,session_date,source,title,activity_type,chars_read,lines_read,
                   CASE WHEN time_excluded=1 THEN 0 ELSE time_seconds END,game_id,
                   COALESCE(cards_done,0)
            FROM sessions WHERE session_date=? ORDER BY ingested_at DESC
        """, on_date)
    else:
        raw = _q("""
            SELECT id,session_date,source,title,activity_type,chars_read,lines_read,time_seconds,game_id,
                   COALESCE(cards_done,0)
            FROM sessions WHERE (time_excluded IS NULL OR time_excluded=0)
            ORDER BY session_date DESC,ingested_at DESC LIMIT ?
        """, limit * 2)
        if not raw:
            return []

    by_date = {}
    for r in raw:
        by_date.setdefault(r[1], []).append(r)
    # A requested day counts even with no rows of its own: everything on it may
    # have been rolled in from the next calendar date.
    dates = [on_date] if on_date else list(by_date.keys())
    placeholders = ",".join("?" * len(dates))

    out_rows = _q(
        f"SELECT source_date, game_id, COALESCE(SUM(chars),0), COALESCE(SUM(time_seconds),0) "
        f"FROM gsm_rollover_attributions WHERE source_date IN ({placeholders}) "
        f"AND rollover_date <> source_date GROUP BY source_date, game_id",
        *dates
    )
    out_by = {(sd, gid): (c, s) for sd, gid, c, s in out_rows}

    # Pull incoming attributions that touch our window from either side, so phantom-only
    # rollover dates (where the source row was fully attributed away) still appear.
    # Keyed per (source_date, game_id) so each phantom carries its own game's title.
    in_rows = _q(
        f"SELECT rollover_date, source_date, game_id, COALESCE(SUM(chars),0), COALESCE(SUM(time_seconds),0) "
        f"FROM gsm_rollover_attributions WHERE rollover_date <> source_date "
        f"AND (source_date IN ({placeholders}) OR rollover_date IN ({placeholders})) "
        f"GROUP BY rollover_date, source_date, game_id",
        *dates, *dates
    )
    in_by_date = {}
    for rd, sd, gid, ch, sec in in_rows:
        in_by_date.setdefault(rd, []).append((sd, gid, ch, sec))

    all_dates = [on_date] if on_date else \
        sorted(set(by_date.keys()) | set(in_by_date.keys()), reverse=True)
    manual = get_manual_time_adjusts_all()   # {(date, game_id): secs_delta}

    result = []
    for d in all_dates:
        deducted = set()   # game_ids already deducted on this date
        day_rows = []
        for r in by_date.get(d, []):
            rid, sd, src, title, atype, chars, lines, secs, gid, cards = r
            key = (sd, gid)
            if src == 'gsm' and gid not in deducted and key in out_by:
                oc, os_ = out_by[key]
                if oc or os_:
                    chars = max(0, chars - int(oc))
                    secs  = max(0, secs  - float(os_))
                    deducted.add(gid)
            if chars == 0 and secs == 0 and (lines or 0) == 0 and (cards or 0) == 0:
                continue
            day_rows.append((rid, sd, src, title, atype, chars, lines, secs, gid, cards))

        for sd2, gid, ch, sec in in_by_date.get(d, []):
            if (ch or 0) <= 0 and (sec or 0) <= 0:
                continue
            game_row = _q1(
                "SELECT title FROM sessions WHERE source='gsm' AND session_date=? AND game_id=? "
                "ORDER BY ingested_at DESC LIMIT 1", sd2, gid
            )
            game_name = (game_row[0] if game_row and game_row[0] else 'GSM')
            day_rows.append((None, d, 'gsm', game_name, 'Reading', int(ch or 0), 0, float(sec or 0), gid, 0))

        # Manual overlay for display date d — adjust secs on the SPECIFIC game's
        # row(s), keeping History consistent with the per-game dashboard edit.
        # Signed: negative shaves (spread across the game's rows, floored at
        # zero), positive credits time GSM under-measured (lands whole on the
        # first row). Mirrors get_today_stats — keep the two in step or the
        # dashboard and History will disagree about which row carries the edit.
        rem_by_game = {g: -s for (dd, g), s in manual.items() if dd == d and s < 0}
        add_by_game = {g: s for (dd, g), s in manual.items() if dd == d and s > 0}
        if rem_by_game or add_by_game:
            shaved = []
            for rid, sd, src, title, atype, chars, lines, secs, gid, cards in day_rows:
                if src == 'gsm':
                    rem = rem_by_game.get(gid, 0)
                    if rem > 0 and secs > 0:
                        take = min(secs, rem)
                        secs -= take
                        rem_by_game[gid] = rem - take
                    add = add_by_game.get(gid, 0)
                    if add > 0:
                        secs += add
                        add_by_game[gid] = 0
                if chars == 0 and secs == 0 and (lines or 0) == 0 and (cards or 0) == 0:
                    continue
                shaved.append((rid, sd, src, title, atype, chars, lines, secs, gid, cards))
            day_rows = shaved

        result.extend(day_rows)

    return result if on_date else result[:limit]


def get_day_totals(d):
    """One display date's headline figures for the day view, each read off the
    map its counterpart elsewhere uses — time and characters from the Stats
    page's day totals, chars/hour from the speed basis — so opening a heatmap
    square can't show a different day than the square did. `untimed_ids` are the
    day's rows whose time is held out of every total."""
    chars, secs = _adjusted_day_totals(d, d).get(d, (0, 0))
    return {
        "chars":       chars,
        "secs":        secs,
        "cph":         _basis_cph({d: get_daily_reading_speed_basis(None).get(d, (0, 0))}),
        "cards":       get_daily_cards(None).get(d, 0),
        "untimed_ids": {r[0] for r in _q(
            "SELECT id FROM sessions WHERE session_date=? AND time_excluded=1", d)},
    }

# ── History page ────────────────────────────────────────────────────────────
# The day view, for every day: a page's rows are get_recent_sessions(on_date=…)
# and its figures come off the Stats page's day totals, so neither can drift from
# what a clicked heatmap square shows. Nothing here derives a row or a total.

def _search_key(s):
    """Case and full/half-width folded, so ＦＡＴＥ, Fate and fate all match."""
    return unicodedata.normalize("NFKC", str(s or "")).casefold()


def get_paged_titles():
    """Titles with a page of their own: the Media grid's, by the source list
    Wrapped and the timeline use. Pooled buckets (YouTube, Anki, untitled
    stopwatch rows) aren't titles."""
    ph = ",".join("?" * len(_WRAPPED_HIDDEN_SOURCES))
    return {t for (t,) in _q(
        "SELECT title FROM sessions WHERE title IS NOT NULL AND title<>'' GROUP BY title "
        "HAVING COALESCE(MAX(CASE WHEN source <> 'manual' THEN source END), 'manual') "
        f"NOT IN ({ph})", *sorted(_WRAPPED_HIDDEN_SOURCES))}


def get_history_days(before=None, count=21, query="", activity=""):
    """([(date, rows)], more): the `count` newest display dates with something on
    them, strictly before `before`, always whole days. `query` matches a title,
    its alias or its series; a filtered day holds only the rows that match."""
    _, today  = window_bounds()
    aliases   = _get_aliases()
    to_group, labels = _series_grouping()
    needle    = _search_key(query).strip()

    def hit(title, atype):
        if activity and (atype or "") != activity:
            return False
        return not needle or any(needle in _search_key(n) for n in (
            title, aliases.get(title), labels.get(to_group.get(title))))

    # Dates that might match; the overlays can still empty one, so each is
    # settled by the rows it actually shows. A rolled-in day may hold no session
    # of its own, hence the attribution dates.
    dates = {d for d, t, a in _q("SELECT DISTINCT session_date, title, activity_type FROM sessions")
             if hit(t, a)}
    g2t = _game_id_to_title()
    dates |= {d for d, gid in _q(
        "SELECT DISTINCT rollover_date, game_id FROM gsm_rollover_attributions "
        "WHERE rollover_date<>source_date") if hit(g2t.get(gid), "Reading")}

    page = []
    for d in sorted((d for d in dates if d <= today and (not before or d < before)), reverse=True):
        rows = [r for r in get_recent_sessions(on_date=d) if hit(r[3], r[4])]
        if not rows:
            continue
        if len(page) == count:
            return page, True
        page.append((d, rows))
    return page, False


def get_untimed_ids():
    """Rows whose time is held out of every total (get_day_totals, all dates)."""
    return {i for (i,) in _q("SELECT id FROM sessions WHERE time_excluded=1")}


def get_history_index():
    """What the History page needs once, whatever is scrolled to.

    months:     [{key, secs, chars, days}] newest first, summed from the Stats
                page's day totals.
    moments:    the Highlights view, newest first. A title's first reading day
                (start) and, once Completed, its last (finish) — the rule Wrapped
                uses, not the day the button was pressed. Every 100 lifetime hours
                (get_hour_blocks) and every million characters.
    activities: the types there is anything logged under."""
    tot = _adjusted_day_totals()
    months = {}
    for d, (c, s) in tot.items():
        if c > 0 or s > 0:
            m = months.setdefault(d[:7], {"key": d[:7], "secs": 0, "chars": 0, "days": 0})
            m["secs"]  += s
            m["chars"] += c
            m["days"]  += 1

    moments = []
    # Per-title rail, like the timeline: a title's own hours and characters in full.
    aliases, paged = _get_aliases(), get_paged_titles()
    to_group, labels = _series_grouping()
    completed = {t for (t,) in _q("SELECT title FROM media_completions")}
    atypes = dict(_q("SELECT title, MAX(activity_type) FROM sessions GROUP BY title"))
    for t, m in _title_daily(None, full_time=True).items():
        read = {d: cs for d, cs in m.items() if cs[0] > 0 or cs[1] >= 1}
        if t not in paged or not read:
            continue
        first, last = min(read), max(read)
        what = {"title": t, "display_title": aliases.get(t, t), "activity_type": atypes.get(t),
                "series": labels.get(to_group.get(t), "")}
        if t in completed:
            moments.append({"date": last, "kind": "finish", **what, "days": len(read),
                            "secs":  sum(s for _c, s in read.values()),
                            "chars": sum(c for c, _s in read.values())})
        if t not in completed or first != last:      # read in a day: just "finished"
            moments.append({"date": first, "kind": "start", **what})

    # A day that passes several marks at once (an import) shows the furthest.
    hours = {b["end_date"]: int(b["index"] * b["hours"]) for b in get_hour_blocks(100) if b["complete"]}
    moments += [{"date": d, "kind": "hours", "count": n} for d, n in hours.items()]
    run = 0
    for d in sorted(tot):
        was, run = run, run + tot[d][0]
        if run // 1_000_000 > was // 1_000_000:
            moments.append({"date": d, "kind": "chars", "count": int(run // 1_000_000)})
    order = {"hours": 0, "chars": 1, "finish": 2, "start": 3}
    moments.sort(key=lambda m: (order[m["kind"]], m.get("display_title", "")))
    moments.sort(key=lambda m: m["date"], reverse=True)

    return {
        "months":     [months[k] for k in sorted(months, reverse=True)],
        "moments":    moments,
        "activities": [a for (a,) in _q(
            "SELECT DISTINCT activity_type FROM sessions WHERE activity_type IS NOT NULL "
            "AND activity_type<>'' ORDER BY activity_type")],
    }


def get_daily_time_series(days):
    if days is None:
        row = _q1("SELECT MIN(session_date) FROM sessions")
        if not row or not row[0]:
            return []
        earliest   = datetime.strptime(row[0], "%Y-%m-%d").date()
        total_days = (get_today_date() - earliest).days + 1
    else:
        earliest   = get_today_date() - timedelta(days=days - 1)
        total_days = days
    rows = _q(
        "SELECT session_date, "
        "COALESCE(SUM(CASE WHEN time_excluded=0 OR time_excluded IS NULL THEN time_seconds ELSE 0 END),0), "
        f"COALESCE(SUM({_counted_chars()}),0) "
        "FROM sessions WHERE session_date>=? GROUP BY session_date",
        earliest.isoformat()
    )
    secs  = {r[0]: r[1] for r in rows}
    chars = {r[0]: r[2] for r in rows}
    adj   = get_gsm_day_adjustments()
    out = []
    for i in range(total_days):
        d = (earliest + timedelta(days=i)).isoformat()
        adj_c, adj_t, _ = adj.get(d, (0, 0, 0))
        out.append((d,
                    max(0, secs.get(d, 0) + adj_t),
                    max(0, chars.get(d, 0) + adj_c)))
    return out

def get_daily_activity_series(days):
    """Per-day time_seconds split by activity_type, GSM-adjustment-aware.

    Parallel to get_daily_time_series (same window, same dense date range, same
    clamping-by-loop-bound) but keeps the activity dimension so the Stats bars
    can stack by type. GSM rows are always activity_type='Reading', so the net
    per-day overlay (rollover attribution + manual shave) folds entirely into the
    Reading slice — identical rule to get_activity_breakdown (see CLAUDE.md).
    Returns a list of (date, {activity_type: secs}); days with no activity carry
    an empty dict so the series stays dense and aligned with get_daily_time_series.
    """
    if days is None:
        row = _q1("SELECT MIN(session_date) FROM sessions")
        if not row or not row[0]:
            return []
        earliest   = datetime.strptime(row[0], "%Y-%m-%d").date()
        total_days = (get_today_date() - earliest).days + 1
    else:
        earliest   = get_today_date() - timedelta(days=days - 1)
        total_days = days
    rows = _q(
        "SELECT session_date, COALESCE(activity_type,'Other'), "
        "COALESCE(SUM(CASE WHEN time_excluded=0 OR time_excluded IS NULL THEN time_seconds ELSE 0 END),0) "
        "FROM sessions WHERE session_date>=? GROUP BY session_date, COALESCE(activity_type,'Other')",
        earliest.isoformat()
    )
    by_day = {}
    for d, t, s in rows:
        by_day.setdefault(d, {})[t] = s
    adj = get_gsm_day_adjustments()
    out = []
    for i in range(total_days):
        d     = (earliest + timedelta(days=i)).isoformat()
        types = dict(by_day.get(d, {}))
        adj_t = adj.get(d, (0, 0, 0))[1]
        if adj_t:
            types["Reading"] = max(0, types.get("Reading", 0) + adj_t)
        out.append((d, {k: v for k, v in types.items() if v > 0}))
    return out

def get_daily_reading_speed_basis(days):
    """Per-day (chars, secs) for reading speed, on the *exact* basis the backend
    cph uses (get_extra_stats / get_range_extra_stats): Reading sessions with a
    tracked char count (`chars_read>0 AND time_seconds>0`) that aren't
    time_excluded, with GSM rollover attribution and the manual time overlay
    folded in per day. The Stats-page brush recomputes cph client-side over a
    sub-window; summing these per-day values and dividing makes it agree with the
    preset ranges by construction (full span == 'All'), instead of reconstructing
    it from the daily activity slice — which counts chars-less reading and
    time_excluded rows on a different basis than the backend and so drifts. Keyed
    by session_date over the same dense window as get_daily_time_series; returns
    {date: (chars, secs)}.

    The upper bound is logical today (window_bounds). GSM writes session_date at
    the REAL calendar date, so during the rollover window there are rows dated
    past logical today; every other ranged figure on the Stats page holds them
    back until the day turns over, and an unbounded `session_date >= ?` here let
    the speed card count reading none of the other cards had started counting."""
    _, today = window_bounds()
    if days is None:
        row = _q1("SELECT MIN(session_date) FROM sessions")
        if not row or not row[0]:
            return {}
        earliest = datetime.strptime(row[0], "%Y-%m-%d").date()
    else:
        earliest = get_today_date() - timedelta(days=days - 1)
    since = earliest.isoformat()
    # A chars-excluded title is dropped from BOTH sides, not chars-zeroed: leaving
    # its time in the denominator with nothing above it would collapse cph exactly
    # the way a chars-less Reading session does (see the note below and CLAUDE.md).
    # The filter is per row, so the rest of a mixed day survives intact.
    rows = _q(
        "SELECT session_date, COALESCE(SUM(chars_read),0), COALESCE(SUM(time_seconds),0) "
        "FROM sessions WHERE session_date>=? AND session_date<=? AND activity_type='Reading' "
        "AND time_seconds>0 AND chars_read>0 "
        "AND (time_excluded IS NULL OR time_excluded=0) "
        "AND title NOT IN (SELECT title FROM media_chars_excluded) "
        "GROUP BY session_date",
        since, today
    )
    out = {d: [c, s] for d, c, s in rows}
    # Net-per-day chokepoint (see CLAUDE.md): GSM rollover attribution moves a
    # past-midnight session's chars AND time onto the logical day it displays
    # under, and the manual overlay rides along in the same dict. Applying it here
    # puts BOTH halves of the ratio on the display calendar — the raw session_date
    # sums above are on the real one, and mixing the two mis-splits a rollover
    # session at a window edge (the chars land in one window, the shave in the
    # other). Don't re-apply the manual overlay on top of this; adj already has it.
    # drop_excluded_secs: same both-sides rule as the WHERE above. The general
    # form of this dict keeps an excluded title's seconds (the exclusion is about
    # chars), which is right everywhere except here.
    for d, (adj_c, adj_t, _cards) in get_gsm_day_adjustments(drop_excluded_secs=True).items():
        if since <= d <= today:
            v = out.setdefault(d, [0, 0])
            v[0] = max(0, v[0] + adj_c)
            v[1] = max(0, v[1] + adj_t)
    return {d: (c, s) for d, (c, s) in out.items()}

def get_daily_cards(days=None):
    """Per-day Anki cards answered: {date: cards}, dense over the same window
    as get_daily_time_series.

    Cards are summed **unconditionally**, time_excluded rows included — exactly
    how chars are treated in get_weekly_summary and _adjusted_day_totals. That
    is what makes the backfill's don't-double-count rule work: a day whose Anki
    time was suppressed because it was already logged by hand still contributes
    its card count, because the cards were never logged anywhere else.

    No source filter. `cards_done>0` already implies an Anki row today, and a
    second SRS source later is counted for free rather than needing a new
    branch. GSM rollover attribution is irrelevant here — it never moves cards,
    and Anki rows carry no game_id to be moved.
    """
    _, today = window_bounds()
    if days is None:
        row = _q1("SELECT MIN(session_date) FROM sessions")
        if not row or not row[0]:
            return {}
        earliest = datetime.strptime(row[0], "%Y-%m-%d").date()
    else:
        earliest = get_today_date() - timedelta(days=days - 1)
    since = earliest.isoformat()
    rows = _q(
        "SELECT session_date, COALESCE(SUM(cards_done),0) FROM sessions "
        "WHERE session_date>=? AND session_date<=? AND COALESCE(cards_done,0)>0 "
        "GROUP BY session_date",
        since, today
    )
    return {d: int(c) for d, c in rows}


def get_card_speed_basis(days=None):
    """Per-day (cards, secs) for card speed: {date: (cards, secs)}.

    The exact mirror of get_daily_reading_speed_basis, and it drops
    time_excluded rows from **both** sides for the same reason: their time is
    suppressed in every other figure on the page, so leaving it in the
    denominator alone would read low, and keeping their cards with no time would
    swing it high. Drop the row.

    Note the deliberate asymmetry with get_daily_cards above, which counts every
    row: a *total* wants the suppressed day's cards, a *rate* cannot use them
    because it has no time to divide them by.

    Bounded by window_bounds — an unbounded `session_date >= ?` leaks
    rollover-window future-dated rows that every other card on the page holds
    back. No GSM overlay: attribution and the manual shave both key on game_id,
    which an Anki row never has.
    """
    _, today = window_bounds()
    if days is None:
        row = _q1("SELECT MIN(session_date) FROM sessions")
        if not row or not row[0]:
            return {}
        earliest = datetime.strptime(row[0], "%Y-%m-%d").date()
    else:
        earliest = get_today_date() - timedelta(days=days - 1)
    since = earliest.isoformat()
    rows = _q(
        "SELECT session_date, COALESCE(SUM(cards_done),0), COALESCE(SUM(time_seconds),0) "
        "FROM sessions WHERE session_date>=? AND session_date<=? "
        "AND COALESCE(cards_done,0)>0 AND time_seconds>0 "
        "AND (time_excluded IS NULL OR time_excluded=0) GROUP BY session_date",
        since, today
    )
    return {d: (int(c), float(s)) for d, c, s in rows}


def _basis_cardsph(basis):
    """Cards/hour from a {date: (cards, secs)} basis: sum both sides, THEN
    divide. Same Method-A rule as _basis_cph — never a mean of per-day rates,
    and never a stored column. int() to match the chars/hour card's truncation."""
    cards = sum(c for c, _ in basis.values())
    secs  = sum(s for _, s in basis.values())
    return int(cards / secs * 3600) if secs > 0 and cards > 0 else 0

def _basis_cph(basis):
    """Chars/hour from a {date: (chars, secs)} speed basis: sum both sides, THEN
    divide (Method A — never a mean of per-day speeds, never reading_speed).
    int() truncates to match the Stats brush's Math.floor, so a full-span brush
    shows the identical number as the 'All' preset."""
    chars = sum(c for c, _ in basis.values())
    secs  = sum(s for _, s in basis.values())
    return int(chars / secs * 3600) if secs > 0 and chars > 0 else 0

def get_activity_breakdown(n=None):
    """Time per activity_type over the range, GSM-attribution-adjusted.

    Windowed and clamped to logical today (see window_bounds). GSM rows are
    always activity_type='Reading', so the net rollover time displacement that
    crosses the window edges folds entirely into the Reading slice — keeping
    the donut consistent with the windowed totals (see CLAUDE.md)."""
    since, today = window_bounds(n)
    where  = "WHERE (time_excluded IS NULL OR time_excluded=0) AND session_date<=?"
    params = [today]
    if since:
        where += " AND session_date>=?"
        params.append(since)
    rows = _q(f"""
        SELECT COALESCE(activity_type,'Other'), COALESCE(SUM(time_seconds),0)
        FROM sessions {where}
        GROUP BY COALESCE(activity_type,'Other')
    """, *params)
    totals = {r[0]: r[1] for r in rows}

    # Net GSM rollover time displacement across the window, applied to 'Reading'.
    # Candidate dates = every rollover_date and source_date inside the window;
    # internal displacements (both ends in-window) net to zero, edge crossings
    # add/subtract — mirrors the per-day pattern in _adjusted_day_totals.
    # Candidate dates = every displacement endpoint AND every manual-overlay date
    # (a manual shave on a day with no displacement still has to fold into the
    # Reading slice). adj.get(d)[1] already bundles attribution + manual, so a
    # deduped candidate set counts each date once with no double-count.
    att = _q(
        "SELECT rollover_date AS d FROM gsm_rollover_attributions WHERE rollover_date<>source_date "
        "UNION SELECT source_date FROM gsm_rollover_attributions WHERE rollover_date<>source_date "
        "UNION SELECT date FROM manual_time_adjust WHERE secs_delta<>0"
    )
    adj = get_gsm_day_adjustments()
    gsm_delta = 0.0
    for (d,) in att:
        if d > today or (since and d < since):
            continue
        gsm_delta += adj.get(d, (0, 0, 0))[1]
    if gsm_delta:
        totals["Reading"] = max(0, totals.get("Reading", 0) + gsm_delta)

    return sorted(((k, v) for k, v in totals.items() if v > 0),
                  key=lambda kv: kv[1], reverse=True)

def get_streak():
    # Active day = a logical day with non-excluded time after GSM attribution.
    # Raw DISTINCT session_date misses a day whose only activity is GSM time
    # that landed on a different calendar date during the rollover window.
    active = [d for d, s in _adjusted_day_secs().items() if s > 0]
    if not active:
        return 0, 0
    active_set = set(active)
    sd  = sorted(datetime.strptime(d, "%Y-%m-%d").date() for d in active)
    cur = 0
    chk = get_today_date()
    # Grace for an unlogged "today": today isn't a broken day until it's over, so
    # don't reset the streak just because nothing's been logged yet — start the
    # trailing count from yesterday. (Once today is logged it extends normally.)
    if chk.isoformat() not in active_set:
        chk -= timedelta(days=1)
    for d in reversed(sd):
        if d == chk:
            cur += 1
            chk -= timedelta(days=1)
        elif d < chk:
            break
    lng = run = 1 if sd else 0
    for i in range(1, len(sd)):
        if sd[i] - sd[i-1] == timedelta(days=1):
            run += 1; lng = max(lng, run)
        else:
            run = 1
    return cur, lng

def get_top_titles(limit=8):
    aliases = _get_aliases()
    man = get_manual_secs_by_title()
    # Fetch all titles (not LIMIT-ed in SQL): the manual shave can reorder the top
    # set, so apply it, then sort and slice. Hours derived from adjusted secs.
    rows = _q(
        "SELECT COALESCE(NULLIF(title,''),activity_type,'Untitled') t, "
        "COALESCE(SUM(time_seconds),0) FROM sessions GROUP BY t"
    )
    adjusted = []
    for t, secs in rows:
        secs = max(0, secs + man.get(t, 0))
        if secs > 0:
            adjusted.append((aliases.get(t, t), secs / 3600.0))
    adjusted.sort(key=lambda kv: kv[1], reverse=True)
    return adjusted[:limit]


# ── Heatmap ───────────────────────────────────────────────────────────────────
def get_heatmap_data(days=371):
    earliest_d = get_today_date() - timedelta(days=days - 1)
    earliest   = earliest_d.isoformat()
    rows = _q(
        "SELECT session_date, COALESCE(SUM(time_seconds),0) "
        "FROM sessions WHERE session_date>=? AND (time_excluded IS NULL OR time_excluded=0) GROUP BY session_date",
        earliest
    )
    base = {r[0]: r[1] for r in rows}
    # Net per-day overlay (attribution + manual) from the shared chokepoint, so
    # this path can never drift from the daily/weekly views (see CLAUDE.md).
    adj = get_gsm_day_adjustments()
    out = {}
    for d in set(base) | set(adj):
        if d < earliest:
            continue
        secs = max(0, base.get(d, 0) + adj.get(d, (0, 0, 0))[1])
        if secs > 0:
            out[d] = secs
    return out


# ── Media stats ───────────────────────────────────────────────────────────────
def get_media_titles():
    """Lightweight title list for the manual-log media dropdown (no cover images).
    Ordered most-used first. Manual entries logged against an existing title merge
    into that media's card by `title`, so the dropdown stores the original title and
    only labels with the alias."""
    rows = _q("""
        SELECT s.title, COALESCE(SUM(s.time_seconds), 0) AS secs
        FROM sessions s
        WHERE s.title IS NOT NULL AND s.title != ''
        GROUP BY s.title
        ORDER BY secs DESC
    """)
    aliases = _get_aliases()
    return [{"title": r[0], "display_title": aliases.get(r[0], r[0])} for r in rows]

# ── Recent hand-log targets (quick-relog chips) ───────────────────────────────
# Powers the "Recent:" chips under the two Log-entry cards. Kept in `settings`
# rather than derived from `sessions` because both hand-log methods — the manual
# "Add entry" form and the "Total time log" box — write plain source='manual' rows
# with no method marker, so the sessions table can't tell them apart. We instead
# record {title -> last-used ISO timestamp} per method here.
def _recent_log_key(method):
    return "recent_log_titles_" + ("total" if method == "total" else "manual")

def _load_recent_log(method):
    try:
        data = json.loads(get_setting(_recent_log_key(method), "") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def record_recent_log_title(method, title):
    """Mark `title` as just logged via `method` ('manual' | 'total'). Empty titles
    (optional/untitled logs) are ignored."""
    title = (title or "").strip()
    if not title:
        return
    data = _load_recent_log(method)
    data[title] = datetime.now().isoformat()
    # Keep the blob bounded: drop the oldest beyond the 40 most-recent.
    if len(data) > 40:
        for t in sorted(data, key=data.get)[:len(data) - 40]:
            data.pop(t, None)
    set_setting(_recent_log_key(method), json.dumps(data))

def get_recent_log_titles(method, days=7, limit=12):
    """Titles logged via `method` within the last `days`, most-recent first,
    filtered to titles that still exist as media."""
    data = _load_recent_log(method)
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    recent = sorted(((t, ts) for t, ts in data.items() if ts >= cutoff),
                    key=lambda x: x[1], reverse=True)[:limit]
    if not recent:
        return []
    existing = {r[0] for r in _q(
        "SELECT DISTINCT title FROM sessions WHERE title IS NOT NULL AND title != ''")}
    aliases = _get_aliases()
    return [{"title": t, "display_title": aliases.get(t, t)}
            for t, _ in recent if t in existing]

def _game_id_to_title():
    """{game_id: title} — the mapping both overlays need to reach a title.
    One title per game, same lookup get_manual_secs_by_title uses."""
    return {g: t for g, t in _q(
        "SELECT game_id, MAX(title) FROM sessions "
        "WHERE source='gsm' AND game_id IS NOT NULL GROUP BY game_id"
    )}


def _title_daily(days=90, full_time=False):
    """{title: {date: [chars, secs]}} over the last `days` logical days, with GSM
    rollover attribution and the manual overlay applied.

    Net-adjustment-per-day pattern (CLAUDE.md), keyed per title. A displacement
    moves chars/time between two dates of the SAME game — hence the same title —
    so within a title it relabels which day owns the reading; it only nets to
    zero if both endpoints fall in the window, which is exactly why a per-day
    series has to apply it even though a per-title TOTAL doesn't.

    `full_time` keeps the time of time_excluded rows. That time is held out of
    totals because something else already counts it (a CSV log of the same days,
    say), so a view of the TITLE'S OWN hours beside its characters needs it, as
    on its Media page; without it a week can read "8 min, 26k chars". Never feed
    the result into a global total.

    Powers the media-card sparklines and the shelf view's ETA. Upper bound is
    clamped to logical today so rollover-window rows can't leak."""
    since, today = window_bounds(days)
    out = {}

    def bump(t, d, chars, secs):
        if (since and d < since) or d > today:
            return
        cell = out.setdefault(t, {}).setdefault(d, [0, 0])
        cell[0] += chars
        cell[1] += secs

    secs = "time_seconds" if full_time else \
        "CASE WHEN time_excluded=0 OR time_excluded IS NULL THEN time_seconds ELSE 0 END"
    for t, d, c, s in _q(
        f"SELECT title, session_date, COALESCE(SUM(chars_read),0), COALESCE(SUM({secs}),0) "
        "FROM sessions WHERE title IS NOT NULL AND title<>'' AND session_date>=? "
        "GROUP BY title, session_date", since or "0000-00-00"
    ):
        bump(t, d, c, s)

    g2t = _game_id_to_title()

    for rd, sd, gid, ch, sec in _q(
        "SELECT rollover_date, source_date, game_id, chars, time_seconds "
        "FROM gsm_rollover_attributions WHERE rollover_date<>source_date"
    ):
        t = g2t.get(gid)
        if not t:
            continue
        bump(t, sd, -ch, -sec)
        bump(t, rd,  ch,  sec)

    # Manual overlay touches time only, never chars.
    for d, gid, delta in _q(
        "SELECT date, game_id, secs_delta FROM manual_time_adjust WHERE secs_delta <> 0"
    ):
        t = g2t.get(gid)
        if t:
            bump(t, d, 0, delta)

    return {t: {d: [max(0, c), max(0, s)] for d, (c, s) in m.items()}
            for t, m in out.items()}


def _title_spark(daily_map, days=30):
    """Dense last-`days` seconds array for one title's {date: [chars, secs]}."""
    end = get_today_date()
    return [round((daily_map.get((end - timedelta(days=i)).isoformat()) or [0, 0])[1])
            for i in range(days - 1, -1, -1)]


def _title_recent_speed(daily_map, reading_days=7):
    """Trailing chars/hour over the last N days that actually had reading —
    summed chars over summed secs, never sessions.reading_speed. Mirrors
    recentSpeed()'s window so the shelf ETA matches the detail page's."""
    active = sorted((d for d, (c, s) in daily_map.items() if s > 0), reverse=True)[:reading_days]
    c = sum(daily_map[d][0] for d in active)
    s = sum(daily_map[d][1] for d in active)
    return (c / (s / 3600)) if (s > 0 and c > 0) else 0


def _series_grouping():
    """(title -> group key, group key -> display label) for the lifetime views.

    A series is effectively one work split across volumes, so the lifetime charts
    treat it as a single entity: one band in the stacked area, one row in the
    speed distributions. Keeping members separate fragmented a series into
    near-identical slivers and made a long series dominate the legend.

    Group keys are namespaced (`series:<id>`) so a series can never collide with
    a real title. Titles not in any series map to themselves."""
    aliases = _get_aliases()
    labels = {}
    to_group = {}
    for sid, name in _q("SELECT id, COALESCE(name, '') FROM series"):
        key = f"series:{sid}"
        members = [t for (t,) in _q(
            "SELECT title FROM series_members WHERE series_id=? "
            "ORDER BY position ASC, added_at ASC", sid)]
        if not members:
            continue
        # Series created by dragging one card onto another have name=NULL, and
        # the whole app names those after their first member (see
        # get_series_data). Mirror that instead of inventing a placeholder.
        labels[key] = name or aliases.get(members[0], members[0])
        for t in members:
            to_group[t] = key
    return to_group, labels


def _group_title_daily(daily, to_group):
    """Merge a {title: {date: [chars, secs]}} map onto series group keys.

    Merging happens at the DAY level, before any speed is derived — so a day
    spent on two volumes of the same series yields one day whose speed is the
    combined chars over the combined secs. Deriving per volume and averaging
    would break the totals-first rule."""
    out = {}
    for t, m in daily.items():
        key = to_group.get(t, t)
        dst = out.setdefault(key, {})
        for d, (c, s) in m.items():
            cell = dst.setdefault(d, [0, 0])
            cell[0] += c
            cell[1] += s
    return out


def _week_start(iso):
    """Monday of that date's week, as ISO. Bucketing key for the lifetime views."""
    d = datetime.strptime(iso, "%Y-%m-%d").date()
    return (d - timedelta(days=d.weekday())).isoformat()


def get_title_streams(days=None, min_share=0.005):
    """Stacked-area data: characters per title per week over the window.

    {"dates": [...], "series": [{"title", "display_title", "values", "other_count"}]}

    The "story of my immersion" chart — you can watch a title start, dominate,
    taper and hand off. Weekly buckets: daily would be 1px noise over years, and
    monthly collapses a title read across a month boundary into one blob.

    Inclusion is by SHARE, not a top-N cap: every title worth at least
    `min_share` of lifetime characters (default 0.5%) gets its own band, so a
    chart called "what you were reading" actually shows what you read. Only true
    dust — a title you sampled once — collapses into "Other", which reports how
    many titles it covers. An earlier cut kept a flat top 8, which buried real
    titles you'd spent weeks on. Built on _title_daily, so both overlays apply."""
    to_group, labels = _series_grouping()
    daily = _group_title_daily(_title_daily(days), to_group)
    if not daily:
        return {"dates": [], "series": []}

    totals = {t: sum(c for c, s in m.values()) for t, m in daily.items()}
    totals = {t: v for t, v in totals.items() if v > 0}
    if not totals:
        return {"dates": [], "series": []}

    grand  = sum(totals.values()) or 1
    ranked = sorted(totals, key=lambda t: totals[t], reverse=True)
    keep   = {t for t in ranked if totals[t] / grand >= min_share}
    if not keep:                      # everything is dust — show the biggest anyway
        keep = {ranked[0]}
    rest = set(ranked) - keep

    weeks = {}
    for t, m in daily.items():
        for d, (c, s) in m.items():
            if c <= 0:
                continue
            key = t if t in keep else "Other"
            weeks.setdefault(_week_start(d), {}).setdefault(key, 0)
            weeks[_week_start(d)][key] += c

    if not weeks:
        return {"dates": [], "series": []}

    # Dense weekly axis — gaps must render as zero, not as a skipped week, or the
    # area silently compresses a hiatus into nothing.
    first = datetime.strptime(min(weeks), "%Y-%m-%d").date()
    last  = datetime.strptime(max(weeks), "%Y-%m-%d").date()
    dates, cur = [], first
    while cur <= last:
        dates.append(cur.isoformat())
        cur += timedelta(days=7)

    aliases = _get_aliases()
    order = [t for t in ranked if t in keep] + (["Other"] if rest else [])
    series = [
        {
            "title":         t,
            "display_title": (f"Other ({len(rest)} title{'s' if len(rest) != 1 else ''})"
                              if t == "Other" else labels.get(t, aliases.get(t, t))),
            "values":        [weeks.get(w, {}).get(t, 0) for w in dates],
            "other_count":   len(rest) if t == "Other" else 0,
        }
        for t in order
    ]
    return {"dates": dates, "series": series}


def get_library_timeline():
    """When each title was read, week by week, for the Lifetime timeline.

    {"start": Monday of the first week, "weeks": how many through this week,
     "rows": [{key, display_title, first, last, days, secs, chars,
               cells: [[week index, secs, chars], ...]}]}, earliest start first.

    `cells` holds only the weeks with reading in them; the holes between a row's
    first and last are the gaps the chart draws. Built on _title_daily like the
    streams chart beside it, so both overlays apply and a series is one row
    (key "series:<id>"). Per-title rail: a chars-excluded title keeps its count,
    and time is the title's own in full, matching its Media page.

    Pooled buckets (YouTube, Anki, untitled stopwatch rows) aren't titles and
    are left out, by the same source list Wrapped uses. A day needs characters
    or a second of time to count, the test _compute_title_core applies, so the
    husk a rollover leaves behind can't stretch a row."""
    to_group, labels = _series_grouping()
    aliases = _get_aliases()
    ph = ",".join("?" * len(_WRAPPED_HIDDEN_SOURCES))
    titles = {t for (t,) in _q(
        f"SELECT DISTINCT title FROM sessions WHERE title IS NOT NULL AND title<>'' "
        f"AND source NOT IN ({ph})", *sorted(_WRAPPED_HIDDEN_SOURCES))}
    daily = _group_title_daily(
        {t: m for t, m in _title_daily(None, full_time=True).items() if t in titles}, to_group)
    daily = {k: {d: cs for d, cs in m.items() if cs[0] > 0 or cs[1] >= 1} for k, m in daily.items()}
    daily = {k: m for k, m in daily.items() if m}
    if not daily:
        return {"start": None, "weeks": 0, "rows": []}

    start = date.fromisoformat(_week_start(min(min(m) for m in daily.values())))
    weeks = (date.fromisoformat(_week_start(get_today())) - start).days // 7 + 1
    rows = []
    for key, m in daily.items():
        cells = {}
        for d, (c, s) in m.items():
            cell = cells.setdefault((date.fromisoformat(d) - start).days // 7, [0, 0])
            cell[0] += s
            cell[1] += c
        rows.append({
            "key":           key,
            "display_title": labels.get(key, aliases.get(key, key)),
            "first":         min(m),
            "last":          max(m),
            "days":          len(m),
            "secs":          sum(s for _c, s in m.values()),
            "chars":         sum(c for c, _s in m.values()),
            "cells":         [[i, s, c] for i, (s, c) in sorted(cells.items())],
        })
    rows.sort(key=lambda r: (r["first"], -r["days"], r["display_title"]))
    return {"start": start.isoformat(), "weeks": weeks, "rows": rows}


def _quantile(sorted_vals, q):
    """Linear-interpolation quantile, same convention as numpy's default."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * q
    lo  = int(pos)
    hi  = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return float(sorted_vals[lo]) * (1 - frac) + float(sorted_vals[hi]) * frac


def get_title_speed_distributions(min_days=5, top=None):
    """Per-title reading-speed spread, for box plots.

    Per-day speed lines show a title's trend but not its spread; this answers
    "which titles are actually hard for me" in one view. Each day's speed is that
    day's chars over that day's secs — totals first, then divide, per day — and
    `mean` is the title's overall chars over overall secs, NOT the average of the
    daily speeds (those differ whenever daily durations differ).

    Titles with fewer than `min_days` reading days are excluded: a box plot over
    two points is noise. Ordered by median, slowest first, so the hard ones lead.
    `top=None` shows every qualifying title — the chart grows instead of hiding
    them; the caller sizes the canvas to the row count."""
    to_group, labels = _series_grouping()
    daily = _group_title_daily(_title_daily(None), to_group)
    aliases = _get_aliases()
    out = []
    for t, m in daily.items():
        speeds = sorted(c / (s / 3600) for c, s in m.values() if s > 0 and c > 0)
        if len(speeds) < min_days:
            continue
        tot_c = sum(c for c, s in m.values() if s > 0 and c > 0)
        tot_s = sum(s for c, s in m.values() if s > 0 and c > 0)
        out.append({
            "title":         t,
            "display_title": labels.get(t, aliases.get(t, t)),
            "days":          len(speeds),
            "min":           speeds[0],
            "q1":            _quantile(speeds, 0.25),
            "median":        _quantile(speeds, 0.50),
            "q3":            _quantile(speeds, 0.75),
            "max":           speeds[-1],
            "mean":          (tot_c / (tot_s / 3600)) if tot_s > 0 else 0,
        })
    out.sort(key=lambda r: r["median"])
    return out[:top] if top else out


def get_activity_trend(months=None):
    """Activity-type share per month — the donut's question asked over time.

    [{"month": "YYYY-MM", "types": {type: secs}}], oldest first. The donut shows
    the current range's mix; this shows how the mix has SHIFTED, which is the
    more interesting question. Built from get_daily_activity_series, which
    already folds the per-day overlay into the Reading slice, so it can't drift
    from the donut or the daily bars.

    `months=None` (the default) means the whole history — this sits under a
    "Lifetime" heading, so it starts at the first session. An earlier cut capped
    at 24 months via `31 * (months - 1)` days, which both truncated long
    histories and, because 31-day months overshoot, began on an arbitrary month
    rather than a meaningful one."""
    _, today = window_bounds()
    start = None
    if months:
        d = get_today_date().replace(day=1)
        for _ in range(months - 1):
            d = (d - timedelta(days=1)).replace(day=1)
        start = d.isoformat()

    buckets = {}
    for d, types in get_daily_activity_series(None):
        if (start and d < start) or d > today:
            continue
        b = buckets.setdefault(d[:7], {})
        for t, s in types.items():
            b[t] = b.get(t, 0) + s

    if not buckets:
        return []
    # Dense month axis: a month with no activity must be an empty column, not a
    # skipped one, or a gap silently compresses the timeline.
    first = min(buckets)
    last  = max(buckets)
    out, y, m = [], int(first[:4]), int(first[5:7])
    while f"{y:04d}-{m:02d}" <= last:
        key = f"{y:04d}-{m:02d}"
        out.append({"month": key, "types": buckets.get(key, {})})
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return out


def get_hour_blocks(block_hours=100):
    """Calendar days spent inside each Nth-hour block of lifetime immersion.

    [{"index", "start_date", "end_date", "days", "active_days", "hours",
      "complete"}], oldest first — the "how long did each 100 hours take" view
    under the Stats page's Lifetime heading. It answers a question the daily
    chart can't: whether the pace is accelerating across the whole history.

    Built by walking _adjusted_day_totals() cumulatively, so GSM rollover
    attribution and the manual time overlay are both already folded into every
    day's seconds (see CLAUDE.md) and the walk is clamped to logical today.
    Nothing here re-derives either overlay — that reuse is the point.

    **A boundary day belongs to the EARLIER block.** The day that carries a
    crossing has time on both sides of it, and assigning it to one side keeps
    `sum(days)` equal to the elapsed calendar span and `sum(active_days)` equal
    to the lifetime active-day count. Bars that add up to the numbers elsewhere
    on the page are worth more than splitting a day two ways. So a block's
    `days` is `end_date - start_date`, except the first block, which is
    inclusive of its own start (no earlier block exists to own that day).

    The trailing partial block is returned with complete=False and runs to
    logical today, so an in-progress block reads as elapsed-so-far rather than
    as a finished slow one; its `hours` is what has actually accumulated.

    Days with no time (chars-only backfill, time_excluded rows) don't move the
    walk, so the first block starts at the first day that actually carries time.
    """
    block_hours = float(block_hours or 0)
    if block_hours <= 0:
        return []
    step = block_hours * 3600.0

    tot  = _adjusted_day_totals()
    days = sorted(d for d, (_c, s) in tot.items() if s > 0)
    if not days:
        return []

    _, today = window_bounds()
    as_date  = lambda s: datetime.strptime(s, "%Y-%m-%d").date()

    out, cum, idx = [], 0.0, 1
    block_start, active = days[0], 0
    for d in days:
        active += 1
        cum    += tot[d][1]
        # A single day can close more than one block when block_hours is small
        # enough (unreachable at 50h+, but the loop shouldn't depend on that).
        # Later blocks closed on the same day get days=0/active_days=0, which is
        # the honest reading under the boundary rule above.
        while cum >= idx * step:
            out.append({
                "index":       idx,
                "start_date":  block_start,
                "end_date":    d,
                "days":        (as_date(d) - as_date(block_start)).days + (1 if idx == 1 else 0),
                "active_days": active,
                "hours":       block_hours,
                "complete":    True,
            })
            idx        += 1
            block_start = d
            active      = 0          # the boundary day went to the block just closed

    partial = cum - (idx - 1) * step
    if partial > 0:
        out.append({
            "index":       idx,
            "start_date":  block_start,
            "end_date":    today,
            "days":        (as_date(today) - as_date(block_start)).days + (1 if idx == 1 else 0),
            "active_days": active,
            "hours":       round(partial / 3600.0, 2),
            "complete":    False,
        })
    return out


def get_media_shelf():
    """In-progress titles with completion and a projected finish — the 'what's in
    flight' view for the media page.

    A title qualifies when it has a known length (user-entered wins over GSM's,
    same precedence as the detail completion bar), has been read at all, and its
    status is In progress — Completed, On hold and Dropped all stay off it. ETA
    divides remaining chars by the title's own trailing speed, derived from
    totals."""
    stats = {m["title"]: m for m in get_media_stats()}
    daily = _title_daily(90)

    user_cc = {t: c for t, c in _q("SELECT title, char_count FROM media_char_counts")}
    game_cc = {t: c for t, c in _q(
        "SELECT game_name, char_count FROM gsm_games WHERE char_count > 0")}

    out = []
    for title, m in stats.items():
        if m["status"] != "in_progress":
            continue
        length = user_cc.get(title) or game_cc.get(title) or 0
        if length <= 0 or m["total_chars"] <= 0:
            continue
        dm        = daily.get(title, {})
        speed     = _title_recent_speed(dm)
        remaining = max(0, length - m["total_chars"])
        out.append({
            # 30-day activity strip. Lives here rather than on the media cards:
            # the grid is cover-art-first and a strip on every card competed with
            # it, while this view is already the "what's active" one. Derived from
            # the same _title_daily map as the ETA, so the two agree.
            "spark":         _title_spark(dm, 30),
            "title":         title,
            "display_title": m["display_title"],
            "source":        m["source"],
            "activity_type": m["activity_type"],
            "image":         m["image"],
            "total_chars":   m["total_chars"],
            "total_secs":    m["total_secs"],
            "length":        length,
            "length_source": "user" if user_cc.get(title) else "gsm",
            "pct":           min(100.0, m["total_chars"] / length * 100),
            "remaining":     remaining,
            "speed":         speed,
            "eta_hours":     (remaining / speed) if (speed > 0 and remaining > 0) else 0,
            "last_date":     m["last_date"],
        })
    # Most recently read first — the shelf answers "what am I working on now".
    out.sort(key=lambda r: (r["last_date"] or ""), reverse=True)
    return out


def get_media_stats():
    rows = _q("""
        SELECT
            s.title                          AS t,
            -- Prefer a real media source over 'manual': a title is only treated as
            -- manual (and hidden from the media grid) if EVERY row is manual. Without
            -- this, MAX() picks 'manual' over 'gsm' alphabetically, so logging a manual
            -- entry against an existing game/book would hide its card.
            COALESCE(MAX(CASE WHEN s.source <> 'manual' THEN s.source END), 'manual') AS source,
            MAX(s.activity_type)             AS activity_type,
            COALESCE(SUM(s.time_seconds), 0) AS total_secs,
            COALESCE(SUM(s.chars_read),  0)  AS total_chars,
            COUNT(*)                         AS session_count,
            MAX(s.session_date)              AS last_date,
            MIN(s.session_date)              AS first_date,
            COALESCE(MAX(b.image_data), MAX(g.image_data)) AS image_data,
            MAX(mc.completed_at)             AS completed_at,
            MAX(xc.excluded_at)              AS chars_excluded_at,
            MAX(ms.status)                   AS status,
            MAX(ms.chars_at_set)             AS chars_at_set,
            MAX(ms.secs_at_set)              AS secs_at_set
        FROM sessions s
        LEFT JOIN gsm_games   g ON s.title = g.game_name
        LEFT JOIN book_covers b ON s.title = b.title
        LEFT JOIN media_completions mc ON s.title = mc.title
        LEFT JOIN media_chars_excluded xc ON s.title = xc.title
        LEFT JOIN media_status ms ON s.title = ms.title
        WHERE s.title IS NOT NULL AND s.title != ''
        GROUP BY s.title
        ORDER BY total_secs DESC
    """)
    aliases = _get_aliases()
    man = get_manual_secs_by_title()   # true reduction; attribution nets to zero per title
    # Same length precedence as the detail bar and the shelf: the user's
    # entered total wins over GSM's. 0 = unknown (no progress to draw).
    user_cc = {t: c for t, c in _q("SELECT title, char_count FROM media_char_counts")}
    game_cc = {t: c for t, c in _q(
        "SELECT game_name, char_count FROM gsm_games WHERE char_count > 0")}
    return [
        {
            "title":         r[0],
            "display_title": aliases.get(r[0], r[0]),
            "source":        r[1],
            "activity_type": r[2],
            "total_secs":    max(0, r[3] + man.get(r[0], 0)),
            "total_chars":   r[4],
            "session_count": r[5],
            "last_date":     r[6],
            "first_date":    r[7],
            "image":         r[8] or "",
            "completed":     bool(r[9]),
            # total_chars stays the title's real figure — the exclusion only
            # withholds it from global totals, never from the title's own card.
            "chars_excluded": bool(r[10]),
            # Raw r[3]/r[4] on purpose: the snapshot was taken on raw sums, and
            # a manual shave must not read as (un)resumed reading.
            "status":        _derive_media_status(
                bool(r[9]), (r[11], r[12], r[13]) if r[11] else None, r[4], r[3]),
            "length":        user_cc.get(r[0]) or game_cc.get(r[0]) or 0,
        }
        for r in rows
    ]

def db_get_media_card_order():
    rows = _q("SELECT key, position FROM media_card_order ORDER BY position ASC")
    return {r[0]: r[1] for r in rows}

def db_set_media_card_order(ordered_keys):
    now = datetime.now().isoformat()
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM media_card_order")
    con.executemany(
        "INSERT INTO media_card_order (key, position, updated_at) VALUES (?, ?, ?)",
        [(k, i, now) for i, k in enumerate(ordered_keys)],
    )
    con.commit()
    con.close()

def get_series_data():
    series_rows = _q("SELECT id, name, created_at FROM series ORDER BY created_at DESC")
    if not series_rows:
        return []
    aliases = _get_aliases()
    result = []
    for s_id, s_name, _ in series_rows:
        members_rows = _q("""
            SELECT sm.title, sm.position,
                   COALESCE(b.image_data, g.image_data) AS image
            FROM series_members sm
            LEFT JOIN book_covers b ON sm.title = b.title
            LEFT JOIN gsm_games  g ON sm.title = g.game_name
            WHERE sm.series_id = ?
            ORDER BY sm.position ASC, sm.added_at ASC
        """, s_id)
        if not members_rows:
            continue
        members = [
            {"title": r[0], "display_title": aliases.get(r[0], r[0]), "image": r[2] or ""}
            for r in members_rows
        ]
        titles = tuple(m["title"] for m in members)
        ph = ",".join("?" * len(titles))
        con = sqlite3.connect(DB_PATH)
        stats = con.execute(
            f"SELECT COALESCE(SUM(time_seconds),0), COALESCE(SUM(chars_read),0) "
            f"FROM sessions WHERE title IN ({ph})", titles
        ).fetchone()
        con.close()
        result.append({
            "id":          s_id,
            "name":        s_name or members[0]["display_title"],
            "members":     members,
            "total_secs":  stats[0] if stats else 0,
            "total_chars": stats[1] if stats else 0,
        })
    return result


# ── Extra stats ───────────────────────────────────────────────────────────────
def _adjusted_day_totals(since=None, until=None):
    """{date: (adj_chars, adj_secs)} applying GSM rollover attribution.

    `until` bounds the window above (inclusive) for callers that need a window
    ending in the past, e.g. the previous-period comparison. It is clamped to
    logical today regardless, so a caller can never widen past the clamp.

    Net-adjustment-per-day pattern (see CLAUDE.md): a logical day's GSM
    chars/time are split across two calendar session_dates during the rollover
    window, so the raw per-day sum is wrong. Mirrors get_daily_time_series:
    secs exclude time_excluded rows, chars include all rows (time_excluded
    suppresses overlap time, not chars). Candidate dates include attribution
    rollover_dates so a fully-displaced day still appears; clamped to logical
    today so rollover-window future-dated rows don't leak."""
    _, today = window_bounds()
    if until and until < today:
        today = until          # narrow only; never widen past logical today
    where, params = "", []
    if since:
        where = "WHERE session_date>=?"
        params.append(since)
    rows = _q(
        f"SELECT session_date, "
        f"COALESCE(SUM(CASE WHEN time_excluded=0 OR time_excluded IS NULL THEN time_seconds ELSE 0 END),0), "
        f"COALESCE(SUM({_counted_chars()}),0) "
        f"FROM sessions {where} GROUP BY session_date", *params
    )
    raw = {r[0]: (r[2], r[1]) for r in rows}  # date -> (chars, secs)
    att = _q(
        "SELECT DISTINCT rollover_date FROM gsm_rollover_attributions "
        "WHERE rollover_date<>source_date" + (" AND rollover_date>=?" if since else ""),
        *([since] if since else [])
    )
    adj = get_gsm_day_adjustments()
    out = {}
    for d in set(raw) | {r[0] for r in att}:
        if d > today:
            continue
        rc, rs = raw.get(d, (0, 0))
        adj_c, adj_t, _ = adj.get(d, (0, 0, 0))
        out[d] = (max(0, rc + adj_c), max(0, rs + adj_t))
    return out


def _adjusted_day_secs(since=None):
    return {d: s for d, (c, s) in _adjusted_day_totals(since).items()}


def _best_day(secs):
    """(date, secs) of the max day, given a {date: adjusted_secs} map."""
    best = None
    for d, s in secs.items():
        if best is None or s > best[1]:
            best = (d, s)
    return best


def _best_week(secs):
    """(week_start_str, secs) of the best Mon-anchored ISO week, given a
    {date: adjusted_secs} map. Mirrors get_weekly_summary's attribution
    handling; the raw GROUP BY session_date version under-counts/misattributes
    during the rollover window exactly like _best_day did."""
    week_totals = {}
    for d, s in secs.items():
        dt = datetime.strptime(d, "%Y-%m-%d").date()
        wk = dt - timedelta(days=dt.weekday())
        week_totals[wk] = week_totals.get(wk, 0) + s
    if not week_totals:
        return None, 0
    best_wk = max(week_totals, key=week_totals.get)
    return str(best_wk), week_totals[best_wk]


def get_extra_stats():
    secs = _adjusted_day_secs()
    best_day = _best_day(secs)
    # cph comes from the shared per-day basis (get_daily_reading_speed_basis) —
    # the same map the Stats brush and the prev-period delta chip sum, so the
    # three agree by construction rather than by two queries staying in step.
    # That basis is Reading-with-chars, time_excluded dropped from BOTH sides
    # (their time is suppressed everywhere else — Total time, daily series,
    # heatmap, donut, streaks — so leaving it in this denominator alone made the
    # card read low against the very totals above it, and keeping their chars
    # without their time would swing it the other way; get_today_stats filters
    # them the same way, which is what makes the dashboard's cph agree), with
    # rollover attribution + the manual overlay folded in per day.
    chars_per_hour = _basis_cph(get_daily_reading_speed_basis(None))

    unique_titles = (_q1(
        "SELECT COUNT(DISTINCT NULLIF(title,'')) FROM sessions"
    ) or (0,))[0] or 0

    first = (_q1("SELECT MIN(session_date) FROM sessions") or (None,))[0]
    consistency = 0
    total_tracked_days = 0
    if first:
        total_tracked_days = (get_today_date() - datetime.strptime(first, "%Y-%m-%d").date()).days + 1
        active_days = sum(1 for s in secs.values() if s > 0)
        # Don't count an unlogged "today" against consistency: it's an in-progress
        # day, not a missed one, so drop it from the denominator until it's logged.
        denom = total_tracked_days
        if secs.get(get_today_date().isoformat(), 0) <= 0 and denom > 1:
            denom -= 1
        consistency = round(active_days / denom * 100, 1) if denom > 0 else 0

    longest_session = (_q1(
        "SELECT MAX(time_seconds) FROM sessions WHERE (time_excluded IS NULL OR time_excluded=0)"
    ) or (0,))[0] or 0
    _, longest_streak = get_streak()

    total_chars = (_q1(
        f"SELECT COALESCE(SUM({_counted_chars()}),0) FROM sessions") or (0,))[0]

    # Cards use two different bases on purpose. The TOTAL counts every row,
    # time_excluded included, exactly as total_chars does below — a day whose
    # Anki time was suppressed because it was already hand-logged still did
    # those cards. The RATE cannot use those rows: it has no time to divide by.
    total_cards    = sum(get_daily_cards(None).values())
    cards_per_hour = _basis_cardsph(get_card_speed_basis(None))

    best_week_start, best_week_secs = _best_week(secs)

    return {
        "best_day_date":          best_day[0] if best_day else None,
        "best_day_secs":          best_day[1] if best_day else 0,
        "best_week_start":        best_week_start,
        "best_week_secs":         best_week_secs,
        "chars_per_hour":         chars_per_hour,
        "total_cards":            total_cards,
        "cards_per_hour":         cards_per_hour,
        "unique_titles":          unique_titles,
        "consistency_pct":        consistency,
        "total_tracked_days":     total_tracked_days,
        "longest_session_secs":   longest_session,
        "longest_streak":         longest_streak,
    }


def get_range_extra_stats(n):
    """Range-filtered subset of extra stats used by the Stats page cards."""
    since, today = window_bounds(n)
    secs = _adjusted_day_secs(since)
    best_day = _best_day(secs)
    best_week_start, best_week_secs = _best_week(secs)
    active_days = sum(1 for s in secs.values() if s > 0)

    if since:
        window = n
    else:
        first = (_q1("SELECT MIN(session_date) FROM sessions") or (None,))[0]
        window = (get_today_date() - datetime.strptime(first, "%Y-%m-%d").date()).days + 1 if first else 1

    # Shared per-day basis, windowed by the same bounds as the cards above it —
    # see get_extra_stats for why this isn't its own query any more.
    chars_per_hour = _basis_cph(get_daily_reading_speed_basis(n))

    # Cards use two different bases on purpose. The TOTAL counts every row,
    # time_excluded included, exactly as total_chars does below — a day whose
    # Anki time was suppressed because it was already hand-logged still did
    # those cards. The RATE cannot use those rows: it has no time to divide by.
    total_cards    = sum(get_daily_cards(n).values())
    cards_per_hour = _basis_cardsph(get_card_speed_basis(n))

    # The window always ends at logical today (window_bounds); an unlogged today is
    # in-progress, not a missed day, so drop it from the consistency denominator
    # until it's logged. window_days follows so the "N/Md active" sub-label matches.
    if secs.get(today, 0) <= 0 and window > 1:
        window -= 1
    consistency = round(active_days / window * 100, 1) if window > 0 else 0

    return {
        "best_day_date":   best_day[0] if best_day else None,
        "best_day_secs":   best_day[1] if best_day else 0,
        "best_week_start": best_week_start,
        "best_week_secs":  best_week_secs,
        "chars_per_hour":  chars_per_hour,
        "total_cards":     total_cards,
        "cards_per_hour":  cards_per_hour,
        "consistency_pct": consistency,
        "active_days":     active_days,
        "window_days":     window,
    }


# ── Wrapped ───────────────────────────────────────────────────────────────────
# A year or month in review. Every figure here is a SLICE of a whole-history map
# that already exists for the Stats page — nothing re-derives an overlay:
#   _adjusted_day_totals          time + counted chars, attribution + manual shave
#   get_daily_reading_speed_basis chars/hour basis (both-sides exclusions)
#   get_daily_activity_series     activity mix, overlay folded into Reading
#   _title_daily                  per-title days, attribution + manual shave
#   get_daily_cards               Anki totals (every row, like chars)
#   get_hour_blocks               lifetime hour marks
# so a Wrapped figure for a window agrees with the Stats page over that window by
# construction. Windows are clamped to logical today; a period still under way is
# flagged `in_progress` and reported "so far".

# Mirrors GRID_HIDDEN_SOURCES in ui.js: pooled buckets (YouTube, Anki) and
# untitled stopwatch rows are not titles, so they never rank as one.
_WRAPPED_HIDDEN_SOURCES = {"manual", "youtube", "anki"}


def _wrapped_bounds(period):
    """(kind, start, end, prev_period) for 'YYYY' or 'YYYY-MM'."""
    period = str(period or "").strip()
    if re.fullmatch(r"\d{4}", period):
        y = int(period)
        return "year", date(y, 1, 1), date(y, 12, 31), str(y - 1)
    m = re.fullmatch(r"(\d{4})-(\d{2})", period)
    if m and 1 <= int(m.group(2)) <= 12:
        y, mo = int(m.group(1)), int(m.group(2))
        start = date(y, mo, 1)
        end   = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        prev  = (start - timedelta(days=1)).strftime("%Y-%m")
        return "month", start, end, prev
    raise ValueError(f"bad period {period!r} (want YYYY or YYYY-MM)")


def _wrapped_slice(m, start, end):
    """Entries of a {date: v} map with start <= date <= end (ISO strings)."""
    return {d: v for d, v in m.items() if start <= d <= end}


def _wrapped_core(start, through, tot, spd, today):
    """Headline figures for one window, from the shared whole-history maps.

    Active days are days with TIME (secs > 0), the same test as the Stats page's
    consistency card and the streak; a chars-only backfill day isn't one. An
    unlogged today is in progress, not missed, so it leaves the denominator."""
    t     = _wrapped_slice(tot, start, through)
    secs  = sum(s for _c, s in t.values())
    chars = sum(c for c, _s in t.values())
    active = sum(1 for _c, s in t.values() if s > 0)
    elapsed = (date.fromisoformat(through) - date.fromisoformat(start)).days + 1
    if through == today and t.get(today, (0, 0))[1] <= 0 and elapsed > 1:
        elapsed -= 1
    return {
        "secs":         secs,
        "chars":        chars,
        "active_days":  active,
        "elapsed_days": max(elapsed, 0),
        "cph":          _basis_cph(_wrapped_slice(spd, start, through)),
    }


def _wrapped_streak(day_secs, start, through):
    """Longest run of consecutive active days INSIDE the window, with its ends."""
    best = (0, None, None)
    run, run_start = 0, None
    d, end = date.fromisoformat(start), date.fromisoformat(through)
    while d <= end:
        iso = d.isoformat()
        if day_secs.get(iso, 0) > 0:
            if run == 0:
                run_start = iso
            run += 1
            if run > best[0]:
                best = (run, run_start, iso)
        else:
            run = 0
        d += timedelta(days=1)
    return {"days": best[0], "start": best[1], "end": best[2]}


def _title_images(titles):
    """{title: image} for just these titles. Book cover wins over GSM art, the
    same precedence get_media_stats uses — fetched narrowly so the payload only
    carries the covers Wrapped actually shows."""
    titles = sorted({t for t in titles if t})
    if not titles:
        return {}
    ph  = ",".join("?" * len(titles))
    out = {}
    for t, img in _q(f"SELECT title, image_data FROM book_covers WHERE title IN ({ph})", *titles):
        if img:
            out[t] = img
    for t, img in _q(f"SELECT game_name, image_data FROM gsm_games WHERE game_name IN ({ph})", *titles):
        if img and t not in out:
            out[t] = img
    return out


def get_wrapped_periods():
    """Years and months that have any activity, newest first, for the picker."""
    days = [d for d, (c, s) in _adjusted_day_totals().items() if s > 0 or c > 0]
    return {
        "years":  sorted({d[:4] for d in days}, reverse=True),
        "months": sorted({d[:7] for d in days}, reverse=True),
        "today":  get_today(),
    }


def get_wrapped(period):
    """Year ('YYYY') or month ('YYYY-MM') in review. See the section note above
    for which shared map each figure is sliced from."""
    kind, start_d, end_d, prev_period = _wrapped_bounds(period)
    _, today = window_bounds()
    start, end = start_d.isoformat(), end_d.isoformat()
    if start > today:
        return {"ok": False, "error": "That period hasn't started yet."}
    through = min(end, today)

    tot  = _adjusted_day_totals()                  # {date: (counted chars, secs)}
    spd  = get_daily_reading_speed_basis(None)     # {date: (chars, secs)} for cph
    day_secs = {d: s for d, (_c, s) in tot.items()}

    core = _wrapped_core(start, through, tot, spd, today)

    # ── Previous period, for the delta lines ────────────────────────────────
    _pk, p_start_d, p_end_d, _ = _wrapped_bounds(prev_period)
    p_start, p_end = p_start_d.isoformat(), p_end_d.isoformat()
    prev = _wrapped_core(p_start, p_end, tot, spd, today)
    prev["period"]   = prev_period
    prev["has_data"] = prev["secs"] > 0 or prev["chars"] > 0

    # ── Shape of the window: buckets, best day/week/month, weekday, streak ──
    in_win = _wrapped_slice(day_secs, start, through)
    best_day = _best_day({d: s for d, s in in_win.items() if s > 0})
    buckets = []
    if kind == "year":
        for mo in range(1, 13):
            key = f"{start_d.year:04d}-{mo:02d}"
            b_start = f"{key}-01"
            b_end   = _wrapped_bounds(key)[2].isoformat()
            fut = b_start > today
            t   = _wrapped_slice(tot, b_start, min(b_end, through))
            buckets.append({
                "key":    key,
                "secs":   0 if fut else sum(s for _c, s in t.values()),
                "chars":  0 if fut else sum(c for c, _s in t.values()),
                "active": 0 if fut else sum(1 for _c, s in t.values() if s > 0),
                "cph":    0 if fut else _basis_cph(_wrapped_slice(spd, b_start, min(b_end, through))),
                "spd_secs": 0 if fut else sum(s for _c, s in _wrapped_slice(spd, b_start, b_end).values()),
                "future": fut,
            })
    else:
        d = start_d
        while d <= end_d:
            iso = d.isoformat()
            c, s = tot.get(iso, (0, 0))
            buckets.append({"key": iso, "secs": s, "chars": c,
                            "active": 1 if s > 0 else 0, "future": iso > today})
            d += timedelta(days=1)

    best_month = None
    if kind == "year":
        bm = max(buckets, key=lambda b: b["secs"])
        if bm["secs"] > 0:
            best_month = {"key": bm["key"], "secs": bm["secs"]}
    bw_start, bw_secs = _best_week({d: s for d, s in in_win.items() if s > 0})

    # Average per weekday occurrence, not a raw sum — a month has five of some
    # weekdays and four of others. Same today-rule as the consistency figure.
    wk_sum, wk_n = [0.0] * 7, [0] * 7
    d, end_thr = start_d, date.fromisoformat(through)
    while d <= end_thr:
        iso = d.isoformat()
        if not (iso == today and in_win.get(iso, 0) <= 0):
            wk_n[d.weekday()]   += 1
            wk_sum[d.weekday()] += in_win.get(iso, 0)
        d += timedelta(days=1)
    weekdays = [{"total": wk_sum[i], "avg": (wk_sum[i] / wk_n[i]) if wk_n[i] else 0}
                for i in range(7)]

    # ── Activity mix ──────────────────────────────────────────────────────────
    act = {}
    for d, types in get_daily_activity_series(None):
        if start <= d <= through:
            for t, s in types.items():
                act[t] = act.get(t, 0) + s
    activity = [{"type": t, "secs": s}
                for t, s in sorted(act.items(), key=lambda kv: kv[1], reverse=True) if s > 0]

    # ── Titles ────────────────────────────────────────────────────────────────
    # Per-title rail: a chars-excluded title keeps its full count here, exactly
    # as on its media card (CLAUDE.md, media_chars_excluded rule 2), and its
    # hours are its own in full. The headline total above never reads this map.
    all_daily = _title_daily(None, full_time=True)
    meta = {t: (src, atype) for t, src, atype in _q(
        "SELECT title, COALESCE(MAX(CASE WHEN source <> 'manual' THEN source END), 'manual'), "
        "MAX(activity_type) FROM sessions WHERE title IS NOT NULL AND title <> '' GROUP BY title")}
    visible = {t: m for t, m in all_daily.items()
               if meta.get(t, ("manual", None))[0] not in _WRAPPED_HIDDEN_SOURCES}
    aliases = _get_aliases()

    def _sum(m, lo=None, hi=None):
        c = s = sc = ss = 0
        days = 0
        for dd, (ch, sec) in m.items():
            if (lo and dd < lo) or (hi and dd > hi):
                continue
            if ch > 0 or sec > 0:
                days += 1
            c += ch; s += sec
            if ch > 0 and sec > 0:
                sc += ch; ss += sec
        return c, s, days, (int(sc / ss * 3600) if ss > 0 and sc > 0 else 0)

    first_seen, last_seen = {}, {}
    for t, m in visible.items():
        act_days = sorted(dd for dd, (ch, sec) in m.items() if ch > 0 or sec > 0)
        if act_days:
            first_seen[t], last_seen[t] = act_days[0], act_days[-1]
    new_set = {t for t, f in first_seen.items() if start <= f <= through}

    # Ranked by series, the way the lifetime charts group: five volumes of one
    # series is one thing you read this year, not five near-identical rows.
    to_group, labels = _series_grouping()
    groups = {}
    for t, m in visible.items():
        c, s, _days, _cph = _sum(m, start, through)
        if c <= 0 and s <= 0:
            continue
        groups.setdefault(to_group.get(t, t), {"members": []})["members"].append((t, s))
    ranked = []
    for key, g in groups.items():
        # Day-level merge first, so a day spent on two volumes is one day whose
        # speed is combined chars over combined secs.
        c, s, days, cph = _sum(_merge_days({t: visible[t] for t, _s in g["members"]}),
                               start, through)
        members = sorted(g["members"], key=lambda ts: ts[1], reverse=True)
        ranked.append({
            "key":           key,
            "titles":        [t for t, _s in members],
            "display_title": labels.get(key, aliases.get(key, key)),
            "activity_type": meta.get(members[0][0], (None, None))[1],
            "secs":          s,
            "chars":         c,
            "days":          days,
            "cph":           cph,
            "volumes":       len(members) if key.startswith("series:") else 0,
            "new":           any(t in new_set for t, _s in members),
        })
    ranked.sort(key=lambda r: (r["secs"], r["chars"]), reverse=True)
    top = ranked[:5]

    # Finished: a title marked Completed whose LAST reading day falls in the
    # window. Not media_completions.completed_at — that's when the button was
    # pressed, and marking a backlog complete in one sitting would put every
    # one of them in this month.
    completed_titles = {t for (t,) in _q("SELECT title FROM media_completions")}
    finished = []
    for t in completed_titles:
        ld = last_seen.get(t)
        if ld and start <= ld <= through:
            c, s, days, cph = _sum(visible[t])
            finished.append({"title": t, "display_title": aliases.get(t, t),
                             "date": ld, "secs": s, "chars": c, "days": days})
    finished.sort(key=lambda r: r["date"])

    imgs = _title_images([t for r in top for t in r["titles"]] + [f["title"] for f in finished])
    for r in top:
        r["image"] = next((imgs[t] for t in r["titles"] if t in imgs), "")
        r.pop("titles")
    for f in finished:
        f["image"] = imgs.get(f["title"], "")

    # ── Lifetime context: hour marks crossed inside the window ───────────────
    life_before = sum(s for d, s in day_secs.items() if d < start)
    life_after  = sum(s for d, s in day_secs.items() if d <= through)
    milestones = [{"hours": int(b["index"] * b["hours"]), "date": b["end_date"]}
                  for b in get_hour_blocks(100)
                  if b["complete"] and start <= b["end_date"] <= through]

    # ── Anki ──────────────────────────────────────────────────────────────────
    cards = sum(v for dd, v in get_daily_cards(None).items() if start <= dd <= through)
    notes = (_q1("SELECT COALESCE(SUM(notes_added),0) FROM sessions "
                 "WHERE session_date>=? AND session_date<=?", start, through) or (0,))[0]

    # ── Speed: where the window started vs where it ended ────────────────────
    # Year: first vs last month with at least an hour of char-tracked reading
    # (a 10-minute month is noise). Month: against the previous month's figure.
    speed = None
    if kind == "year":
        rated = [b for b in buckets if b.get("spd_secs", 0) >= 3600 and b["cph"] > 0]
        if len(rated) >= 2:
            speed = {"from_key": rated[0]["key"], "from": rated[0]["cph"],
                     "to_key": rated[-1]["key"], "to": rated[-1]["cph"]}
    elif prev["cph"] > 0 and core["cph"] > 0:
        speed = {"from_key": prev_period, "from": prev["cph"],
                 "to_key": period, "to": core["cph"]}
    for b in buckets:
        b.pop("spd_secs", None)

    return {
        "ok":           True,
        "kind":         kind,
        "period":       period,
        "start":        start,
        "end":          end,
        "through":      through,
        "in_progress":  end >= today,     # today is part of it, and today isn't over
        **core,
        "prev":         prev,
        "best_day":     {"date": best_day[0], "secs": best_day[1]} if best_day else None,
        "best_week":    {"start": bw_start, "secs": bw_secs} if bw_start else None,
        "best_month":   best_month,
        "streak":       _wrapped_streak(in_win, start, through),
        "buckets":      buckets,
        "days":         {d: s for d, s in in_win.items() if s > 0},
        "weekdays":     weekdays,
        "activity":     activity,
        "top_titles":   top,
        "title_count":  len(ranked),
        "new_titles":   len(new_set),
        "finished":     finished,
        "speed":        speed,
        "milestones":   milestones,
        "life_secs_before": life_before,
        "life_secs_after":  life_after,
        "cards":        int(cards or 0),
        "notes":        int(notes or 0),
        "periods":      get_wrapped_periods(),
    }


def _merge_days(daily):
    """Collapse {title: {date: [c, s]}} into one {date: [c, s]} — day-level
    merge before any speed is derived (totals first, then divide)."""
    out = {}
    for m in daily.values():
        for d, (c, s) in m.items():
            cell = out.setdefault(d, [0, 0])
            cell[0] += c
            cell[1] += s
    return out


# ── Goals ─────────────────────────────────────────────────────────────────────
def db_finish_goal(goal_id):
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE goals SET user_finished=1 WHERE id=?", (int(goal_id),))
    con.commit()
    con.close()

def db_get_goals():
    rows = _q(
        "SELECT id,label,metric,target_value,deadline,chunk_period,activity_type,start_date,user_finished,track_chars,"
        "raise_cap_days,raise_cap_from,title "
        "FROM goals ORDER BY deadline"
    )
    return [
        {"id": r[0], "label": r[1], "metric": r[2], "target": r[3],
         "deadline": r[4], "chunk_period": r[5], "activity_type": r[6], "start_date": r[7],
         "user_finished": bool(r[8]), "track_chars": bool(r[9]),
         "raise_cap_days": r[10], "raise_cap_from": r[11], "title": r[12]}
        for r in rows
    ]

def _valid_raise_cap(cap):
    """None / '' → None (auto-raise off); otherwise a day count >= 0. Fractions
    are fine — half a day of cushion is a reasonable cap on a short goal."""
    if cap is None or (isinstance(cap, str) and not cap.strip()):
        return None
    cap = float(cap)
    if not math.isfinite(cap) or cap < 0:
        raise ValueError("Auto-raise must be 0 or more days ahead")
    return cap

def _valid_goal_start(start_date, deadline):
    """Normalize an optional backdated start: empty → today, else validate
    YYYY-MM-DD and require it not after the deadline (ISO strings compare)."""
    start = (start_date or "").strip()
    if not start:
        return get_today()
    datetime.strptime(start, "%Y-%m-%d")
    if start > deadline:
        raise ValueError("Start date must be on or before the deadline")
    return start

# How the goal form's number was entered. daily/weekly/monthly are a pace the
# form multiplied out to the stored total; 'none' is a total typed directly;
# 'milestone' is a lifetime total (see _goal_milestone_split); 'title' is one
# title to finish, whose length sets the target (see _goal_title_split). Only
# those two change what target_value means — the card's Daily/Weekly/Monthly
# view is the page's own switch, not this.
GOAL_CHUNK_PERIODS = {"daily", "weekly", "monthly", "none", "milestone", "title"}

def _check_milestone_ahead(metric, activity_type, target):
    """A milestone you've already passed would open as complete, with no plan
    to split. The form's summary line shows the lifetime figure."""
    basis = db_goal_milestone_basis(metric, activity_type)
    if float(target) <= basis["lifetime"]:
        raise ValueError("Your lifetime total is already past that milestone")

def _check_title_goal(title):
    """The length a title goal is set from, or a reason there can't be one."""
    if not title:
        raise ValueError("Pick a title")
    basis = db_goal_title_basis(title)
    if basis["completed"]:
        raise ValueError("You've already finished that title")
    if basis["length"] <= 0:
        raise ValueError("That title has no length yet. Add one on its page first")
    if basis["lifetime"] >= basis["length"]:
        raise ValueError("You've already read that title's full length")
    return basis["length"]

def db_add_goal(label, metric, target, deadline, chunk_period="daily", activity_type=None, track_chars=False, start_date=None,
                raise_cap_days=None, title=None):
    """For chunk_period='title' only `title`, the dates and the label are the
    caller's: it always counts that title's characters toward its length, with
    no activity filter and no auto-raise (a book doesn't get longer)."""
    if chunk_period == "title":
        target = _check_title_goal(title)
        metric, activity_type, track_chars, raise_cap_days = "chars_read", None, False, None
    else:
        title = None
    if metric not in SAFE_METRICS:
        raise ValueError(f"Invalid metric: {metric}")
    if chunk_period not in GOAL_CHUNK_PERIODS:
        raise ValueError(f"Invalid goal kind: {chunk_period}")
    start = _valid_goal_start(start_date, deadline)
    cap   = _valid_raise_cap(raise_cap_days)
    if chunk_period == "milestone":
        _check_milestone_ahead(metric, activity_type, target)
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT INTO goals "
        "(label,metric,target_value,deadline,chunk_period,activity_type,start_date,created_at,track_chars,"
        "raise_cap_days,raise_cap_from,title) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (label, metric, float(target), deadline, chunk_period,
         activity_type or None, start, datetime.now().isoformat(),
         1 if track_chars else 0,
         cap, get_today() if cap is not None else None, title)
    )
    con.commit()
    con.close()

_KEEP = object()

def db_update_goal(goal_id, label, target, deadline, activity_type, track_chars=False, start_date=None,
                   raise_cap_days=_KEEP, metric=None, chunk_period=None, title=None):
    """`raise_cap_days` left out keeps the goal's auto-raise as it is; None
    switches it off. Switching it on stamps today as `raise_cap_from`; changing
    the cap while it's on keeps the stamp, so the new cap re-derives over the
    same days rather than restarting.

    `metric` and `chunk_period` left out (None) keep the goal's own, so a goal
    can be turned into another kind — a pace into a milestone — or made to
    count something else. `target` is always the stored figure for the kind it
    ends up as (a total, or a lifetime total for a milestone); converting the
    number is the form's job. A goal that becomes a milestone, or whose
    milestone changes, is refused if your lifetime total is already past it,
    as on add — editing only the name of a milestone you've since passed isn't.

    A title goal works the same way: `title` left out keeps its own, and only
    a goal that becomes one, or moves to another title, is checked. Turning it
    into any other kind drops the title."""
    con = sqlite3.connect(DB_PATH)
    row = con.execute(
        "SELECT metric, chunk_period, target_value, activity_type, raise_cap_days, raise_cap_from, title "
        "FROM goals WHERE id=?", (int(goal_id),)).fetchone()
    con.close()
    if not row:
        raise ValueError("That goal no longer exists")
    old_metric, old_kind, old_target, old_act, old_cap, old_cap_from, old_title = row
    new_metric = metric or old_metric
    new_kind   = chunk_period or old_kind
    new_title  = None
    if new_kind == "title":
        new_title = title or old_title
        target = (_check_title_goal(new_title) if new_title != old_title
                  else _title_length(new_title) or old_target)
        new_metric, activity_type, track_chars, raise_cap_days = "chars_read", None, False, None
    if new_metric not in SAFE_METRICS:
        raise ValueError(f"Invalid metric: {new_metric}")
    if new_kind not in GOAL_CHUNK_PERIODS:
        raise ValueError(f"Invalid goal kind: {new_kind}")
    if new_kind == "milestone" and (
            old_kind != "milestone" or new_metric != old_metric
            or float(target) != old_target or (activity_type or None) != old_act):
        _check_milestone_ahead(new_metric, activity_type, target)

    # Characters ride along only on a time goal (the card shows them whenever
    # the flag is set), so a time goal turned into a chars goal drops it.
    sets   = "label=?, target_value=?, deadline=?, activity_type=?, track_chars=?, metric=?, chunk_period=?, title=?"
    params = [label, float(target), deadline, activity_type or None,
              1 if track_chars and new_metric == "time_seconds" else 0, new_metric, new_kind, new_title]
    if start_date:
        sets += ", start_date=?"
        params.append(_valid_goal_start(start_date, deadline))
    con = sqlite3.connect(DB_PATH)
    if raise_cap_days is not _KEEP:
        cap = _valid_raise_cap(raise_cap_days)
        was_on = old_cap is not None
        sets += ", raise_cap_days=?, raise_cap_from=?"
        params += [cap, None if cap is None else (old_cap_from if was_on and old_cap_from else get_today())]
    params.append(int(goal_id))
    con.execute(f"UPDATE goals SET {sets} WHERE id=?", params)
    con.commit()
    con.close()

def db_delete_goal(goal_id):
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM goals WHERE id=?", (int(goal_id),))
    con.commit()
    con.close()

def _goal_metric_expr(metric):
    """SQL expression a goal sums, on the same basis as every other global figure.

    Shared by db_get_goal_progress and db_get_goal_burnup so the card and its
    burn-up line can't drift. A chars goal withholds chars-excluded titles
    (_counted_chars); a time goal drops time_excluded rows, exactly as
    _adjusted_day_totals and get_daily_time_series do — that time is overlap or
    chars-only backfill, already counted elsewhere or never meant to count.
    Summing the bare column put a year's time goal far above the Stats page."""
    if metric == "chars_read":
        return _counted_chars()
    if metric == "time_seconds":
        return "CASE WHEN time_excluded=0 OR time_excluded IS NULL THEN time_seconds ELSE 0 END"
    if metric == "notes_added":
        # Every row, time_excluded included — the same basis as Anki's review
        # count in get_daily_cards. A day the backfill suppressed had its TIME
        # logged elsewhere by hand; the notes added that day were not.
        return "COALESCE(notes_added,0)"
    return metric


def _goal_expr(g):
    """What a goal sums. A title goal is a per-title figure, so it counts the
    title's characters in full even when they're withheld from global totals
    (media_chars_excluded, rule 2 in CLAUDE.md)."""
    return "chars_read" if g.get("title") else _goal_metric_expr(g["metric"])


def _goal_only(g):
    """Which rows a goal counts, dates aside: (where clauses, params)."""
    if g.get("title"):
        return ["title=?"], [g["title"]]
    if g.get("activity_type"):
        return ["activity_type=?"], [g["activity_type"]]
    return [], []


def _goal_adjustments(g):
    """The per-day overlay for a goal: the whole day's net, or for a title goal
    just that title's rollover displacements, matched to its own rows the way
    _compute_title_core matches them. Chars only — a title goal counts nothing
    else, and the manual time overlay never touches them."""
    if not g.get("title"):
        return get_gsm_day_adjustments()
    adj = {}
    for rd, sd, ch in _q(
        "SELECT a.rollover_date, a.source_date, a.chars FROM gsm_rollover_attributions a "
        "WHERE a.rollover_date<>a.source_date AND EXISTS (SELECT 1 FROM sessions s "
        "WHERE s.title=? AND s.source='gsm' AND s.game_id=a.game_id AND s.session_date=a.source_date)",
        g["title"]
    ):
        adj[rd] = (adj.get(rd, (0,))[0] + ch, 0, 0)
        adj[sd] = (adj.get(sd, (0,))[0] - ch, 0, 0)
    return adj


# ── Milestones ────────────────────────────────────────────────────────────────
# A milestone is a goal whose target is a lifetime total — "2,000h by the end of
# 2027" — stored as chunk_period='milestone' with target_value = that total. It
# runs as an ordinary goal over start → deadline whose target is what was still
# to go when it started: milestone − baseline, the baseline being everything
# the goal's metric counted before its start date. So the daily share, the
# period bars, days banked, auto-raise and the projection are the regular
# goal's, untouched; only the display adds the baseline back on.
#
# The baseline is derived on every read, never stored, like auto-raise: a
# backfill of old history (a GSM-history or ttsu import) lowers what's left to
# go instead of leaving a stale snapshot behind.

def _goal_lifetime_before(g, before_d, adj=None):
    """Everything a goal's metric counted on days before `before_d`, on the
    goal's own basis — the same metric expression, activity filter and net
    per-day adjustment as `_goal_cumulative`, so baseline + the goal window's
    `completed` is the running total through the window's end, with no seam at
    the start date. A rollover displacement from the start date onto the day
    before lands in the baseline, exactly where the per-day series puts it.

    `before_d` is exclusive. Passing tomorrow gives the lifetime total to date,
    bounded at logical today the way window_bounds bounds every other figure,
    so GSM's rollover-window rows at a future calendar date can't leak in."""
    only_where, only_params = _goal_only(g)
    where  = ["session_date < ?"] + only_where
    params = [before_d.isoformat()] + only_params
    sql = (f"SELECT COALESCE(SUM({_goal_expr(g)}),0) FROM sessions "
           f"WHERE {' AND '.join(where)}")
    total = (_q1(sql, *params) or (0,))[0] or 0.0

    # GSM is always 'Reading', so attribution applies to Reading goals and to
    # untyped ones. get_gsm_day_adjustments already folds in the manual time
    # overlay. Metrics with no adjustment component (notes) get none.
    apply_attr = (not g.get("activity_type")) or g["activity_type"] == "Reading"
    idx = {"chars_read": 0, "time_seconds": 1, "cards_mined": 2}.get(g["metric"])
    if apply_attr and idx is not None:
        if adj is None:
            adj = _goal_adjustments(g)
        bound = before_d.isoformat()
        total += sum(v[idx] for d, v in adj.items() if d < bound)
    return max(0.0, total)


def _goal_milestone_split(g, start_d, adj=None):
    """(goal, baseline). A milestone comes back as the regular goal it runs as —
    target = what was still to go at its start — plus the baseline the display
    adds back on. Any other goal comes back as it is, with a zero baseline."""
    if g.get("chunk_period") != "milestone":
        return g, 0.0
    baseline = _goal_lifetime_before(g, start_d, adj)
    return {**g, "target": max(0.0, g["target"] - baseline)}, baseline


# ── Title goals ───────────────────────────────────────────────────────────────
# "Finish this by": chunk_period='title' with `title` set. The lifetime
# milestone's split, narrowed to one title — the milestone is the title's
# length, the baseline is what you'd read of it before the start date — so it
# too runs as a regular goal and the pacing below never knows the difference.

def _title_length(title):
    """A title's length in characters, 0 if unknown. The user's own total wins
    over GSM's, as on the media page and the Shelf."""
    row = _q1("SELECT char_count FROM media_char_counts WHERE title=?", title)
    if not (row and row[0]):
        row = _q1("SELECT MAX(char_count) FROM gsm_games WHERE game_name=?", title)
    return int((row and row[0]) or 0)


def _goal_title_split(g, start_d, adj=None):
    """(goal, baseline, info) for a title goal: the regular goal it runs as, and
    the title's own figures for the card.

    The length is looked up on every read, so correcting it moves the target.
    Once the title is marked Completed its length is what was actually read —
    the same rule that fills its progress bar — which is what makes marking it
    complete finish the goal even when the listed length was a bit off. The
    stored target only stands in if the length has since been removed."""
    baseline = _goal_lifetime_before(g, start_d, adj)
    read     = _goal_lifetime_before(g, get_today_date() + timedelta(days=1), adj)
    done     = bool(_q1("SELECT 1 FROM media_completions WHERE title=?", g["title"]))
    length   = read if done else float(_title_length(g["title"]) or g["target"])
    info = {"title_display":   _get_aliases().get(g["title"], g["title"]),
            "title_length":    length,
            "title_read":      read,
            "title_completed": done}
    return {**g, "target": max(0.0, length - baseline)}, baseline, info


def db_goal_title_basis(title, start_date=None):
    """The goal form's figures for one title: its `length`, `lifetime` (read so
    far, through logical today) and `baseline` (read before the start date)."""
    try:
        start_d = datetime.strptime((start_date or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        start_d = get_today_date()
    g = {"title": title, "metric": "chars_read", "target": 0}
    _, baseline, info = _goal_title_split(g, start_d)
    return {"baseline": baseline, "lifetime": info["title_read"],
            "length": info["title_length"], "completed": info["title_completed"],
            "start_date": start_d.isoformat()}


def db_goal_titles():
    """Titles a goal can be set to finish: a known length, not all read yet and
    not marked Completed. Latest read first."""
    rows = [m for m in get_media_stats()
            if m["length"] > m["total_chars"] and m["status"] != "completed"]
    rows.sort(key=lambda m: m["last_date"] or "", reverse=True)
    return [{"title": m["title"], "display_title": m["display_title"],
             "length": m["length"], "read": m["total_chars"]} for m in rows]


def _goal_window(g, start_d, adj=None):
    """(goal, baseline, title info) — any goal as the regular goal it runs as."""
    if g.get("chunk_period") == "title":
        return _goal_title_split(g, start_d, adj)
    return (*_goal_milestone_split(g, start_d, adj), None)


def db_goal_milestone_basis(metric, activity_type=None, start_date=None):
    """What a milestone would start from: `baseline` (everything before the
    start date — what the plan splits the rest of the milestone from) and
    `lifetime` (everything through logical today). Feeds the goal form's preview
    line and the add-time check that the milestone isn't already behind you."""
    if metric not in SAFE_METRICS:
        raise ValueError(f"Invalid metric: {metric}")
    g       = {"metric": metric, "activity_type": activity_type or None}
    today_d = get_today_date()
    try:
        start_d = datetime.strptime((start_date or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        start_d = today_d
    adj = get_gsm_day_adjustments()
    return {"baseline": _goal_lifetime_before(g, start_d, adj),
            "lifetime": _goal_lifetime_before(g, today_d + timedelta(days=1), adj),
            "start_date": start_d.isoformat()}


def db_get_goal_progress():
    goals     = db_get_goals()
    results   = []
    today_str = get_today()
    today_d   = get_today_date()
    all_adj   = get_gsm_day_adjustments()

    for g in goals:
        if g["metric"] not in SAFE_METRICS:
            continue
        # What this goal counts: every row, one activity's, or one title's.
        only_where, only_params = _goal_only(g)
        adj = _goal_adjustments(g) if g["title"] else all_adj

        try:
            deadline_d = datetime.strptime(g["deadline"], "%Y-%m-%d").date()
        except Exception:
            deadline_d = today_d
        try:
            start_d = datetime.strptime(g["start_date"], "%Y-%m-%d").date()
        except Exception:
            start_d = today_d

        # A milestone or a title runs from here on as the regular goal it splits
        # into (_goal_window); `milestone` keeps the user's lifetime number.
        milestone = g["target"] if g["chunk_period"] == "milestone" else None
        g, baseline, title_info = _goal_window(g, start_d, adj)

        # For past-deadline goals, don't count sessions recorded after the deadline
        count_up_to = min(today_str, g["deadline"])

        # GSM rollover attribution applies to Reading goals (and untyped goals,
        # since GSM is always 'Reading'). Net per-day adjustment summed over a
        # date range; mirrors the daily/weekly series pattern in CLAUDE.md.
        apply_attr = (not g["activity_type"]) or g["activity_type"] == "Reading"
        metric_key = g["metric"]
        def _sum_adj(start_d_, end_d_, mkey=None):
            mk = mkey or metric_key
            if not apply_attr:
                return 0.0
            total = 0.0
            cur = start_d_
            while cur <= end_d_:
                ac, at, ak = adj.get(cur.strftime("%Y-%m-%d"), (0, 0, 0))
                total += {"chars_read": ac, "time_seconds": at, "cards_mined": ak}.get(mk, 0)
                cur += timedelta(days=1)
            return total

        # Companion chars: passive char tally for time-graded goals (track_chars).
        # Same date window/activity filter as the goal; never affects pacing.
        want_chars = (g["metric"] == "time_seconds" and g.get("track_chars"))

        # Same basis as every other global figure: a chars goal skips titles
        # marked unrepresentative, a time goal skips time_excluded rows.
        metric_expr = _goal_expr(g)

        where_parts = ["session_date >= ?", "session_date <= ?"] + only_where
        params      = [g["start_date"], count_up_to] + only_params

        sql       = f"SELECT COALESCE(SUM({metric_expr}),0) FROM sessions WHERE {' AND '.join(where_parts)}"
        completed = (_q1(sql, *params) or (0,))[0] or 0.0
        count_up_to_d = min(today_d, deadline_d)
        if start_d <= count_up_to_d:
            completed = max(0.0, completed + _sum_adj(start_d, count_up_to_d))

        today_where  = ["session_date=?"] + only_where
        today_params = [today_str] + only_params
        today_sql    = f"SELECT COALESCE(SUM({metric_expr}),0) FROM sessions WHERE {' AND '.join(today_where)}"
        today_completed = (_q1(today_sql, *today_params) or (0,))[0] or 0.0

        # Apply GSM rollover attribution to today's number (GSM is always 'Reading')
        if (not g["activity_type"]) or g["activity_type"] == "Reading":
            adj_c, adj_t, adj_cards = adj.get(today_str, (0, 0, 0))
            metric_adj = {"chars_read": adj_c, "time_seconds": adj_t, "cards_mined": adj_cards}.get(g["metric"], 0)
            today_completed = max(0.0, today_completed + metric_adj)

        # Weekly period: clamp start to goal start, end to min(sunday, deadline)
        week_cal_start = today_d - timedelta(days=today_d.weekday())
        week_cal_end   = week_cal_start + timedelta(days=6)
        week_start_d   = max(week_cal_start, start_d)
        week_end_d     = min(week_cal_end, deadline_d)
        week_period_days = max(1, (week_end_d - week_start_d).days + 1)
        week_day_index   = max(1, min(week_period_days, (today_d - week_start_d).days + 1))
        week_sum_end_d   = min(week_end_d, today_d)
        week_start_str   = week_start_d.strftime("%Y-%m-%d")
        week_sum_end_str = week_sum_end_d.strftime("%Y-%m-%d")
        week_where       = ["session_date>=?", "session_date<=?"] + only_where
        week_params      = [week_start_str, week_sum_end_str] + only_params
        week_sql         = f"SELECT COALESCE(SUM({metric_expr}),0) FROM sessions WHERE {' AND '.join(week_where)}"
        week_completed   = (_q1(week_sql, *week_params) or (0,))[0] or 0.0

        # Monthly period: clamp start to goal start, end to min(end-of-month, deadline)
        month_cal_start = today_d.replace(day=1)
        if today_d.month == 12:
            month_cal_end = today_d.replace(year=today_d.year + 1, month=1, day=1) - timedelta(days=1)
        else:
            month_cal_end = today_d.replace(month=today_d.month + 1, day=1) - timedelta(days=1)
        month_start_d    = max(month_cal_start, start_d)
        month_end_d      = min(month_cal_end, deadline_d)
        month_period_days = max(1, (month_end_d - month_start_d).days + 1)
        month_day_index   = max(1, min(month_period_days, (today_d - month_start_d).days + 1))
        month_sum_end_d   = min(month_end_d, today_d)
        month_start_str   = month_start_d.strftime("%Y-%m-%d")
        month_sum_end_str = month_sum_end_d.strftime("%Y-%m-%d")
        month_where       = ["session_date>=?", "session_date<=?"] + only_where
        month_params      = [month_start_str, month_sum_end_str] + only_params
        month_sql         = f"SELECT COALESCE(SUM({metric_expr}),0) FROM sessions WHERE {' AND '.join(month_where)}"
        month_completed   = (_q1(month_sql, *month_params) or (0,))[0] or 0.0

        # GSM rollover attribution: per-day deltas for Reading goals (and untyped goals)
        if week_start_d <= week_sum_end_d:
            week_completed = max(0.0, week_completed + _sum_adj(week_start_d, week_sum_end_d))
        if month_start_d <= month_sum_end_d:
            month_completed = max(0.0, month_completed + _sum_adj(month_start_d, month_sum_end_d))

        # Companion chars: reuse each period's WHERE clause but SUM(chars_read),
        # and apply the chars component of the rollover adjustment. Passive only.
        chars_completed = chars_today = chars_week = chars_month = 0.0
        if want_chars:
            def _chars_sum(where, prms):
                sql = (f"SELECT COALESCE(SUM({_counted_chars()}),0) FROM sessions "
                       f"WHERE {' AND '.join(where)}")
                return (_q1(sql, *prms) or (0,))[0] or 0.0
            chars_completed = _chars_sum(where_parts, params)
            chars_today     = _chars_sum(today_where, today_params)
            chars_week      = _chars_sum(week_where, week_params)
            chars_month     = _chars_sum(month_where, month_params)
            if start_d <= count_up_to_d:
                chars_completed = max(0.0, chars_completed + _sum_adj(start_d, count_up_to_d, "chars_read"))
            adj_c, _, _ = adj.get(today_str, (0, 0, 0)) if apply_attr else (0, 0, 0)
            chars_today = max(0.0, chars_today + (adj_c if apply_attr else 0))
            if week_start_d <= week_sum_end_d:
                chars_week = max(0.0, chars_week + _sum_adj(week_start_d, week_sum_end_d, "chars_read"))
            if month_start_d <= month_sum_end_d:
                chars_month = max(0.0, chars_month + _sum_adj(month_start_d, month_sum_end_d, "chars_read"))

        # Goal length counts BOTH ends: the start date and the deadline are
        # reading days, so Nov 1 → Nov 14 is 14 days and the plan's daily amount
        # is target/14. days_left excludes today; every "days still to read"
        # figure is days_left + 1 while the goal is live. The card used to mix
        # this with deadline − start (13), which put the expected marker at
        # 100% a day early and showed a fresh short goal as already ahead.
        days_left  = max(0, (deadline_d - today_d).days)
        total_days = max(1, (deadline_d - start_d).days + 1)
        days_to_read = days_left + 1 if today_d <= deadline_d else 0

        # Auto-raise (raise_cap_days): reading that takes you more than the cap
        # past the plan line is added onto the target when its day closes, so
        # you're never more than `cap` days ahead going into a new day. The
        # plan's daily amount stays the base target's — the line steps up by
        # each raise rather than steepening, so one good day early in a long
        # goal raises it by what you read past the cap, not by that pace
        # stretched over the rest of the goal. Derived from closed days on
        # every read, never stored: changing the cap or correcting a day's data
        # re-derives it. `target` below is the raised figure; the user's own
        # number is `base_target`.
        base_target = g["target"]
        daily_plan  = base_target / total_days
        raise_by_day = []
        if g.get("raise_cap_days") is not None and base_target > 0:
            last_closed = min(today_d - timedelta(days=1), deadline_d)
            _, closed   = _goal_cumulative(g, start_d, last_closed, adj)
            raise_by_day = _goal_raise_series(g, start_d, total_days, closed)
        raised_by = raise_by_day[-1] if raise_by_day else 0.0

        def _raised_through(d):
            i = (d - start_d).days
            return 0.0 if i < 0 or not raise_by_day else raise_by_day[min(i, len(raise_by_day) - 1)]
        # What was raised since the week/month began, so the period bars can
        # hold their target steady through the period (see makeGoalCard).
        week_raise  = raised_by - _raised_through(week_start_d - timedelta(days=1))
        month_raise = raised_by - _raised_through(month_start_d - timedelta(days=1))
        target      = base_target + raised_by

        remaining = max(0.0, target - completed)
        # Unclamped so overshoot (>100%) is visible in the displayed number;
        # the UI clamps the bar fill width separately to keep it inside the track.
        pct       = round(completed / target * 100, 1) if target > 0 else 0.0
        # Nothing left of the title when the goal started: done, not 0%.
        if title_info and target <= 0:
            pct = 100.0

        original_chunk = None
        chunk_needed   = None

        if g["chunk_period"] == "daily":
            original_chunk = base_target / total_days
            chunk_needed   = remaining / days_to_read if days_to_read > 0 else 0.0
        elif g["chunk_period"] == "weekly":
            total_weeks    = max(1.0, total_days / 7.0)
            weeks_left     = days_to_read / 7.0
            original_chunk = base_target / total_weeks
            chunk_needed   = remaining / weeks_left if weeks_left > 0 else 0.0
        elif g["chunk_period"] == "monthly":
            total_months   = max(1.0, total_days / 30.44)
            months_left    = days_to_read / 30.44
            original_chunk = base_target / total_months
            chunk_needed   = remaining / months_left if months_left > 0 else 0.0

        # Where the plan line sits at the end of today — the card's expected
        # marker. Straight from start to deadline, stepped up by any raises.
        day_index     = min(total_days, max(0, (today_d - start_d).days + 1))
        plan_expected = daily_plan * day_index + raised_by

        # Days banked: how far above the plan line you are, counted in days of
        # the plan's daily amount (base target / total_days) — "you could read
        # nothing for this many days and still be on plan". Only reading
        # already done counts; nothing is extrapolated (that's projected_end's
        # job). Today is measured against the end-of-today plan, but its
        # unfinished share is forgiven until the day closes, so an on-plan
        # morning reads "on plan" instead of a day behind, and reading today
        # only ever moves the figure up. With a cap, it can sit above the cap
        # during today; the raise lands when the day closes.
        banked_amount = None
        banked_days   = None
        if target > 0 and completed < target and start_d <= today_d <= deadline_d:
            banked_amount = (completed - plan_expected
                             + max(0.0, daily_plan - today_completed))
            banked_days   = banked_amount / daily_plan

        # Projected finish date at the observed average pace (completed ÷ days
        # elapsed since start, today inclusive). ceil(target/pace) is the
        # 1-based day index on which the cumulative total reaches the target,
        # so start + (that − 1) days is the projected date. Only meaningful
        # while the goal is live (past-deadline goals stop counting) and has
        # any progress to extrapolate from.
        projected_end        = None
        projected_days_delta = None
        if remaining > 0 and completed > 0 and start_d <= today_d <= deadline_d:
            pace = completed / max(1, (today_d - start_d).days + 1)
            if pace > 0:
                proj_d = start_d + timedelta(days=math.ceil(target / pace) - 1)
                projected_end        = proj_d.strftime("%Y-%m-%d")
                projected_days_delta = (proj_d - deadline_d).days

        results.append({
            **g,
            "target":          target,       # raised; == base_target with auto-raise off
            "base_target":     base_target,  # what the user set — the edit form's number
            # Milestones: the milestone only sets the target. target /
            # base_target / completed / pct above are the goal window's
            # (milestone − baseline, read from the start date), and the card
            # and burn-up show that window like any other goal. `milestone` is
            # the user's own number — what the edit dialog loads, in place of
            # base_target; `milestone_baseline` is what it was split from.
            "milestone":          milestone,
            "milestone_baseline": baseline,
            # Title goals only: title_display / _length / _read / _completed.
            **(title_info or {}),
            "raised_by":       raised_by,
            "week_raise":      week_raise,
            "month_raise":     month_raise,
            "daily_plan":      daily_plan,
            "plan_expected":   plan_expected,
            "completed":       completed,  # db_get_goal_burnup's last point == this
            "remaining":       remaining,
            "pct":             pct,
            "days_left":       days_left,
            "total_days":      total_days,
            "chunk_needed":    chunk_needed,
            "original_chunk":  original_chunk,
            "today_completed":  today_completed,
            "week_completed":   week_completed,
            "month_completed":  month_completed,
            "week_period_days":  week_period_days,
            "month_period_days": month_period_days,
            "week_day_index":    week_day_index,
            "month_day_index":   month_day_index,
            "chars_completed":   chars_completed,
            "chars_today":       chars_today,
            "chars_week":        chars_week,
            "chars_month":       chars_month,
            "projected_end":        projected_end,
            "projected_days_delta": projected_days_delta,
            "banked_amount":        banked_amount,
            "banked_days":          banked_days,
            "is_complete":     completed >= target,
            # The deadline day is still a reading day; overdue starts after it.
            "is_overdue":      today_d > deadline_d and completed < target,
        })
    return results


def _goal_cumulative(g, start_d, end_d, adj=None):
    """Per-day cumulative progress for a goal, start_d..end_d inclusive, as
    (dates, totals). The burn-up's actual line, and the closed-day series the
    auto-raise reads — one function, so a raise is decided on exactly the
    numbers the chart plots.

    Same metric column, activity filter and attribution rule as
    db_get_goal_progress's `completed`, with `max(0, ...)` applied to the
    running total (not per day) — floor the days independently and a single
    over-displaced day would make the series sum to more than `completed`.
    Net-adjustment-per-day pattern (CLAUDE.md): raw per-day sums plus
    `get_gsm_day_adjustments()`, which already folds in the manual time
    overlay, so it must not be re-applied here."""
    dates, totals = [], []
    if end_d < start_d:
        return dates, totals
    only_where, only_params = _goal_only(g)
    where  = ["session_date>=?", "session_date<=?"] + only_where
    params = [start_d.isoformat(), end_d.isoformat()] + only_params
    metric_expr = _goal_expr(g)
    rows = _q(
        f"SELECT session_date, COALESCE(SUM({metric_expr}),0) FROM sessions "
        f"WHERE {' AND '.join(where)} GROUP BY session_date", *params
    )
    raw = {r[0]: (r[1] or 0.0) for r in rows}

    # GSM is always 'Reading', so attribution applies to Reading goals and to
    # untyped ones. lines_read has no attribution component and falls to 0.
    apply_attr = (not g["activity_type"]) or g["activity_type"] == "Reading"
    if not apply_attr:
        adj = {}
    elif adj is None:
        adj = _goal_adjustments(g)

    cum = 0.0
    cur = start_d
    while cur <= end_d:
        ds = cur.isoformat()
        ac, at, ak = adj.get(ds, (0, 0, 0))
        cum += raw.get(ds, 0.0) + {"chars_read": ac, "time_seconds": at,
                                   "cards_mined": ak}.get(g["metric"], 0)
        dates.append(ds)
        totals.append(max(0.0, cum))
        cur += timedelta(days=1)
    return dates, totals


def _goal_raise_series(g, start_d, total_days, closed):
    """How much auto-raise has added to a goal by the end of each closed day,
    aligned with `closed` (cumulative totals from start_d, one per day).

    On each closed day from `raise_cap_from` on, anything past `cap` days of
    the base plan's daily amount above the (already raised) plan line is added
    to the target, so the day ends exactly `cap` days ahead. Two stops:

    - **Days before `raise_cap_from` never raise.** Switching the cap on for a
      goal you're ahead on caps you from then. Deriving from the goal's start
      instead would raise by the peak you hit weeks ago — if you'd slowed since,
      switching it on would put you behind at once.
    - **A goal that reached its target stops raising.** Without this, the day
      you finish early would close by raising the target past what you read,
      and a goal marked Complete would un-complete overnight.
    """
    cap  = g.get("raise_cap_days")
    base = g["target"]
    if cap is None or base <= 0:
        return [0.0] * len(closed)
    plan = base / total_days
    try:
        from_d = datetime.strptime(g.get("raise_cap_from") or "", "%Y-%m-%d").date()
    except ValueError:
        from_d = start_d
    raised, done, out = 0.0, False, []
    for i, c in enumerate(closed):
        done = done or c >= base + raised
        if not done and start_d + timedelta(days=i) >= from_d:
            excess = c - (plan * (i + 1) + raised) - cap * plan
            if excess > 1e-9:
                raised += excess
        out.append(raised)
    return out


def db_get_goal_burnup(goal_id):
    """Per-day cumulative progress for one goal — the burn-up chart's actual line.

    The value on day d is exactly db_get_goal_progress's `completed` evaluated
    with count_up_to=d, so the **last point equals the number on the goal card
    by construction** rather than by two formulas happening to agree — both
    come off `_goal_cumulative`'s basis. The window's upper bound is
    min(logical today, deadline) — the window_bounds clamp, so GSM's
    rollover-window writes at a future calendar date can't leak in.

    `raised` is the auto-raise added by the end of each day (today carries
    yesterday's: a day raises only once it closes), so the UI can step the
    pace and target lines up on the day each raise landed. Its last value is
    the card's `raised_by`, from the same `_goal_raise_series` call shape.

    The required-pace line and the projection are drawn in the UI from
    `target` / `base_target` / `start_date` / `deadline` / `projected_end`, and
    the days-banked chip reads `banked_days`, all of which db_get_goal_progress
    already computes — duplicating that math would give the card and the chart
    two different answers.
    """
    g = next((x for x in db_get_goals() if x["id"] == int(goal_id)), None)
    if not g or g["metric"] not in SAFE_METRICS:
        return None

    today_d = get_today_date()
    try:
        deadline_d = datetime.strptime(g["deadline"], "%Y-%m-%d").date()
    except Exception:
        deadline_d = today_d
    try:
        start_d = datetime.strptime(g["start_date"], "%Y-%m-%d").date()
    except Exception:
        start_d = today_d

    # A milestone or a title plots its goal window like any other goal.
    g, _, _ = _goal_window(g, start_d)

    end_d = min(today_d, deadline_d)
    out   = {"id": g["id"], "label": g["label"], "metric": g["metric"],
             "target": g["target"], "base_target": g["target"],
             "start_date": g["start_date"], "deadline": g["deadline"],
             "dates": [], "actual": [], "raised": []}
    if end_d < start_d:
        return out                      # backdated start in the future: nothing yet

    dates, actual = _goal_cumulative(g, start_d, end_d)
    total_days = max(1, (deadline_d - start_d).days + 1)
    n_closed   = sum(1 for d in dates if d < today_d.isoformat())
    raised     = _goal_raise_series(g, start_d, total_days, actual[:n_closed])
    last       = raised[-1] if raised else 0.0
    out.update(dates=dates, actual=actual,
               raised=raised + [last] * (len(dates) - n_closed),
               target=g["target"] + last)
    return out


# ── Custom categories ─────────────────────────────────────────────────────────
def db_get_custom_categories():
    rows = _q("SELECT name, color FROM custom_categories ORDER BY name")
    return [{"name": r[0], "color": r[1]} for r in rows]

def db_add_custom_category(name, color="#6B6B8A"):
    name = name.strip()
    if not name or name in BUILTIN_CATS:
        return
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT OR IGNORE INTO custom_categories (name,color,created_at) VALUES (?,?,?)",
        (name, color, datetime.now().isoformat())
    )
    con.commit()
    con.close()

def db_delete_custom_category(name):
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM custom_categories WHERE name=?", (name,))
    con.commit()
    con.close()


# ── Dev notes ─────────────────────────────────────────────────────────────────
# importance: 0 = none (grey), 1 = medium (yellow), 2 = high (red)
def _norm_tab_id(tab_id):
    """None / '' → None; anything else → int (or None if unparseable)."""
    if tab_id in (None, ""):
        return None
    try:
        return int(tab_id)
    except (TypeError, ValueError):
        return None

def _ensure_default_dev_tab(con):
    """Guarantee at least one tab exists and no note is left tab-less.

    Every note belongs to exactly one tab — there is no aggregate view — so a
    fresh install (or a DB from before tabs existed) needs a home tab. Returns
    the id of the first tab.
    """
    n = con.execute("SELECT COUNT(*) FROM dev_tabs").fetchone()[0]
    if n == 0:
        con.execute("INSERT INTO dev_tabs (name, position, created_at) VALUES (?,?,?)",
                    ("Tab 1", 1, datetime.now().isoformat()))
    first_id = con.execute("SELECT id FROM dev_tabs ORDER BY position, id LIMIT 1").fetchone()[0]
    con.execute("UPDATE dev_notes SET tab_id=? WHERE tab_id IS NULL", (first_id,))
    return first_id

def db_get_dev_notes():
    rows = _q("SELECT id, body, created_at, importance, tab_id FROM dev_notes ORDER BY id DESC")
    return [{"id": r[0], "body": r[1], "created_at": r[2],
             "importance": r[3], "tab_id": r[4]} for r in rows]

def db_add_dev_note(body, tab_id=None):
    body = (body or "").strip()
    if not body:
        return
    con = sqlite3.connect(DB_PATH)
    first_id = _ensure_default_dev_tab(con)
    tid = _norm_tab_id(tab_id)
    if tid is None:
        tid = first_id
    con.execute(
        "INSERT INTO dev_notes (body, created_at, tab_id) VALUES (?,?,?)",
        (body, datetime.now().isoformat(), tid)
    )
    con.commit()
    con.close()

def db_set_dev_note_importance(note_id, importance):
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE dev_notes SET importance=? WHERE id=?",
                (max(0, min(2, int(importance))), int(note_id)))
    con.commit()
    con.close()

def db_set_dev_note_tab(note_id, tab_id):
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE dev_notes SET tab_id=? WHERE id=?",
                (_norm_tab_id(tab_id), int(note_id)))
    con.commit()
    con.close()

def db_delete_dev_note(note_id):
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM dev_notes WHERE id=?", (int(note_id),))
    con.commit()
    con.close()

# ── Dev-note tabs ───────────────────────────────────────────────────────────
def db_get_dev_tabs():
    con = sqlite3.connect(DB_PATH)
    _ensure_default_dev_tab(con)
    con.commit()
    rows = con.execute("SELECT id, name FROM dev_tabs ORDER BY position, id").fetchall()
    con.close()
    return [{"id": r[0], "name": r[1]} for r in rows]

def db_add_dev_tab(name):
    name = (name or "").strip() or "Untitled"
    con = sqlite3.connect(DB_PATH)
    pos = con.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM dev_tabs").fetchone()[0]
    cur = con.execute("INSERT INTO dev_tabs (name, position, created_at) VALUES (?,?,?)",
                      (name, pos, datetime.now().isoformat()))
    new_id = cur.lastrowid
    con.commit()
    con.close()
    return new_id

def db_rename_dev_tab(tab_id, name):
    name = (name or "").strip()
    if not name:
        return
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE dev_tabs SET name=? WHERE id=?", (name, int(tab_id)))
    con.commit()
    con.close()

def db_delete_dev_tab(tab_id):
    """Delete a tab, moving its notes to the first remaining tab.

    Returns the destination tab id, or None if refused (can't delete the last
    tab — there must always be one, since notes have nowhere else to live).
    """
    con = sqlite3.connect(DB_PATH)
    total = con.execute("SELECT COUNT(*) FROM dev_tabs").fetchone()[0]
    if total <= 1:
        con.close()
        return None
    tab_id = int(tab_id)
    dest = con.execute("SELECT id FROM dev_tabs WHERE id<>? ORDER BY position, id LIMIT 1",
                       (tab_id,)).fetchone()
    dest_id = dest[0] if dest else None
    if dest_id is not None:
        con.execute("UPDATE dev_notes SET tab_id=? WHERE tab_id=?", (dest_id, tab_id))
    con.execute("DELETE FROM dev_tabs WHERE id=?", (tab_id,))
    con.commit()
    con.close()
    return dest_id


# ── To-read list ────────────────────────────────────────────────────────────
# Backlog of media the user means to start. Same tabs-and-rows model as the dev
# notes above: every item belongs to exactly one category, and there is always
# at least one category for items to live in.
TOREAD_SEED_CATEGORIES = ['Games', 'Books', 'Manga', 'Anime']

def _ensure_toread_categories(con):
    """Seed the default categories on an empty table and re-home orphan items.

    Returns the id of the first category, used as the fallback home for items
    added without one (or left behind by a deleted category).
    """
    n = con.execute("SELECT COUNT(*) FROM toread_categories").fetchone()[0]
    if n == 0:
        now = datetime.now().isoformat()
        con.executemany(
            "INSERT INTO toread_categories (name, position, created_at) VALUES (?,?,?)",
            [(name, i, now) for i, name in enumerate(TOREAD_SEED_CATEGORIES, start=1)]
        )
    first_id = con.execute(
        "SELECT id FROM toread_categories ORDER BY position, id LIMIT 1").fetchone()[0]
    con.execute("UPDATE toread_items SET category_id=? WHERE category_id IS NULL", (first_id,))
    return first_id

def _norm_difficulty(value):
    """None/blank stays unrated; anything else clamps into 1..10."""
    if value is None or value == "":
        return None
    try:
        return max(1, min(10, int(value)))
    except (TypeError, ValueError):
        return None

def db_get_toread_categories():
    con = sqlite3.connect(DB_PATH)
    _ensure_toread_categories(con)
    con.commit()
    rows = con.execute(
        "SELECT id, name FROM toread_categories ORDER BY position, id").fetchall()
    con.close()
    return [{"id": r[0], "name": r[1]} for r in rows]

def db_get_toread_items():
    rows = _q("SELECT id, title, category_id, difficulty, created_at "
              "FROM toread_items ORDER BY id DESC")
    return [{"id": r[0], "title": r[1], "category_id": r[2],
             "difficulty": r[3], "created_at": r[4]} for r in rows]

def db_add_toread_item(title, category_id=None, difficulty=None):
    title = (title or "").strip()
    if not title:
        return
    con = sqlite3.connect(DB_PATH)
    first_id = _ensure_toread_categories(con)
    try:
        cat_id = int(category_id)
    except (TypeError, ValueError):
        cat_id = first_id
    # A category id from a stale UI render would strand the item in no tab.
    if not con.execute("SELECT 1 FROM toread_categories WHERE id=?", (cat_id,)).fetchone():
        cat_id = first_id
    con.execute(
        "INSERT INTO toread_items (title, category_id, difficulty, created_at) VALUES (?,?,?,?)",
        (title, cat_id, _norm_difficulty(difficulty), datetime.now().isoformat())
    )
    con.commit()
    con.close()

def db_delete_toread_item(item_id):
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM toread_items WHERE id=?", (int(item_id),))
    con.commit()
    con.close()

def db_add_toread_category(name):
    name = (name or "").strip() or "Untitled"
    con = sqlite3.connect(DB_PATH)
    _ensure_toread_categories(con)
    pos = con.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM toread_categories").fetchone()[0]
    cur = con.execute("INSERT INTO toread_categories (name, position, created_at) VALUES (?,?,?)",
                      (name, pos, datetime.now().isoformat()))
    new_id = cur.lastrowid
    con.commit()
    con.close()
    return new_id

def db_rename_toread_category(cat_id, name):
    name = (name or "").strip()
    if not name:
        return
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE toread_categories SET name=? WHERE id=?", (name, int(cat_id)))
    con.commit()
    con.close()

def db_delete_toread_category(cat_id):
    """Delete a category, moving its items to the first remaining one.

    Returns the destination category id, or None if refused (the last category
    can't go — its items would have nowhere to live).
    """
    con = sqlite3.connect(DB_PATH)
    _ensure_toread_categories(con)
    total = con.execute("SELECT COUNT(*) FROM toread_categories").fetchone()[0]
    if total <= 1:
        con.commit()
        con.close()
        return None
    cat_id = int(cat_id)
    dest = con.execute("SELECT id FROM toread_categories WHERE id<>? ORDER BY position, id LIMIT 1",
                       (cat_id,)).fetchone()
    dest_id = dest[0] if dest else None
    if dest_id is not None:
        con.execute("UPDATE toread_items SET category_id=? WHERE category_id=?", (dest_id, cat_id))
    con.execute("DELETE FROM toread_categories WHERE id=?", (cat_id,))
    con.commit()
    con.close()
    return dest_id


# ── Media completion ──────────────────────────────────────────────────────────
def db_set_media_complete(title, complete):
    """Mark a media entry finished, or clear the mark. Display-only flag: the
    completion bar pins at 100% (its denominator becomes the chars actually
    read, so milestone percentages re-derive against the finished total). No
    session data is touched, so toggling is always safe to undo.

    Completing goes through db_set_media_status so it also clears an On hold /
    Dropped mark — a title holds one status at a time."""
    if complete:
        db_set_media_status(title, "completed")
    else:
        con = sqlite3.connect(DB_PATH)
        con.execute("DELETE FROM media_completions WHERE title=?", (title,))
        con.commit()
        con.close()
    return {"ok": True, "completed": bool(complete)}


# ── Media status ──────────────────────────────────────────────────────────────
MEDIA_STATUSES = ("in_progress", "on_hold", "completed", "dropped")

# Statuses that new reading lifts back to in_progress. Dropped is deliberately
# absent: a stray GSM line on a dropped game shouldn't un-drop it.
_AUTO_RESUME_STATUSES = {"on_hold"}


def _derive_media_status(completed, status_row, raw_chars, raw_secs):
    """One title's effective status. `status_row` is (status, chars_at_set,
    secs_at_set) from media_status, or None; raw_* are the title's un-overlaid
    session sums, the same basis the snapshot was taken on.

    Resuming is decided here, on read, so no import path needs to know statuses
    exist. Chars are the signal when the title tracks any: they only grow with
    real reading, whereas a GSM row's time can creep up from a tail/AFK flush
    after you stop. Chars-less media (manga, paper books) fall back to time."""
    if completed:
        return "completed"
    if not status_row:
        return "in_progress"
    status, chars_at, secs_at = status_row
    if status in _AUTO_RESUME_STATUSES:
        if (raw_chars or 0) > 0 or (chars_at or 0) > 0:
            resumed = (raw_chars or 0) > (chars_at or 0)
        else:
            resumed = (raw_secs or 0) > (secs_at or 0) + 1
        if resumed:
            return "in_progress"
    return status


def db_get_media_status(title):
    completed = _q1("SELECT 1 FROM media_completions WHERE title=?", title)
    row = _q1("SELECT status, chars_at_set, secs_at_set FROM media_status WHERE title=?", title)
    raw = _q1("SELECT COALESCE(SUM(chars_read),0), COALESCE(SUM(time_seconds),0) "
              "FROM sessions WHERE title=?", title)
    return _derive_media_status(bool(completed), row, raw[0], raw[1])


def db_set_media_status(title, status):
    """Set a title's status — one at a time. Completed writes media_completions
    and clears media_status; On hold / Dropped do the reverse, so leaving
    Completed un-pins the bar exactly as "Mark incomplete" did; In progress
    clears both. Display-only like the completion flag: no session data is
    touched."""
    if status not in MEDIA_STATUSES:
        return {"ok": False, "error": f"Unknown status: {status}"}
    con = sqlite3.connect(DB_PATH)
    try:
        _write_media_status(con, title, status, datetime.now().isoformat())
        con.commit()
    finally:
        con.close()
    return {"ok": True, "status": status}


def _write_media_status(con, title, status, now):
    con.execute("DELETE FROM media_status WHERE title=?", (title,))
    if status == "completed":
        # OR IGNORE keeps the original completed_at if it was already done.
        con.execute(
            "INSERT OR IGNORE INTO media_completions (title, completed_at) VALUES (?, ?)",
            (title, now),
        )
    else:
        con.execute("DELETE FROM media_completions WHERE title=?", (title,))
    if status in ("on_hold", "dropped"):
        chars, secs = con.execute(
            "SELECT COALESCE(SUM(chars_read),0), COALESCE(SUM(time_seconds),0) "
            "FROM sessions WHERE title=?", (title,)).fetchone()
        con.execute(
            "INSERT INTO media_status (title, status, set_at, chars_at_set, secs_at_set) "
            "VALUES (?, ?, ?, ?, ?)",
            (title, status, now, int(chars), float(secs)),
        )


def db_set_series_status(series_id, status):
    """Apply a status to a whole series by writing its volumes. A series has no
    status of its own — the UI reads one off its volumes — so this is the only
    shape a series-level pick can take.

    Completed marks every volume. Anything else spares the volumes already
    Completed: dropping or pausing a series must not erase what was actually
    finished, and In progress only clears the On hold / Dropped marks. One
    transaction, so a series never ends up half-applied."""
    if status not in MEDIA_STATUSES:
        return {"ok": False, "error": f"Unknown status: {status}"}
    con = sqlite3.connect(DB_PATH)
    try:
        titles = [r[0] for r in con.execute(
            "SELECT title FROM series_members WHERE series_id=?", (series_id,))]
        if not titles:
            return {"ok": False, "error": "Series not found"}
        ph = ",".join("?" * len(titles))
        done = {r[0] for r in con.execute(
            f"SELECT title FROM media_completions WHERE title IN ({ph})", titles)}
        now = datetime.now().isoformat()
        changed = 0
        for t in titles:
            if status == "completed" or t not in done:
                _write_media_status(con, t, status, now)
                changed += 1
        con.commit()
    finally:
        con.close()
    return {"ok": True, "status": status, "changed": changed}


def db_set_media_char_count(title, char_count):
    """Set the user-entered total length (chars) powering a media entry's
    completion bar; <= 0 clears it (removing the bar for non-GSM media).
    Display-only, like the completion flag — no session data involved."""
    n = int(char_count or 0)
    con = sqlite3.connect(DB_PATH)
    if n > 0:
        con.execute(
            "INSERT OR REPLACE INTO media_char_counts (title, char_count, updated_at) VALUES (?, ?, ?)",
            (title, n, datetime.now().isoformat()),
        )
    else:
        con.execute("DELETE FROM media_char_counts WHERE title=?", (title,))
    con.commit()
    con.close()
    return {"ok": True, "char_count": n}


# ── Title detail ──────────────────────────────────────────────────────────────
def _compute_title_core(title):
    """Inner helper: compute the effective daily history + metadata for a title,
    WITHOUT milestones. Used by both db_get_title_detail and the milestone
    slicing helper (to avoid mutual recursion)."""
    sessions = _q("""
        SELECT id, session_date, source, activity_type,
               chars_read, lines_read, time_seconds,
               reading_speed, cards_mined, sentences_read, game_id
        FROM sessions WHERE title=? ORDER BY session_date ASC
    """, title)

    if not sessions:
        return None

    source = sessions[0][2]

    game_meta = None
    if source == "gsm":
        gm = _q1(
            "SELECT game_id, description, image_data, genres, first_date, char_count "
            "FROM gsm_games WHERE game_name=?", title
        )
        if gm:
            game_meta = {
                "game_id":    gm[0],
                "desc":       gm[1] or "",
                "image":      gm[2] or "",
                "genres":     json.loads(gm[3]) if gm[3] else [],
                "first_date": gm[4] or "",
                "char_count": int(gm[5] or 0),
            }

    book_cover = _q1("SELECT image_data FROM book_covers WHERE title=?", title)
    if book_cover and book_cover[0]:
        if game_meta:
            game_meta["image"] = book_cover[0]
        else:
            game_meta = {"game_id": None, "desc": "", "image": book_cover[0], "genres": [], "first_date": "", "char_count": 0}

    # Attribution deduction is keyed per (source_date, game_id): only THIS title's
    # own games can displace its rows, and only onto/off the matching game's row.
    # (A different game read on the same real date carries its own attribution row,
    # which must not be deducted from this title.)
    title_games = {s[10] for s in sessions if s[2] == 'gsm' and s[10]}
    out_by = {}   # (source_date, game_id) -> [chars, secs, cards]
    in_by_rd  = {}
    gsm_sds = [s[1] for s in sessions if s[2] == 'gsm']
    if gsm_sds and title_games:
        ph  = ",".join("?" * len(gsm_sds))
        gph = ",".join("?" * len(title_games))
        attr_rows = _q(
            f"SELECT rollover_date, source_date, game_id, chars, time_seconds, cards "
            f"FROM gsm_rollover_attributions "
            f"WHERE source_date IN ({ph}) AND game_id IN ({gph}) "
            f"AND rollover_date <> source_date",
            *gsm_sds, *title_games
        )
        for rd, sd, gid, c, t, cards in attr_rows:
            k = (sd, gid)
            out_by.setdefault(k, [0, 0, 0])
            out_by[k][0] += c; out_by[k][1] += t; out_by[k][2] += cards
            in_by_rd.setdefault(rd, []).append((sd, gid, c, t, cards))

    daily_map = {}
    def _bump(d, chars, secs, cards, sentences):
        v = daily_map.setdefault(d, {"chars": 0, "secs": 0, "cards": 0, "sentences": 0})
        v["chars"]     += chars
        v["secs"]      += secs
        v["cards"]     += cards
        v["sentences"] += sentences

    for s in sessions:
        sd = s[1]
        chars, secs = s[4], s[6]
        cards = s[8] or 0
        sentences = s[9] or 0
        k = (sd, s[10])
        if s[2] == 'gsm' and k in out_by:
            oc, ot, ocards = out_by[k]
            chars = max(0, chars - oc)
            secs  = max(0.0, secs - ot)
            cards = max(0, cards - ocards)
        if chars > 0 or secs > 0 or cards > 0:
            _bump(sd, chars, secs, cards, sentences)

    for rd, attrs in in_by_rd.items():
        for sd, gid, c, t, cards in attrs:
            if c <= 0 and t <= 0 and cards <= 0:
                continue
            _bump(rd, int(c), float(t), int(cards), 0)

    # Manual per-game time overlay: shave dead/AFK time off this title's games on
    # the same chars/time the rest of the app uses, so the media-panel reading-speed
    # graph (and avg) recompute correctly. Keyed by (display date, game_id); deduct
    # secs only — chars stay, so speed rises. Rides the same rails as the attribution
    # deduction above (daily_map is keyed by display date, matching the manual key).
    # title_games computed above (shared with the attribution filter).
    # Signed: a negative delta shaves, a positive one credits time GSM
    # under-measured. Either way chars stay put, so the per-day speed moves.
    if title_games:
        for (d, g), delta in get_manual_time_adjusts_all().items():
            if g in title_games and delta and d in daily_map:
                daily_map[d]["secs"] = max(0.0, daily_map[d]["secs"] + delta)

    # Total cards counts EVERY day's cards, even fully-displaced days that get
    # dropped below — the cards were mined reading this title, so they belong in
    # the title total regardless of which logical day the chars landed on.
    total_cards = sum(int(v["cards"]) for v in daily_map.values())

    # Per-day speed derived from post-attribution chars/time (Method A).
    # Using stored `reading_speed` directly would lie any time the attribution
    # deduction had different chars/time ratios than the row it modified — the
    # row's reading_speed describes the pre-deduction blend, not the remainder.
    #
    # Drop days fully displaced by rollover attribution (0 chars AND ~0 secs):
    # all their reading moved to another logical day, so emitting a 0/0 point
    # would leave an empty gap on the reading graphs. This can happen when the
    # attribution moved a day's whole chars/time but not its mined cards (cards
    # stay on the original date), leaving a cards-only husk. Mirrors
    # get_today_stats' all-zero-row drop.
    daily = []
    for d in sorted(daily_map.keys()):
        v = daily_map[d]
        if v["chars"] == 0 and v["secs"] < 1.0:
            continue
        spd = (v["chars"] / (v["secs"] / 3600)) if v["secs"] > 0 and v["chars"] > 0 else 0
        daily.append({
            "date":      d,
            "chars":     int(v["chars"]),
            "seconds":   v["secs"],
            "speed":     spd,
            "cards":     int(v["cards"]),
            "sentences": int(v["sentences"]),
        })

    completion = _q1("SELECT completed_at FROM media_completions WHERE title=?", title)
    user_cc    = _q1("SELECT char_count FROM media_char_counts WHERE title=?", title)
    # Reported so the detail pane can render the toggle and its badge. Purely a
    # flag: nothing above or below it changes, because the exclusion is a global
    # -figures concern and this is the per-title rail it deliberately spares.
    chars_excl = _q1("SELECT 1 FROM media_chars_excluded WHERE title=?", title)

    total_chars = sum(d["chars"]   for d in daily)
    total_secs  = sum(d["seconds"] for d in daily)
    avg_speed   = (total_chars / (total_secs / 3600)) if total_secs > 0 and total_chars > 0 else 0
    days_count = len(daily)
    first_date = daily[0]["date"]  if daily else (sessions[0][1]  if sessions else "")
    last_date  = daily[-1]["date"] if daily else (sessions[-1][1] if sessions else "")

    return {
        "title":         title,
        "display_title": _get_aliases().get(title, title),
        "source":        source,
        "activity_type": sessions[0][3],
        "total_chars":   total_chars,
        "total_secs":    total_secs,
        "avg_speed":     avg_speed,
        "total_cards":   total_cards,
        "session_count": len(sessions),
        "days_count":    days_count,
        "first_date":    first_date,
        "last_date":     last_date,
        "daily":         daily,
        "description":   game_meta["desc"]   if game_meta else "",
        "image":         game_meta["image"]  if game_meta else "",
        "genres":        game_meta["genres"] if game_meta else [],
        "game_id":       game_meta["game_id"] if game_meta else None,
        "game_char_count": game_meta.get("char_count", 0) if game_meta else 0,
        "user_char_count": int(user_cc[0]) if user_cc else 0,
        "completed":     bool(completion),
        "completed_at":  completion[0] if completion else "",
        "status":        db_get_media_status(title),
        "chars_excluded": bool(chars_excl),
    }


def _attach_daily_milestone_split(daily, milestones):
    """Annotate each day in `daily` with a per-milestone split of its chars and
    seconds: d['by_milestone'] = {str(id)|'_uncovered': {'chars': float, 'secs':
    float}}.

    TIME is attributed on the cumulative-minute axis (start_min/end_min) — the
    same axis db_get_milestone_detail slices on — so a day's secs split matches
    the milestone view. CHARS on timed days follow that time split (scaled by the
    minute-overlap fraction, exactly like the milestone view); a day with chars
    but no time is split by characters instead (_untimed_chars), also like the
    milestone view, so its chars don't vanish from the stacked chars bar. Each metric's
    segments sum to that day's flat total. '_uncovered' holds the remainder
    outside every milestone — the title's accent region on the progress bar.

    Milestone minute-intervals are disjoint (enforced on add/edit), so a session
    minute maps to at most one milestone. Mutates `daily` in place; no-op when
    there are no milestones (the stacked toggle is hidden in that case)."""
    if not milestones:
        return
    mins = [(str(m["id"]), m["start_min"], m["end_min"]) for m in milestones
            if m.get("start_min") is not None and m.get("end_min") is not None]
    chrs = [(str(m["id"]), m["start_chars"], m["end_chars"]) for m in milestones
            if m.get("start_chars") is not None and m.get("end_chars") is not None]

    cum_min, cum_chars = 0.0, 0
    for d in daily:
        smin       = (d["seconds"] or 0) / 60.0
        bmin, amin = cum_min, cum_min + smin
        cum_min    = amin
        dchars     = d["chars"] or 0
        bch, ach   = cum_chars, cum_chars + dchars
        cum_chars  = ach

        by = {}
        def _add(k, chars=0.0, secs=0.0):
            v = by.setdefault(k, {"chars": 0.0, "secs": 0.0})
            v["chars"] += chars
            v["secs"]  += secs

        if smin > 0:
            covered = 0.0
            for mid, sm, em in mins:
                ov = max(0.0, min(em, amin) - max(sm, bmin))
                if ov > 0:
                    _add(mid, chars=dchars * (ov / smin), secs=ov * 60.0)
                    covered += ov
            unc = max(0.0, smin - covered)
            if unc > 1e-9:
                _add("_uncovered", chars=dchars * (unc / smin), secs=unc * 60.0)
        elif dchars > 0:
            covered = 0.0
            for mid, sc, ec in chrs:
                ov = _untimed_chars(bch, ach, sc, ec)
                if ov > 0:
                    _add(mid, chars=ov)
                    covered += ov
            if dchars - covered >= 0.5:
                _add("_uncovered", chars=dchars - covered)

        d["by_milestone"] = by


def db_get_title_detail(title):
    """Public: title detail including milestone summaries."""
    core = _compute_title_core(title)
    if core is None:
        return None
    core["milestones"] = db_list_milestones(title)
    _attach_daily_milestone_split(core["daily"], core["milestones"])
    return core


def db_get_title_dailies(titles):
    """Per-day chars/seconds for many titles at once, for the Media list's
    start-to-latest speed column (speedGain in ui.js). Reuses
    _compute_title_core so attribution + manual shaves apply; per-day speed is
    intentionally NOT included — the client derives it from chars/seconds."""
    out = []
    for t in titles:
        core = _compute_title_core(t)
        if core is None:
            continue
        out.append({
            "title":       core["title"],
            "total_chars": core["total_chars"],
            "days_count":  core["days_count"],
            "daily": [{"date": x["date"], "chars": x["chars"], "seconds": x["seconds"]}
                      for x in core["daily"]],
        })
    return out


# ── Milestones ────────────────────────────────────────────────────────────────
# A milestone subdivides a single media item (e.g. trilogy parts within one
# game). Bounds are stored in native unit ('hours' or 'chars'); empties resolve
# at query time. The canonical-minute axis lets us slice and disjoint-check
# milestones whose bounds use different units.

# Default palette for milestone colors, assigned by position when none is set.
# Source of truth for the progress-bar ticks/section tints (Steps 3–4); mirror
# in ui.js (MILESTONE_PALETTE) so the add modal pre-fills the same next color.
MILESTONE_PALETTE = [
    "#6E92E0", "#5FB98C", "#E0935A", "#B07FD6",
    "#DB82A6", "#4FB3B0", "#DAD06A", "#8487D6",
]


def _norm_milestone_color(color, position=0):
    """Normalize a milestone color to '#RRGGBB'. Falls back to the palette
    entry for `position` when color is missing or malformed."""
    if isinstance(color, str):
        c = color.strip()
        if re.fullmatch(r"#[0-9a-fA-F]{6}", c):
            return c.upper()
    return MILESTONE_PALETTE[position % len(MILESTONE_PALETTE)]

def _build_session_walk(title):
    """Return chronological list of effective session entries for title, plus
    cumulative-before/after for both minutes and chars. Uses the GSM-rollover
    overlay from _compute_title_core (avoids recursion into milestone code).
    Returns: (walk, total_min, total_chars). Walk entries:
      {date, minutes, chars, before_min, after_min, before_chars, after_chars}
    """
    detail = _compute_title_core(title)
    if not detail:
        return [], 0.0, 0
    walk = []
    cum_min, cum_chars = 0.0, 0
    for d in detail["daily"]:
        mins  = (d["seconds"] or 0) / 60.0
        chars = d["chars"] or 0
        before_min, before_chars = cum_min, cum_chars
        cum_min   += mins
        cum_chars += chars
        walk.append({
            "date":         d["date"],
            "minutes":      mins,
            "chars":        chars,
            "speed":        d.get("speed", 0),
            "before_min":   before_min,
            "after_min":    cum_min,
            "before_chars": before_chars,
            "after_chars":  cum_chars,
        })
    return walk, cum_min, cum_chars


def _chars_bound_to_minutes(X, walk, total_min, total_chars):
    """Convert a chars-axis boundary X to a minutes-axis position.
    Convention: the session S that "owns" X satisfies
        before_chars <= X < after_chars
    so the boundary lives at the START of the session that pushes cum past X
    (i.e. 0-char sessions stick to the previous chars-bearing milestone).
    Within an owning session, the position is interpolated by chars fraction."""
    if X is None or X <= 0:
        return 0.0
    if X >= total_chars:
        return total_min
    for s in walk:
        if s["before_chars"] <= X < s["after_chars"]:
            if s["chars"] <= 0:
                return s["before_min"]
            frac = (X - s["before_chars"]) / s["chars"]
            return s["before_min"] + frac * s["minutes"]
    return total_min


def _resolve_milestone_bounds(milestones_rows, walk, total_min, total_chars):
    """Given milestone rows (ordered by position) and the title's session walk,
    return {milestone_id: (start_min, end_min)} resolved to canonical minutes.

    - empty start_val: previous milestone's resolved end (or 0 if position 0)
    - empty end_val:   total_min (ongoing — grows as new sessions log)
    - hours unit:      val * 60, clamped to [0, total_min]
    - chars unit:      _chars_bound_to_minutes
    """
    result = {}
    prev_end = 0.0
    for m in milestones_rows:
        mid, _name, unit, sv, ev, _pos = m[:6]
        if sv is None:
            start_min = prev_end
        elif unit == "hours":
            start_min = max(0.0, min(total_min, float(sv) * 60.0))
        else:
            start_min = _chars_bound_to_minutes(float(sv), walk, total_min, total_chars)

        if ev is None:
            end_min = total_min
        elif unit == "hours":
            end_min = max(0.0, min(total_min, float(ev) * 60.0))
        else:
            end_min = _chars_bound_to_minutes(float(ev), walk, total_min, total_chars)

        if end_min < start_min:
            end_min = start_min

        result[mid] = (start_min, end_min)
        prev_end = end_min
    return result


def _minutes_to_chars(M, walk, total_min, total_chars):
    """Inverse of _chars_bound_to_minutes: convert a minutes-axis position M to a
    media-cumulative chars position. Used to place milestone boundaries on the
    chars-denominated completion bar (hours-unit milestones have no native chars
    bound, so we read the cumulative char count at that point in the walk)."""
    if M is None or M <= 0:
        return 0.0
    if M >= total_min:
        return float(total_chars)
    for s in walk:
        if s["before_min"] <= M < s["after_min"]:
            if s["minutes"] <= 0:
                return float(s["before_chars"])
            frac = (M - s["before_min"]) / s["minutes"]
            return s["before_chars"] + frac * s["chars"]
    return float(total_chars)


def _resolve_milestone_bounds_chars(milestones_rows, walk, total_min, total_chars):
    """Mirror of _resolve_milestone_bounds on the chars axis. Returns
    {milestone_id: (start_chars, end_chars)} — media-cumulative char positions
    for placing ticks/section tints on the completion bar. chars-unit bounds are
    used directly (clamped); hours-unit bounds map through the session walk."""
    result = {}
    prev_end = 0.0
    for m in milestones_rows:
        mid, _name, unit, sv, ev, _pos = m[:6]
        if sv is None:
            start_c = prev_end
        elif unit == "chars":
            start_c = max(0.0, min(float(total_chars), float(sv)))
        else:  # hours
            start_c = _minutes_to_chars(float(sv) * 60.0, walk, total_min, total_chars)

        if ev is None:
            end_c = float(total_chars)
        elif unit == "chars":
            end_c = max(0.0, min(float(total_chars), float(ev)))
        else:
            end_c = _minutes_to_chars(float(ev) * 60.0, walk, total_min, total_chars)

        if end_c < start_c:
            end_c = start_c
        result[mid] = (start_c, end_c)
        prev_end = end_c
    return result


def _untimed_chars(before_chars, after_chars, start_chars, end_chars):
    """How many of a no-time day's characters fall inside a milestone's
    [start_chars, end_chars].

    Milestones are sliced on the minutes axis, where a day with characters but no
    time (a GSM or ttsu day that came in without any) has no width, so slicing it
    by minutes drops it from every milestone. It is split by characters instead.
    The list totals, the milestone page and the title page's split chart all go
    through here so they agree. Under half a character is a rounding leftover."""
    ov = min(end_chars, after_chars) - max(start_chars, before_chars)
    return ov if ov >= 0.5 else 0.0


def _slice_totals(walk, start_min, end_min, start_chars, end_chars):
    """Compute pro-rata (chars, seconds) totals for a milestone over the given
    session walk: by minutes on days with time, by characters on days without."""
    total_chars = 0.0
    total_secs  = 0.0
    for s in walk:
        if s["minutes"] <= 0:
            total_chars += _untimed_chars(s["before_chars"], s["after_chars"],
                                          start_chars, end_chars)
            continue
        overlap = max(0.0, min(end_min, s["after_min"]) - max(start_min, s["before_min"]))
        if overlap <= 0:
            continue
        total_chars += s["chars"] * (overlap / s["minutes"])
        total_secs  += overlap * 60.0
    return int(round(total_chars)), total_secs


def db_list_milestones(title):
    """Return list of milestones for a title with bounds resolved to minutes
    and pro-rata chars/seconds totals."""
    rows = _q("""
        SELECT id, name, unit, start_val, end_val, position, color
        FROM milestones WHERE title=? ORDER BY position ASC, id ASC
    """, title)
    if not rows:
        return []
    walk, total_min, total_chars = _build_session_walk(title)
    bounds = _resolve_milestone_bounds(rows, walk, total_min, total_chars)
    bounds_chars = _resolve_milestone_bounds_chars(rows, walk, total_min, total_chars)
    out = []
    for r in rows:
        mid, name, unit, sv, ev, pos, color = r
        sm, em = bounds.get(mid, (0.0, 0.0))
        sc, ec = bounds_chars.get(mid, (0.0, 0.0))
        tc, ts = _slice_totals(walk, sm, em, sc, ec)
        out.append({
            "id":          mid,
            "title":       title,
            "name":        name,
            "unit":        unit,
            "start_val":   sv,
            "end_val":     ev,
            "position":    pos,
            "color":       _norm_milestone_color(color, pos),
            "start_chars": sc,
            "end_chars":   ec,
            "start_min":   sm,
            "end_min":     em,
            "duration_min": max(0.0, em - sm),
            "ongoing":     ev is None,
            "total_chars": tc,
            "total_secs":  ts,
        })
    return out


def _milestones_overlap(bounds_map, tol=0.01):
    """Return (id_a, id_b) of first pair of milestones whose minute intervals
    overlap by more than tol, or None if disjoint."""
    items = sorted(bounds_map.items(), key=lambda kv: kv[1][0])
    for i in range(len(items) - 1):
        _, (_, end_a) = items[i]
        _, (start_b, _) = items[i + 1]
        if start_b + tol < end_a:
            return (items[i][0], items[i+1][0])
    return None


def _untimed_overlap(bounds_chars, walk):
    """Same answer as _milestones_overlap for days with no time, which the minutes
    axis can't see: two milestones claiming the same no-time characters would
    count them twice."""
    items = sorted(bounds_chars.items(), key=lambda kv: kv[1])
    for (a, (_, end_a)), (b, (start_b, end_b)) in zip(items, items[1:]):
        shared = sum(_untimed_chars(s["before_chars"], s["after_chars"],
                                    start_b, min(end_a, end_b))
                     for s in walk if s["minutes"] <= 0)
        if shared > 1:
            return (a, b)
    return None


def db_get_milestone(milestone_id):
    """Return the milestone row + resolved bounds + parent title."""
    r = _q1("""SELECT id, title, name, unit, start_val, end_val, position, color
               FROM milestones WHERE id=?""", int(milestone_id))
    if not r:
        return None
    mid, title, name, unit, sv, ev, pos, color = r
    walk, total_min, total_chars = _build_session_walk(title)
    all_rows = _q("""SELECT id, name, unit, start_val, end_val, position
                     FROM milestones WHERE title=? ORDER BY position ASC, id ASC""", title)
    bounds = _resolve_milestone_bounds(all_rows, walk, total_min, total_chars)
    sm, em = bounds.get(mid, (0.0, 0.0))
    sc, ec = _resolve_milestone_bounds_chars(
        all_rows, walk, total_min, total_chars).get(mid, (0.0, 0.0))
    return {
        "id": mid, "title": title, "name": name, "unit": unit,
        "start_val": sv, "end_val": ev, "position": pos,
        "start_min": sm, "end_min": em,
        "start_chars": sc, "end_chars": ec,
        "color": _norm_milestone_color(color, pos),
    }


def db_get_milestone_detail(milestone_id):
    """Return media-detail-shaped dict for the slice of sessions inside this
    milestone. Sessions straddling a boundary are pro-rata split: chars are
    scaled by time-fraction (equivalent to using per-session read speed), or by
    characters on a day with no time (_untimed_chars)."""
    base = db_get_milestone(milestone_id)
    if not base:
        return None
    title = base["title"]
    parent = _compute_title_core(title)
    if not parent:
        return None
    start_min, end_min = base["start_min"], base["end_min"]

    sliced_daily = []
    cum_min, cum_chars = 0.0, 0
    for d in parent["daily"]:
        session_min  = (d["seconds"] or 0) / 60.0
        before_min   = cum_min
        after_min    = cum_min + session_min
        cum_min      = after_min
        before_chars = cum_chars
        cum_chars   += d["chars"] or 0

        overlap_min = max(0.0, min(end_min, after_min) - max(start_min, before_min))
        if session_min > 0:
            frac = overlap_min / session_min
        else:
            frac = (_untimed_chars(before_chars, cum_chars, base["start_chars"], base["end_chars"])
                    / d["chars"]) if d["chars"] else 0.0
        if frac <= 0:
            continue
        sliced_daily.append({
            "date":      d["date"],
            "chars":     int(round((d["chars"] or 0) * frac)),
            "seconds":   overlap_min * 60.0,
            "speed":     d.get("speed", 0),
            "cards":     int(round((d.get("cards") or 0) * frac)),
            "sentences": int(round((d.get("sentences") or 0) * frac)),
        })

    total_chars = sum(d["chars"]   for d in sliced_daily)
    total_secs  = sum(d["seconds"] for d in sliced_daily)
    # Method A (chars/time) for consistency with _compute_title_core and the
    # milestone chart's per-day speed line — see _compute_title_core comment.
    avg_speed = (total_chars / (total_secs / 3600)) if total_secs > 0 and total_chars > 0 else 0
    first_date = sliced_daily[0]["date"]  if sliced_daily else ""
    last_date  = sliced_daily[-1]["date"] if sliced_daily else ""

    return {
        "id":            base["id"],
        "title":         title,
        "parent_title":  parent.get("display_title", title),
        "parent_image":  parent.get("image", ""),
        "name":          base["name"],
        "unit":          base["unit"],
        "start_val":     base["start_val"],
        "end_val":       base["end_val"],
        "start_min":     start_min,
        "end_min":       end_min,
        "position":      base["position"],
        "color":         base.get("color"),
        "source":        parent.get("source", ""),
        "activity_type": parent.get("activity_type", "Reading"),
        "total_chars":   total_chars,
        "total_secs":    total_secs,
        "avg_speed":     avg_speed,
        "session_count": len(sliced_daily),
        "first_date":    first_date,
        "last_date":     last_date,
        "daily":         sliced_daily,
    }


def _validate_milestone_disjoint(title, candidate_id=None, candidate=None):
    """Validate that all milestones for `title` would be disjoint if `candidate`
    (a tuple matching the SELECT shape) replaced/added at `candidate_id`.
    Returns None if ok, else an error string."""
    rows = list(_q("""SELECT id, name, unit, start_val, end_val, position
                       FROM milestones WHERE title=? ORDER BY position ASC, id ASC""", title))
    if candidate is not None:
        if candidate_id is not None:
            rows = [candidate if r[0] == candidate_id else r for r in rows]
        else:
            rows.append(candidate)
        rows.sort(key=lambda r: (r[5], r[0]))
    if not rows:
        return None
    walk, total_min, total_chars = _build_session_walk(title)
    bounds = _resolve_milestone_bounds(rows, walk, total_min, total_chars)
    bad = _milestones_overlap(bounds) or _untimed_overlap(
        _resolve_milestone_bounds_chars(rows, walk, total_min, total_chars), walk)
    if bad:
        return f"Milestones would overlap (ids {bad[0]} and {bad[1]})"
    return None


def db_add_milestone(title, name, unit, start_val, end_val, color=None):
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "Name required"}
    if unit not in ("hours", "chars"):
        return {"ok": False, "error": "Unit must be 'hours' or 'chars'"}
    sv = float(start_val) if start_val not in (None, "", "null") else None
    ev = float(end_val)   if end_val   not in (None, "", "null") else None
    if sv is not None and ev is not None and ev < sv:
        return {"ok": False, "error": "End must be ≥ start"}

    max_pos = (_q1("SELECT COALESCE(MAX(position),-1) FROM milestones WHERE title=?", title) or (-1,))[0]
    new_pos = (max_pos if max_pos is not None else -1) + 1
    candidate = (None, name, unit, sv, ev, new_pos)
    err = _validate_milestone_disjoint(title, candidate_id=None, candidate=candidate)
    if err:
        return {"ok": False, "error": err}

    col = _norm_milestone_color(color, new_pos)
    con = sqlite3.connect(DB_PATH)
    cur = con.execute(
        "INSERT INTO milestones (title, name, unit, start_val, end_val, position, color, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (title, name, unit, sv, ev, new_pos, col, datetime.now().isoformat())
    )
    new_id = cur.lastrowid
    con.commit()
    con.close()
    return {"ok": True, "id": new_id}


def db_add_milestones_bulk(title, items, replace=False):
    """Insert many milestones for `title` in one pass (EPUB chapter import).
    `items`: [{name, unit?, start_val, end_val, color?}] — unit defaults to
    'chars'. `replace=True` clears the title's existing milestones first.
    Position and default color are assigned by list order. No per-insert
    overlap check: chapters arrive contiguous and disjoint by construction, and
    the two call modes (replace-all, or add-to-empty) both preserve that."""
    items = items or []
    con = sqlite3.connect(DB_PATH)
    try:
        if replace:
            con.execute("DELETE FROM milestones WHERE title=?", (title,))
        row = con.execute(
            "SELECT COALESCE(MAX(position),-1) FROM milestones WHERE title=?", (title,)
        ).fetchone()
        pos = row[0] if row and row[0] is not None else -1
        now = datetime.now().isoformat()
        inserted = 0
        for it in items:
            name = (it.get("name") or "").strip()
            if not name:
                continue
            unit = it.get("unit") or "chars"
            if unit not in ("hours", "chars"):
                unit = "chars"
            sv, ev = it.get("start_val"), it.get("end_val")
            sv = float(sv) if sv not in (None, "", "null") else None
            ev = float(ev) if ev not in (None, "", "null") else None
            pos += 1
            col = _norm_milestone_color(it.get("color"), pos)
            con.execute(
                "INSERT INTO milestones (title, name, unit, start_val, end_val, position, color, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (title, name, unit, sv, ev, pos, col, now))
            inserted += 1
        con.commit()
    finally:
        con.close()
    return {"ok": True, "count": inserted}


def db_update_milestone(milestone_id, name, unit, start_val, end_val, color=None):
    mid = int(milestone_id)
    existing = _q1("SELECT title, position FROM milestones WHERE id=?", mid)
    if not existing:
        return {"ok": False, "error": "Milestone not found"}
    title, pos = existing
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "Name required"}
    if unit not in ("hours", "chars"):
        return {"ok": False, "error": "Unit must be 'hours' or 'chars'"}
    sv = float(start_val) if start_val not in (None, "", "null") else None
    ev = float(end_val)   if end_val   not in (None, "", "null") else None
    if sv is not None and ev is not None and ev < sv:
        return {"ok": False, "error": "End must be ≥ start"}

    candidate = (mid, name, unit, sv, ev, pos)
    err = _validate_milestone_disjoint(title, candidate_id=mid, candidate=candidate)
    if err:
        return {"ok": False, "error": err}

    col = _norm_milestone_color(color, pos)
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "UPDATE milestones SET name=?, unit=?, start_val=?, end_val=?, color=? WHERE id=?",
        (name, unit, sv, ev, col, mid)
    )
    con.commit()
    con.close()
    return {"ok": True}


def db_delete_milestone(milestone_id):
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM milestones WHERE id=?", (int(milestone_id),))
    con.commit()
    con.close()
    return {"ok": True}


def db_end_milestone(milestone_id):
    """Freeze an ongoing milestone at the current media-cumulative point.
    Sets end_val to the title's current total in the milestone's native unit."""
    mid = int(milestone_id)
    row = _q1("SELECT title, unit, end_val FROM milestones WHERE id=?", mid)
    if not row:
        return {"ok": False, "error": "Milestone not found"}
    title, unit, end_val = row
    if end_val is not None:
        return {"ok": False, "error": "Milestone is already ended"}
    _walk, total_min, total_chars = _build_session_walk(title)
    new_end = (total_min / 60.0) if unit == "hours" else float(total_chars)
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE milestones SET end_val=? WHERE id=?", (new_end, mid))
    con.commit()
    con.close()
    return {"ok": True, "end_val": new_end}


def db_reorder_milestones(title, ordered_ids):
    """Set position = index for each id in ordered_ids (restricted to title)."""
    con = sqlite3.connect(DB_PATH)
    for i, mid in enumerate(ordered_ids):
        con.execute(
            "UPDATE milestones SET position=? WHERE id=? AND title=?",
            (i, int(mid), title)
        )
    con.commit()
    con.close()
    err = _validate_milestone_disjoint(title)
    if err:
        return {"ok": False, "error": err}
    return {"ok": True}
