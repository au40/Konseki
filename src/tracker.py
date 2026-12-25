"""
tracker.py  —  Konseki entry point
Serves ui.html via pywebview. The Api class exposes all JS-callable methods,
delegating to db.py (data layer) and imports.py (external integrations).
"""

import base64
import io
import os
import subprocess
import sys
import threading
import time
import webview
import sqlite3
import json
import re
import requests
from datetime import datetime, date
from pathlib import Path
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

try:
    import pystray
    from PIL import Image, ImageDraw
    _TRAY_AVAILABLE = True
except ImportError:
    _TRAY_AVAILABLE = False

import db
import imports
import backup
import catalog
import devlog
import singleton
from version import __version__
from db import (
    APP_NAME, DB_PATH,
    init_db,
    get_setting, set_setting, get_today,
    get_today_stats, get_weekly_summary, get_all_time_totals, get_range_totals,
    get_prev_range_totals, get_prev_range_speed_basis,
    get_recent_sessions, get_daily_time_series, get_daily_activity_series,
    get_daily_reading_speed_basis,
    get_activity_breakdown,
    get_streak, get_top_titles, get_heatmap_data,
    get_manual_time_adjust, set_manual_time_adjust, get_manual_time_adjusts_for_date,
    get_manual_time_adjusts_all,
    get_chars_excluded_titles,
    get_gsm_evidence_report,
    get_media_stats, get_media_shelf, get_media_titles, get_series_data,
    get_title_streams, get_title_speed_distributions, get_activity_trend, get_library_timeline,
    get_hour_blocks,
    get_extra_stats, get_range_extra_stats,
    get_wrapped, get_wrapped_periods,
    db_get_goal_progress, db_get_goal_burnup, db_goal_milestone_basis,
    db_goal_title_basis, db_goal_titles,
    db_add_goal, db_update_goal, db_delete_goal, db_finish_goal,
    db_get_custom_categories, db_add_custom_category, db_delete_custom_category,
    db_get_dev_notes, db_add_dev_note, db_delete_dev_note, db_set_dev_note_importance,
    db_set_dev_note_tab, db_get_dev_tabs, db_add_dev_tab, db_rename_dev_tab, db_delete_dev_tab,
    db_get_toread_categories, db_get_toread_items, db_add_toread_item, db_delete_toread_item,
    db_add_toread_category, db_rename_toread_category, db_delete_toread_category,
    _get_aliases, _q, _q1,
    insert_manual_session, create_manual_media, import_csv_file,
    get_total_log_baseline, set_total_log_baseline,
)
from imports import (pull_gsm_now, import_ttsu_zip_data,
                     list_gsm_db_games, import_gsm_history_preview,
                     import_gsm_history_apply, get_gsm_db_path,
                     list_gsm_sync_anomalies, acknowledge_gsm_sync_anomaly,
                     _shrink_cover_b64)
from ext_server import ExtServer
from drain import DrainLoop


_TINT_RE = re.compile(r"[0-9A-Fa-f]{6}(\.[0-9A-Fa-f]{6}){2}-[0-9A-Fa-f]{6}(\.[0-9A-Fa-f]{6}){2}")


def _start_url(html_path, mode, tint):
    """ui.html's URL, with what its pre-paint script reads in the fragment:
    the mode when it isn't Dark, and the text colour's computed values (the
    text_tint setting, "t.d.m-t.d.m"). A malformed tint is left out, so the
    page just paints the default colours until init() applies the setting."""
    parts = []
    if mode in ("light", "system"):
        parts.append(f"theme={mode}")
    if _TINT_RE.fullmatch(tint or ""):
        parts.append(f"tint={tint}")
    return f"{html_path}#{'&'.join(parts)}" if parts else str(html_path)


def _windows_prefers_light():
    """Windows' app mode (Settings → Personalization → Colors). False wherever
    it can't be read, so an unknown setting opens Dark."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 1
    except Exception:
        return False


# ── Tray icon ─────────────────────────────────────────────────────────────────
def _make_tray_image():
    tray_png = Path(__file__).parent / "assets" / "tray.png"
    if tray_png.exists():
        return Image.open(tray_png)
    # fallback if assets are missing
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([4, 4, 60, 60], fill="#5B8CFF")
    return img


# ── File watchers ─────────────────────────────────────────────────────────────
class GsmWalHandler(FileSystemEventHandler):
    """Watches GSM's WAL file; triggers a GSM pull after writes settle.

    Three pull triggers:
      1. Debounced pull at +debounce_secs once writes settle (steady state).
      2. A 'settle' pull at +settle_secs after the debounced pull, to catch
         GSM's tail-time/AFK accumulator updates that flush to disk after the
         last char-arrival WAL write. New WAL activity cancels the settle.
      3. An immediate 'GSM opened' pull when a WAL write arrives after a long
         idle gap (>open_gap_secs). On reopen GSM tends to flush the previous
         session's pending tail time before the first new line arrives; pulling
         in that quiet window lets refresh_gsm_attribution_tail grow the prior
         day's attribution while its char count is still unchanged. The chars
         guard in that function keeps this safe — if new reading has already
         bumped the count, the update no-ops instead of misattributing it.
         Set open_gap_secs=0 to disable this trigger.

    All pulls run through _pull_lock so concurrent triggers never write
    tracker.db at the same time."""

    _WATCHED = {"gsm.db-wal", "gsm.db"}

    def __init__(self, cb, debounce_secs=60, settle_secs=180, open_gap_secs=0):
        self._cb_raw = cb
        self._debounce_secs = debounce_secs
        self._settle_secs = settle_secs
        self._open_gap_secs = open_gap_secs
        self._timer = None
        self._settle_timer = None
        self._lock = threading.Lock()
        self._pull_lock = threading.Lock()
        self._last_event = None

    def _cb(self):
        # Serialize: debounce / settle / open-gap triggers must not overlap.
        with self._pull_lock:
            self._cb_raw()

    def _fire(self):
        self._cb()
        with self._lock:
            if self._settle_timer:
                self._settle_timer.cancel()
            t = threading.Timer(self._settle_secs, self._cb)
            t.daemon = True
            t.start()
            self._settle_timer = t

    def _schedule(self):
        now = time.monotonic()
        with self._lock:
            reopened = self._open_gap_secs > 0 and (
                self._last_event is None
                or (now - self._last_event) > self._open_gap_secs
            )
            self._last_event = now
            if self._timer:
                self._timer.cancel()
            if self._settle_timer:
                self._settle_timer.cancel()
            t = threading.Timer(self._debounce_secs, self._fire)
            t.daemon = True
            t.start()
            self._timer = t
        if reopened:
            # GSM likely just (re)opened — pull now, before the first new line
            # inflates today's char count, to catch the prior session's tail.
            threading.Thread(target=self._cb, daemon=True).start()

    def on_modified(self, e):
        if not e.is_directory and os.path.basename(e.src_path) in self._WATCHED:
            self._schedule()

    def on_created(self, e):
        if not e.is_directory and os.path.basename(e.src_path) in self._WATCHED:
            self._schedule()


# ── JS-callable API ───────────────────────────────────────────────────────────
class Api:
    """All public methods are callable from JS via window.pywebview.api.*"""

    def __init__(self):
        self._window    = None
        self._ext_server = None
        self._drain      = None

    # ── Dashboard ─────────────────────────────────────────────────────────────
    def get_dashboard(self):
        today  = get_today_stats()
        weekly = get_weekly_summary()
        totals = get_all_time_totals()
        aliases = _get_aliases()
        # Rows of a chars-excluded title still SHOW their chars (they happened),
        # but carry chars_counted=false so the header total and the day's cph —
        # both summed client-side from these rows — skip them, matching the
        # backend figures on every other page.
        chars_excl = get_chars_excluded_titles()
        cs, best = get_streak()
        today_date = get_today()
        # Per-game shave active today, so each row can show a "−Nm" indicator.
        adj = get_manual_time_adjusts_for_date(today_date)
        out = {
            "today": [
                {"id": r[0], "source": r[1], "title": aliases.get(r[2], r[2]),
                 "raw_title": r[2],
                 "activity_type": r[3], "chars": r[4], "lines": r[5], "seconds": r[6],
                 "game_id": r[7], "date": today_date, "session_date": r[8],
                 "cards": r[9],
                 "chars_counted": r[2] not in chars_excl,
                 "adjust_secs": adj.get(r[7], 0)}
                for r in today
            ],
            "weekly": [
                {"date": r[0], "chars": r[1], "seconds": r[2]}
                for r in weekly
            ],
            "totals": {
                "chars": totals[0], "lines": totals[1],
                "seconds": totals[2], "days": totals[3]
            },
            "cur_streak": cs,
            "best_streak": best,
            # The Stats speed card's own per-day basis (attribution, overlay and
            # exclusions already applied), over the same 7 days as `weekly`. The
            # client divides chars ÷ time per day; nothing is re-derived here.
            "speed_basis": {d: [c, s] for d, (c, s)
                            in get_daily_reading_speed_basis(7).items()},
        }
        return out

    # ── History ───────────────────────────────────────────────────────────────
    def get_history(self):
        """The newest 30 rows, for the Log page's own list."""
        return self._session_rows(get_recent_sessions(30))

    def get_history_index(self):
        return db.get_history_index()

    def get_history_page(self, before=None, count=21, query="", activity=""):
        """Whole days for the History page, newest first, each with its totals."""
        try:
            before = date.fromisoformat(str(before)).isoformat() if before else None
        except ValueError:
            before = None
        days, more = db.get_history_days(before, max(1, int(count or 21)), query or "", activity or "")
        totals  = db._adjusted_day_totals()
        untimed = db.get_untimed_ids()
        paged   = db.get_paged_titles()
        out = []
        for d, rows in days:
            chars, secs = totals.get(d, (0, 0))
            sessions = self._session_rows(rows)
            for r in sessions:
                r["time_counted"] = r["id"] not in untimed
                r["has_page"]     = r["raw_title"] in paged
            out.append({"date": d, "chars": chars, "secs": secs, "sessions": sessions})
        return {"days": out, "more": more}

    def get_day(self, day):
        """Everything on one display date — a clicked heatmap square."""
        try:
            day = date.fromisoformat(str(day)).isoformat()
        except ValueError:
            return {"ok": False, "error": f"Not a date: {day}"}
        totals  = db.get_day_totals(day)
        untimed = totals.pop("untimed_ids")
        rows    = self._session_rows(get_recent_sessions(on_date=day))
        for r in rows:
            r["time_counted"] = r["id"] not in untimed
        return {"ok": True, "date": day, **totals, "sessions": rows}

    @staticmethod
    def _session_rows(rows):
        aliases = _get_aliases()
        chars_excl = get_chars_excluded_titles()
        manual  = get_manual_time_adjusts_all()   # {(date, game_id): secs_delta}
        # Indicator on the real GSM row that absorbed the shave (one per date+game);
        # phantom rows (id=None) don't carry it, to avoid double-display.
        return [
            {"id": r[0], "date": r[1], "source": r[2], "title": aliases.get(r[3], r[3]),
             "raw_title": r[3],
             "activity_type": r[4], "chars": r[5], "lines": r[6], "seconds": r[7],
             "game_id": r[8], "session_date": r[1], "cards": r[9],
             "chars_counted": r[3] not in chars_excl,
             "adjust_secs": (manual.get((r[1], r[8]), 0) if r[0] is not None else 0)}
            for r in rows
        ]

    # ── Stats ─────────────────────────────────────────────────────────────────
    def get_stats(self, range_val):
        n           = {"30d": 30, "90d": 90, "6m": 182, "1y": 365, "All": None}.get(range_val, 30)
        rc, rs, _   = get_range_totals(n)
        cs, _       = get_streak()
        daily       = get_daily_time_series(n)
        daily_act   = dict(get_daily_activity_series(n))  # date -> {activity_type: secs}
        daily_spd   = get_daily_reading_speed_basis(n)    # date -> (speed chars, speed secs)
        activity    = get_activity_breakdown(n)
        titles      = get_top_titles(8)
        extra       = get_range_extra_stats(n)
        # Previous equivalent period, for the delta chips. Same helper chain as the
        # current window (_adjusted_day_totals), so the two can't drift apart.
        pc, ps, _   = get_prev_range_totals(n)
        p_sc, p_ss  = get_prev_range_speed_basis(n)

        if n is None:
            first = _q1("SELECT MIN(session_date) FROM sessions")[0]
            w = (date.today() - datetime.strptime(first, "%Y-%m-%d").date()).days + 1 if first else 1
        else:
            w = n

        return {
            "range_val":       range_val,
            "r_chars":         rc,
            "r_secs":          rs,
            "prev_chars":      pc,
            "prev_secs":       ps,
            "prev_spd_chars":  p_sc,
            "prev_spd_secs":   p_ss,
            "cur_streak":      cs,
            "avg_secs":        rs / max(w, 1),
            "chars_per_hour":  extra["chars_per_hour"],
            "total_cards":     extra["total_cards"],
            "cards_per_hour":  extra["cards_per_hour"],
            "best_day_secs":   extra["best_day_secs"],
            "best_day_date":   extra["best_day_date"],
            "best_week_secs":  extra["best_week_secs"],
            "best_week_start": extra["best_week_start"],
            "consistency_pct": extra["consistency_pct"],
            "active_days":     extra["active_days"],
            "window_days":     extra["window_days"],
            "daily":           [{"date": d, "seconds": s, "chars": c, "by_type": daily_act.get(d, {}),
                                 "spd_chars": daily_spd.get(d, (0, 0))[0],
                                 "spd_secs":  daily_spd.get(d, (0, 0))[1]}
                                for d, s, c in daily],
            "activity":        [{"type": a[0], "seconds": a[1]} for a in activity],
            "titles":          [{"title": t[0], "hours": t[1]} for t in titles],
        }

    def get_showcase(self, block_hours=100):
        """The lifetime views on the Stats page, in one round trip."""
        return {
            # All-time by default: this sits under a "Lifetime" heading, so
            # nothing here truncates the history or hides a title you read.
            "streams":  get_title_streams(None),
            "timeline": get_library_timeline(),
            "speeds":   get_title_speed_distributions(5, None),
            "activity": get_activity_trend(None),
            # The page's current block size, so its daily refetch keeps the
            # user's pick; the seg control re-fetches via get_hour_blocks.
            "blocks":   get_hour_blocks(int(block_hours or 100)),
        }

    def get_hour_blocks(self, block_hours=100):
        """One Lifetime chart's block-size seg — cheap enough to re-fetch per click."""
        return get_hour_blocks(int(block_hours or 0))

    def get_media_shelf(self):
        return get_media_shelf()

    def get_wrapped(self, period=None):
        """Year ('YYYY') or month ('YYYY-MM') in review. With no period, the
        current logical year if it has data, else the most recent one."""
        if not period:
            years = get_wrapped_periods()["years"]
            if not years:
                return {"ok": False, "error": "Nothing logged yet.", "periods": get_wrapped_periods()}
            cur = get_today()[:4]
            period = cur if cur in years else years[0]
        try:
            return get_wrapped(period)
        except ValueError as e:
            return {"ok": False, "error": str(e)}

    def save_wrapped_image(self, period, data_url):
        """Ask where to put the Wrapped card's PNG and write it there."""
        try:
            png = base64.b64decode(str(data_url).partition(",")[2], validate=True)
        except ValueError:
            png = b""
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            return {"ok": False, "error": "Could not draw the image."}
        try:
            picked = self._window.create_file_dialog(
                webview.FileDialog.SAVE,
                save_filename=f"Konseki Wrapped {period}.png",
                file_types=('PNG image (*.png)',)
            )
            if not picked:
                return {"ok": False, "cancelled": True}
            path = Path(picked if isinstance(picked, str) else picked[0])
            if path.suffix.lower() != ".png":
                path = path.with_name(path.name + ".png")
            path.write_bytes(png)
        except Exception as e:
            print(f"[wrapped] could not save image: {e}")
            return {"ok": False, "error": f"Could not save the image: {e}"}
        return {"ok": True, "path": str(path)}

    def get_extra_stats(self):
        return get_extra_stats()

    def get_heatmap(self, year=None, days=371):
        if year is not None:
            start = f"{int(year)}-01-01"
            end   = f"{int(year)}-12-31"
            rows  = _q(
                "SELECT session_date, COALESCE(SUM(time_seconds),0) "
                "FROM sessions WHERE session_date>=? AND session_date<=? "
                "AND (time_excluded IS NULL OR time_excluded=0) "
                "GROUP BY session_date",
                start, end
            )
            base = {r[0]: r[1] for r in rows}
            # Net per-day overlay (attribution + manual) from the shared chokepoint,
            # clamped to the year window — no inline re-derivation (see CLAUDE.md).
            adj = db.get_gsm_day_adjustments()
            out = {}
            for d in set(base) | set(adj):
                if d < start or d > end:
                    continue
                secs = max(0, base.get(d, 0) + adj.get(d, (0, 0, 0))[1])
                if secs > 0:
                    out[d] = secs
            return out
        return get_heatmap_data(int(days) if days else 371)

    # ── Media ─────────────────────────────────────────────────────────────────
    def get_media(self):
        return get_media_stats()

    def get_media_titles(self):
        return get_media_titles()

    def get_recent_log_media(self, method):
        """Titles logged in the last 7 days via a hand-log method ('manual' | 'total'),
        for the quick-relog chips under the Log-entry cards."""
        return db.get_recent_log_titles("total" if method == "total" else "manual")

    def get_title_detail(self, title):
        return db.db_get_title_detail(title)

    def get_title_dailies(self, titles):
        return db.db_get_title_dailies(list(titles or []))

    def get_media_order(self):
        return db.db_get_media_card_order()

    def set_media_order(self, ordered_keys):
        try:
            db.db_set_media_card_order(list(ordered_keys))
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Catalog ───────────────────────────────────────────────────────────────
    # Read-only reading ledger in its own catalog.db. Never writes tracker.db.
    def get_catalog(self):
        return catalog.get_catalog()

    def add_catalog_entry(self, name, reading_type="book", chars=0, volumes=0):
        try:
            catalog.add_catalog_entry(name, reading_type, chars, volumes)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_catalog_entry(self, entry_id, fields):
        try:
            f = fields or {}
            catalog.update_catalog_entry(
                entry_id,
                name=f.get("name"), reading_type=f.get("reading_type"),
                chars=f.get("chars"), volumes=f.get("volumes"),
            )
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete_catalog_entry(self, entry_id):
        try:
            catalog.delete_catalog_entry(entry_id)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Goals ─────────────────────────────────────────────────────────────────
    def get_goals(self):
        return db_get_goal_progress()

    def get_goal_burnup(self, goal_id):
        # Fetched lazily, per goal, when a card's burn-up is expanded — a
        # year-long goal is a 365-point series and every goal on the page
        # would pay for it on every pace-view switch otherwise.
        return db_get_goal_burnup(goal_id)

    def get_goal_milestone_basis(self, metric, activity_type=None, start_date=None):
        # The goal form's milestone preview: lifetime so far, and what the plan
        # would split the rest from.
        try:
            return {"ok": True, **db_goal_milestone_basis(metric, activity_type, start_date)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_goal_titles(self):
        # The "Finish a title" picker.
        return db_goal_titles()

    def get_goal_title_basis(self, title, start_date=None):
        try:
            return {"ok": True, **db_goal_title_basis(title, start_date)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def add_goal(self, label, metric, target, deadline, chunk_period="daily", activity_type=None, track_chars=False, start_date=None,
                 raise_cap_days=None, title=None):
        try:
            db_add_goal(label, metric, float(target), deadline, chunk_period, activity_type, track_chars, start_date,
                        raise_cap_days, title)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_goal(self, goal_id, label, target, deadline, activity_type=None, track_chars=False, start_date=None,
                    raise_cap_days=None, metric=None, chunk_period=None, title=None):
        # The edit form always sends the cap field, so None here means the
        # user cleared it (auto-raise off), not "leave it alone". metric /
        # chunk_period None keep the goal's own (the form sends both).
        try:
            db_update_goal(goal_id, label, float(target), deadline, activity_type, track_chars, start_date,
                           raise_cap_days, metric=metric, chunk_period=chunk_period, title=title)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete_goal(self, goal_id):
        try:
            db_delete_goal(goal_id)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def finish_goal(self, goal_id):
        try:
            db_finish_goal(goal_id)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Custom categories ──────────────────────────────────────────────────────
    def get_categories(self):
        return db_get_custom_categories()

    def add_category(self, name, color="#6B6B8A"):
        try:
            db_add_custom_category(name, color)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete_category(self, name):
        try:
            db_delete_custom_category(name)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Dev tab ─────────────────────────────────────────────────────────────────
    def get_dev_logs(self, after_seq=0):
        return devlog.get_entries(after_seq)

    def clear_dev_logs(self):
        devlog.clear()
        return {"ok": True}

    def get_dev_notes(self):
        return db_get_dev_notes()

    def add_dev_note(self, body, tab_id=None):
        try:
            db_add_dev_note(body, tab_id)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_dev_note_importance(self, note_id, importance):
        try:
            db_set_dev_note_importance(note_id, importance)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_dev_note_tab(self, note_id, tab_id):
        try:
            db_set_dev_note_tab(note_id, tab_id)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete_dev_note(self, note_id):
        try:
            db_delete_dev_note(note_id)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_dev_tabs(self):
        return db_get_dev_tabs()

    def add_dev_tab(self, name):
        try:
            new_id = db_add_dev_tab(name)
            return {"ok": True, "id": new_id}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def rename_dev_tab(self, tab_id, name):
        try:
            db_rename_dev_tab(tab_id, name)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete_dev_tab(self, tab_id):
        try:
            dest = db_delete_dev_tab(tab_id)
            if dest is None:
                return {"ok": False, "error": "Can't delete the last tab."}
            return {"ok": True, "moved_to": dest}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── To-read list ──────────────────────────────────────────────────────────
    def get_toread(self):
        """Categories + items in one call — the whole view refreshes together."""
        return {"categories": db_get_toread_categories(), "items": db_get_toread_items()}

    def add_toread_item(self, title, category_id=None, difficulty=None):
        try:
            db_add_toread_item(title, category_id, difficulty)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete_toread_item(self, item_id):
        try:
            db_delete_toread_item(item_id)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def add_toread_category(self, name):
        try:
            new_id = db_add_toread_category(name)
            return {"ok": True, "id": new_id}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def rename_toread_category(self, cat_id, name):
        try:
            db_rename_toread_category(cat_id, name)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete_toread_category(self, cat_id):
        try:
            dest = db_delete_toread_category(cat_id)
            if dest is None:
                return {"ok": False, "error": "Can't delete the last category."}
            return {"ok": True, "moved_to": dest}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Log ───────────────────────────────────────────────────────────────────
    def log_session(self, atype, minutes, title, session_date, chars=0):
        try:
            datetime.strptime(session_date, "%Y-%m-%d")
            insert_manual_session(atype, float(minutes), title, session_date, chars)
            db.record_recent_log_title("manual", title)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def add_media(self, title, atype, minutes, session_date, chars=0):
        try:
            title = (title or "").strip()
            if not title:
                return {"ok": False, "error": "Enter a title."}
            if float(minutes) <= 0:
                return {"ok": False, "error": "Enter a positive number of minutes."}
            datetime.strptime(session_date, "%Y-%m-%d")
            create_manual_media(title, atype, float(minutes), session_date, chars)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_manual_session(self, session_id, atype, minutes, title, session_date, chars=0):
        try:
            datetime.strptime(session_date, "%Y-%m-%d")
            changed = db.update_manual_session(int(session_id), atype, float(minutes),
                                               title, session_date, chars)
            if not changed:
                return {"ok": False, "error": "Only manual entries can be edited."}
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Total time log ──────────────────────────────────────────────────────────
    # A logging aid: the user enters their reading app's running cumulative total
    # and we log the *difference* since their last entry as a normal manual
    # session. The cumulative totals themselves live in `total_log_baselines`
    # (private; never counted as stats) so the next diff works. media_key='' is the
    # global bucket; a non-empty key is a per-media baseline.
    def get_total_log_state(self, media_key=""):
        b = get_total_log_baseline(media_key or "")
        return {
            "mode":         get_setting("total_log_mode", "global"),
            "has_baseline": b is not None,
            "base_secs":    b["base_secs"]  if b else 0,
            "base_chars":   b["base_chars"] if b else 0,
            # Last media the user had selected in the box, so it survives reloads.
            "last_media":   get_setting("total_log_last_media", ""),
        }

    def set_total_log_mode(self, mode):
        set_setting("total_log_mode", "per_media" if mode == "per_media" else "global")
        return {"ok": True}

    def set_total_log_last_media(self, media_key):
        set_setting("total_log_last_media", media_key or "")
        return {"ok": True}

    def save_total_log_baseline(self, media_key, secs, chars=0):
        try:
            set_total_log_baseline(media_key or "", float(secs), int(chars or 0))
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def submit_total_log(self, media_key, title, new_secs, new_chars, cph, session_date):
        try:
            datetime.strptime(session_date, "%Y-%m-%d")
            base = get_total_log_baseline(media_key or "")
            # No baseline yet = starting from zero, so the first entry logs its full
            # total. "Set as baseline" stays the escape hatch for pre-existing hours
            # the user does NOT want logged.
            base_secs  = float(base["base_secs"]) if base else 0.0
            base_chars = int(base["base_chars"])  if base else 0

            new_secs   = float(new_secs)
            delta_secs = new_secs - base_secs
            if delta_secs <= 0:
                return {"ok": False, "error": (
                    "New total must be greater than the last recorded total."
                    if base else "Enter a total greater than 0.")}
            delta_hours = delta_secs / 3600.0

            has_chars = new_chars not in (None, "", 0, "0")
            if has_chars:
                delta_chars = max(0, int(float(new_chars)) - base_chars)
            elif cph not in (None, "", 0, "0"):
                delta_chars = int(round(float(cph) * delta_hours))
            else:
                delta_chars = 0

            insert_manual_session("Reading", delta_secs / 60.0, title or "", session_date, delta_chars)
            db.record_recent_log_title("total", title or "")

            # Advance the baseline: time always, chars only if a new total was given.
            new_base_chars = int(float(new_chars)) if has_chars else base_chars
            set_total_log_baseline(media_key or "", new_secs, new_base_chars)

            return {
                "ok": True,
                "logged_secs":  delta_secs,
                "logged_chars": delta_chars,
                "base_secs":    new_secs,
                "base_chars":   new_base_chars,
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Manual per-game time adjustment ─────────────────────────────────────────
    def get_game_time_adjust(self, game_id, session_date=None):
        """Current manual time adjustment (in minutes) for one game on a display
        date. SIGNED, matching the table's own convention: negative removes dead
        time, positive credits time GSM under-measured."""
        d = session_date or get_today()
        return {"date": d, "game_id": game_id,
                "adjust_minutes": round(get_manual_time_adjust(d, game_id) / 60, 1)}

    def set_game_time_adjust(self, game_id, adjust_minutes, session_date=None):
        """Adjust one game's time on a display date by a SIGNED number of minutes.

        Negative shaves dead/AFK time GSM over-counted; positive credits time it
        under-counted — the live pull derives time as chars ÷ speed rather than
        measuring it, so a slightly high speed figure loses real minutes. 0
        clears the override. Survives GSM re-ingests (separate overlay table)."""
        try:
            if not game_id:
                return {"ok": False, "error": "no game_id (only GSM games can be adjusted)"}
            d = session_date or get_today()
            datetime.strptime(d, "%Y-%m-%d")
            mins = float(adjust_minutes)
            set_manual_time_adjust(d, game_id, mins * 60 if mins else 0)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Manual rollover displacement ────────────────────────────────────────────
    def get_rollover_attribution(self, game_id, source_date):
        """Chars/minutes of this GSM game's source_date reading currently assigned to
        the previous logical day. Backs the per-row rollover-edit prompt."""
        return {"ok": True, **db.get_rollover_attribution(game_id, source_date)}

    def set_rollover_attribution(self, game_id, source_date, chars, minutes):
        """Assign `chars`/`minutes` of a GSM game's source_date reading to the previous
        logical day (rollover displacement). Clamped to the row's totals; 0/0 clears."""
        try:
            if not game_id:
                return {"ok": False, "error": "no game_id (only GSM rows can be rolled over)"}
            datetime.strptime(source_date, "%Y-%m-%d")
            res = db.set_rollover_attribution(game_id, source_date, chars, minutes)
            self._notify()
            return {"ok": True, **res}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Delete session ────────────────────────────────────────────────────────
    def delete_session(self, session_id):
        try:
            con = sqlite3.connect(DB_PATH)
            con.execute("DELETE FROM sessions WHERE id=?", (int(session_id),))
            con.commit()
            con.close()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── CSV import ────────────────────────────────────────────────────────────
    def open_csv_dialog(self):
        try:
            result = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=False,
                file_types=('CSV Files (*.csv)', 'All files (*.*)')
            )
            return result[0] if result else None
        except Exception as e:
            print(f"[dialog] {e}")
            return None

    def do_import_csv(self, path):
        imp, skip = import_csv_file(path)
        return {"imported": imp, "skipped": skip}

    # ── ッツ Reader ──────────────────────────────────────────────────────────────
    def open_ttsu_zip_dialog(self):
        try:
            result = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=False,
                file_types=('Zip Files (*.zip)', 'All files (*.*)')
            )
            return result[0] if result else None
        except Exception as e:
            print(f"[dialog] {e}")
            return None

    def do_import_ttsu_zip(self, path):
        try:
            with open(path, 'rb') as f:
                zip_bytes = f.read()
            result = import_ttsu_zip_data(zip_bytes)
            self._notify()
            return {"ok": True, **result}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def do_import_ttsu_zip_b64(self, b64_str):
        try:
            zip_bytes = base64.b64decode(b64_str)
            result = import_ttsu_zip_data(zip_bytes)
            self._notify()
            return {"ok": True, **result}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── GSM ───────────────────────────────────────────────────────────────────
    def pull_gsm(self, url=None):
        if url:
            imports.GSM_API = url
        r = pull_gsm_now(url)
        if r:
            return {"ok": True, "chars": r.get("chars_read", 0),
                    "title": r.get("title", ""),
                    "cards": r.get("cards_mined", 0),
                    "speed": r.get("reading_speed", 0)}
        return {"ok": False}

    def test_gsm(self, url):
        try:
            r = requests.get(url, timeout=4)
            r.raise_for_status()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── GSM per-sitting evidence (shadow phase) ───────────────────────────────
    # Read-only readout of what /api/today-stats says
    # the rollover split should have been, versus what the snapshot writer
    # actually recorded. Nothing here changes a displayed number.
    def gsm_evidence_report(self):
        rows = get_gsm_evidence_report()
        complete = [r for r in rows if r["complete"]]
        deltas   = [r["secs_delta"] for r in complete if r["secs_delta"] is not None]
        return {
            "ok":        True,
            "mode":      imports.today_stats_mode(),
            "rows":      rows,
            "days":      len(rows),
            "complete":  len(complete),
            "applied":   sum(1 for r in rows if r["time_source"] == "measured"),
            "disagree":  sum(1 for r in rows if not r["agrees"]),
            # The Phase 2 gate: mean measured-minus-derived seconds on days where
            # evidence saw everything. Near zero means GSM's per-sitting seconds
            # and chars ÷ speed agree, and the live row can switch to measured.
            "mean_secs_delta": round(sum(deltas) / len(deltas), 1) if deltas else None,
            "max_secs_delta":  round(max(deltas, key=abs), 1) if deltas else None,
        }

    def gsm_collect_evidence_now(self):
        """Force an out-of-band evidence pull, so the Settings readout doesn't
        have to wait for the next WAL-triggered pull."""
        return imports.collect_today_stats_evidence(
            get_setting("gsm_url", imports.GSM_API)
        )

    # ── GSM history import (reads GSM's local SQLite) ─────────────────────────
    def gsm_list_games(self):
        """Enumerate games found in GSM's local DB along with current tracker
        prefs. Used by the GSM history import UI."""
        return {"ok": True, "path": get_gsm_db_path(), "games": list_gsm_db_games()}

    def gsm_set_game_prefs(self, game_id, track, count_as_time):
        """Update per-game track / count_as_time. Creates a metadata row if
        the game hasn't been seen by the API yet."""
        if not game_id:
            return {"ok": False, "error": "game_id required"}
        con = sqlite3.connect(DB_PATH)
        try:
            con.execute("""
                INSERT INTO gsm_games (game_id, game_name, last_updated, track, count_as_time)
                VALUES (?, '', ?, ?, ?)
                ON CONFLICT(game_id) DO UPDATE SET
                  track         = excluded.track,
                  count_as_time = excluded.count_as_time
            """, (game_id, datetime.now().isoformat(),
                  1 if track else 0, 1 if count_as_time else 0))
            con.commit()
        finally:
            con.close()
        return {"ok": True}

    def gsm_preview_import(self):
        return {"ok": True, "games": import_gsm_history_preview()}

    def gsm_apply_import(self):
        result = import_gsm_history_apply()
        self._notify()
        return {"ok": True, "games": result}

    def gsm_list_anomalies(self):
        return {"ok": True, "anomalies": list_gsm_sync_anomalies()}

    def gsm_resolve_anomaly(self, anomaly_id, apply_change):
        r = acknowledge_gsm_sync_anomaly(int(anomaly_id), bool(apply_change))
        if r.get("ok"):
            self._notify()
        return r

    # ── Book covers ───────────────────────────────────────────────────────────
    def set_book_cover(self, title, b64_str):
        try:
            mime, b64_out = _shrink_cover_b64(b64_str)
            data_url = f"data:{mime};base64,{b64_out}"
            con = sqlite3.connect(DB_PATH)
            con.execute("""
                INSERT OR REPLACE INTO book_covers (title, image_data, updated_at)
                VALUES (?, ?, ?)
            """, (title, data_url, datetime.now().isoformat()))
            con.commit()
            con.close()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def import_epub(self, title, b64_str, overwrite=False):
        """Extract an EPUB's cover + total character count and apply them to a
        media entry: cover -> book_covers, char count -> media_char_counts (the
        progress-bar length). Touches NO session/reading data — only how long the
        bar thinks the book is, plus its cover.

        When the title already has a cover and/or a length and overwrite is
        False, returns {needs_confirm: True, ...} with old/new values WITHOUT
        writing, so the UI can confirm the replacement first."""
        try:
            zip_bytes = base64.b64decode(b64_str)
        except Exception as e:
            return {"ok": False, "error": f"Could not decode file: {e}"}
        res = imports.extract_epub(zip_bytes)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error", "Could not read EPUB.")}

        new_count   = int(res.get("char_count") or 0)
        cover_found = bool(res.get("cover_found"))
        if new_count <= 0 and not cover_found:
            return {"ok": False,
                    "error": "No cover or Japanese text found in this EPUB."}

        row = _q1("SELECT char_count FROM media_char_counts WHERE title=?", title)
        old_count = int(row[0]) if row else 0
        # Only a *different* length counts as a replacement — re-dropping the same
        # EPUB (identical count) shouldn't prompt.
        would_replace_count = old_count > 0 and new_count > 0 and new_count != old_count

        # Likewise for the cover: shrink the incoming image the same way stored
        # covers are, and compare — an identical cover isn't a replacement.
        would_replace_cover = False
        if cover_found:
            existing = _q1("SELECT image_data FROM book_covers WHERE title=?", title)
            if existing:
                try:
                    mime, b64_out = _shrink_cover_b64(res["cover_b64"])
                    would_replace_cover = f"data:{mime};base64,{b64_out}" != existing[0]
                except Exception:
                    would_replace_cover = True  # can't compare → treat as a change

        if (would_replace_count or would_replace_cover) and not overwrite:
            return {"ok": False, "needs_confirm": True, "title": title,
                    "new_count": new_count, "old_count": old_count,
                    "cover_found": cover_found,
                    "would_replace_count": would_replace_count,
                    "would_replace_cover": would_replace_cover}

        try:
            if cover_found:
                r = self.set_book_cover(title, res["cover_b64"])
                if not r.get("ok"):
                    return {"ok": False,
                            "error": r.get("error", "Cover write failed.")}
            if new_count > 0:
                db.db_set_media_char_count(title, new_count)
        except Exception as e:
            return {"ok": False, "error": str(e)}

        return {"ok": True, "char_count": new_count, "count_set": new_count > 0,
                "cover_found": cover_found,
                "chapter_candidates": res.get("chapter_candidates") or []}

    def extract_epub_meta(self, b64_str):
        """Preview an EPUB for the Add-media 'Epub import' tab: pull its title,
        length (chars) and cover WITHOUT touching the DB, so the UI can show the
        values for the user to adjust before committing. Returns
        {ok, title, char_count, cover_b64, cover_mime, cover_found}."""
        try:
            zip_bytes = base64.b64decode(b64_str)
        except Exception as e:
            return {"ok": False, "error": f"Could not decode file: {e}"}
        res = imports.extract_epub(zip_bytes)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error", "Could not read EPUB.")}
        return {
            "ok":          True,
            "title":       res.get("title") or "",
            "char_count":  int(res.get("char_count") or 0),
            "cover_b64":   res.get("cover_b64"),
            "cover_mime":  res.get("cover_mime"),
            "cover_found": bool(res.get("cover_found")),
            "chapter_candidates": res.get("chapter_candidates") or [],
        }

    def add_media_epub(self, title, atype, minutes, session_date, book_chars,
                       cover_b64=None, chars_read=0):
        """Create a brand-new media entry from the Add-media 'Epub import' tab,
        using the (possibly user-edited) title/length/cover taken from an EPUB.
        Writes a seed session (source='manual_media', so the card surfaces on the
        grid), the progress-bar length (media_char_counts) and the cover
        (book_covers). `minutes` may be 0 — the card then appears as a
        not-yet-started ('to read') entry, in which case `chars_read` is ignored
        (a chars-without-time session is meaningless). Note `book_chars` (the
        EPUB's total LENGTH -> the bar's target) is distinct from `chars_read`
        (what the user has already read -> the seed session's chars)."""
        try:
            title = (title or "").strip()
            if not title:
                return {"ok": False, "error": "Enter a title."}
            datetime.strptime(session_date, "%Y-%m-%d")
            mins = float(minutes or 0)
            if mins < 0:
                return {"ok": False, "error": "Minutes can't be negative."}
            if _q1("SELECT 1 FROM sessions WHERE title=?", title):
                return {"ok": False,
                        "error": f"“{title}” is already tracked — edit the title, "
                                 "or drop the EPUB on its cover box instead."}
            seed_chars = int(chars_read or 0) if mins > 0 else 0
            create_manual_media(title, atype or "Reading", mins, session_date, seed_chars)
            n = int(book_chars or 0)
            if n > 0:
                db.db_set_media_char_count(title, n)
            cover_found = False
            if cover_b64:
                r = self.set_book_cover(title, cover_b64)
                if not r.get("ok"):
                    return {"ok": False, "error": r.get("error", "Cover write failed.")}
                cover_found = True
            return {"ok": True, "char_count": n, "cover_found": cover_found}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Series ────────────────────────────────────────────────────────────────
    def get_series(self):
        return get_series_data()

    def create_series(self, title1, title2):
        try:
            con = sqlite3.connect(DB_PATH)
            con.execute("PRAGMA foreign_keys = ON")
            now = datetime.now().isoformat()
            cur = con.execute(
                "INSERT INTO series (name, created_at) VALUES (?, ?)", (None, now)
            )
            s_id = cur.lastrowid
            con.execute(
                "INSERT INTO series_members (series_id, title, position, added_at) VALUES (?,?,?,?)",
                (s_id, title1, 0, now)
            )
            con.execute(
                "INSERT INTO series_members (series_id, title, position, added_at) VALUES (?,?,?,?)",
                (s_id, title2, 1, now)
            )
            con.commit()
            con.close()
            return {"ok": True, "series_id": s_id}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def add_to_series(self, series_id, title):
        try:
            con = sqlite3.connect(DB_PATH)
            con.execute("PRAGMA foreign_keys = ON")
            max_pos = con.execute(
                "SELECT COALESCE(MAX(position),0) FROM series_members WHERE series_id=?",
                (int(series_id),)
            ).fetchone()[0]
            con.execute(
                "INSERT OR IGNORE INTO series_members (series_id, title, position, added_at) "
                "VALUES (?,?,?,?)",
                (int(series_id), title, max_pos + 1, datetime.now().isoformat())
            )
            con.commit()
            con.close()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def remove_from_series(self, series_id, title):
        try:
            con = sqlite3.connect(DB_PATH)
            con.execute("PRAGMA foreign_keys = ON")
            con.execute(
                "DELETE FROM series_members WHERE series_id=? AND title=?",
                (int(series_id), title)
            )
            remaining = con.execute(
                "SELECT COUNT(*) FROM series_members WHERE series_id=?", (int(series_id),)
            ).fetchone()[0]
            if remaining < 2:
                con.execute("DELETE FROM series_members WHERE series_id=?", (int(series_id),))
                con.execute("DELETE FROM series WHERE id=?", (int(series_id),))
            con.commit()
            con.close()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def rename_series(self, series_id, name):
        try:
            con = sqlite3.connect(DB_PATH)
            con.execute("UPDATE series SET name=? WHERE id=?", (name.strip() or None, int(series_id)))
            con.commit()
            con.close()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Milestones ────────────────────────────────────────────────────────────
    def list_milestones(self, title):
        try:
            return db.db_list_milestones(title)
        except Exception as e:
            print(f"[milestones] list: {e}")
            return []

    def apply_epub_chapters(self, title, sections, total, replace=False,
                            set_length=True):
        """Turn the user's EPUB section decisions into chars-unit milestones for
        `title`. `sections` is the extractor's full chapter_candidates list, each
        carrying the state the user left it in ('chapter'/'merge'/'skip'); `total`
        is the book's raw char count. imports._epub_finalize compacts the skipped
        sections out of the axis, so it also hands back the adjusted book length.

        That length is written back to media_char_counts unless `set_length` is
        false — the EPUB paths commit the RAW total before this runs, and leaving
        it there would put the progress bar on a different axis than the
        milestones it draws. `set_length=False` is for when the user hand-edited
        the length in the Add-media form and we'd be clobbering their number.
        `replace=True` clears the title's existing milestones first."""
        try:
            title = (title or "").strip()
            if not title:
                return {"ok": False, "error": "Missing title."}
            raw = float(total or 0)
            finalized, adj_total = imports._epub_finalize(sections or [], raw)
            items = [{"name": c["name"], "unit": "chars",
                      "start_val": c["start_chars"], "end_val": c["end_chars"]}
                     for c in finalized]
            if not items:
                return {"ok": False, "error": "No chapters selected."}
            res = db.db_add_milestones_bulk(title, items, replace=bool(replace))
            if res.get("ok") and set_length and 0 < adj_total < raw:
                db.db_set_media_char_count(title, int(round(adj_total)))
                res["length_set"] = int(round(adj_total))
            return res
        except Exception as e:
            print(f"[milestones] epub chapters: {e}")
            return {"ok": False, "error": str(e)}

    def get_milestone_detail(self, milestone_id):
        try:
            return db.db_get_milestone_detail(milestone_id)
        except Exception as e:
            print(f"[milestones] detail: {e}")
            return None

    def add_milestone(self, title, name, unit, start_val, end_val, color=None):
        try:
            return db.db_add_milestone(title, name, unit, start_val, end_val, color)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update_milestone(self, milestone_id, name, unit, start_val, end_val, color=None):
        try:
            return db.db_update_milestone(milestone_id, name, unit, start_val, end_val, color)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete_milestone(self, milestone_id):
        try:
            return db.db_delete_milestone(milestone_id)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def end_milestone(self, milestone_id):
        try:
            return db.db_end_milestone(milestone_id)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def reorder_milestones(self, title, ordered_ids):
        try:
            return db.db_reorder_milestones(title, ordered_ids)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Media completion ──────────────────────────────────────────────────────
    def set_media_complete(self, title, complete):
        """Mark a media entry finished (or clear the mark). Display-only flag."""
        try:
            return db.db_set_media_complete(title, bool(complete))
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_media_status(self, title, status):
        """Set a title's status: in_progress | on_hold | completed | dropped.
        Display-only, like set_media_complete (Completed IS that flag)."""
        try:
            return db.db_set_media_status(title, str(status))
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_series_status(self, series_id, status):
        """Apply a status to every volume of a series (Completed volumes are
        spared unless the pick is Completed). A series has no status of its own."""
        try:
            return db.db_set_series_status(int(series_id), str(status))
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_media_chars_excluded(self, title, excluded):
        """Withhold a title's characters from global figures (or restore them).

        Display-only overlay, like set_media_complete: it never touches session
        rows, so it survives GSM re-ingests and toggles retroactively. Time is
        unaffected — the title keeps every second it logged."""
        try:
            return db.db_set_media_chars_excluded(title, bool(excluded))
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_media_char_count(self, title, char_count):
        """Set (or clear, with 0) the user-entered total length in characters
        that powers a media entry's completion bar."""
        try:
            return db.db_set_media_char_count(title, char_count)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Title aliases ──────────────────────────────────────────────────────────
    def set_title_alias(self, original, display):
        """Set or clear a display alias for a title. Pass display='' to clear."""
        try:
            display = (display or "").strip()
            con = sqlite3.connect(DB_PATH)
            if not display or display == original:
                con.execute("DELETE FROM title_aliases WHERE original_title=?", (original,))
            else:
                con.execute("""
                    INSERT OR REPLACE INTO title_aliases (original_title, display_title, updated_at)
                    VALUES (?,?,?)
                """, (original, display, datetime.now().isoformat()))
            con.commit()
            con.close()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_all_settings(self):
        from ext_server import _get_or_create_token, _get_port, get_lan_ip, lan_ingest_enabled
        lan = lan_ingest_enabled()
        return {
            "app_version":      __version__,
            "rollover_hour":    int(get_setting("rollover_hour", "0")),
            "gsm_url":          get_setting("gsm_url", imports.GSM_API),
            # 'dark' | 'light' | 'system'; ui.js reads anything else as dark.
            "theme":            get_setting("theme", "dark"),
            # Media page: 'grid' | 'list'; ui.js reads anything else as grid.
            "media_view":       get_setting("media_view", "grid"),
            # Text colour: a ui.js preset id or 'custom', and the custom pair
            # "#dark,#light". (text_tint, ui.js's computed copy, is only read
            # at start-up for the start URL.)
            "text_color":       get_setting("text_color", "default"),
            "text_custom":      get_setting("text_custom", ""),
            # Minutes the dashboard ring fills toward; 0 = no target.
            "daily_target_mins": int(get_setting("daily_target_mins", "0") or 0),
            "ext_port":         _get_port(),
            "ext_token":        _get_or_create_token(),
            "lan_ingest":       lan,
            # The address other devices dial. Reflects the SETTING, not the live
            # socket: after flipping the toggle the user needs the new address
            # before the restart that actually rebinds it.
            "ext_host":         get_lan_ip() if lan else "127.0.0.1",
            "inbox_url":        get_setting("inbox_url", ""),
            "inbox_drain_secs": int(get_setting("inbox_drain_secs", "120")),
            "gsm_debounce_secs": int(get_setting("gsm_debounce_secs", "60")),
            "gsm_settle_secs":  int(get_setting("gsm_settle_secs", "180")),
            "gsm_open_gap_secs": int(get_setting("gsm_open_gap_secs", "0")),
            "gsm_today_stats":  get_setting("gsm_today_stats", "off"),
            "first_run_complete":         get_setting("first_run_complete", "0") == "1",
            "gsm_history_include_time":   get_setting("gsm_history_include_time", "0") == "1",
            "ttsu_history_include_time":  get_setting("ttsu_history_include_time", "0") == "1",
        }

    def complete_first_run(self):
        set_setting("first_run_complete", "1")
        return {"ok": True}

    def reroll_ext_token(self):
        if self._ext_server:
            new_token = self._ext_server.reroll_token()
            return {"ok": True, "token": new_token}
        return {"ok": False}

    def get_inbox_status(self):
        """Backlog readout for Settings. A drain that quietly stops working is the
        failure mode worth surfacing — an unreachable inbox on its own is not."""
        if not self._drain:
            return {"enabled": False}
        return self._drain.status()

    def drain_inbox_now(self):
        if not self._drain:
            return {"ok": False, "error": "drain not running"}
        try:
            n = self._drain.drain_once()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "applied": n, **self._drain.status()}

    def get_backup_status(self):
        """Offsite backup readout for Settings.

        The staleness of `last_pushed` is the whole safety mechanism: two copies
        quietly become one the moment the push stops working, and nothing else
        in the app would ever say so.
        """
        return backup.push_status()

    def save_settings(self, data):
        for key, value in data.items():
            if isinstance(value, bool):
                value = "1" if value else "0"
            set_setting(key, str(value))
        if "gsm_url" in data:
            imports.GSM_API = data["gsm_url"]
        if "gsm_debounce_secs" in data and gsm_wal_handler is not None:
            gsm_wal_handler._debounce_secs = int(data["gsm_debounce_secs"])
        if "gsm_settle_secs" in data and gsm_wal_handler is not None:
            gsm_wal_handler._settle_secs = int(data["gsm_settle_secs"])
        if "gsm_open_gap_secs" in data and gsm_wal_handler is not None:
            gsm_wal_handler._open_gap_secs = int(data["gsm_open_gap_secs"])
        return {"ok": True}

    # ── Internal ──────────────────────────────────────────────────────────────
    def _notify(self):
        if self._window:
            try:
                self._window.evaluate_js(
                    "if(typeof onDataChanged==='function') onDataChanged()"
                )
            except Exception:
                pass


gsm_wal_handler = None  # set in main(); read by Api.save_settings


# ── Entry point ───────────────────────────────────────────────────────────────
def main():
    global gsm_wal_handler

    # One instance per data dir. First thing in main(): before devlog.install()
    # (which opens konseki.log in "w" mode and would truncate the running
    # instance's log) and before any DB, scan, or backup work.
    lock = singleton.SingleInstance()
    if not lock.acquire(timeout=singleton.HANDOFF_SECS
                        if singleton.RESTART_FLAG in sys.argv else 0.0):
        if not singleton.ask_running_instance_to_show():
            singleton.show_already_running_dialog()
        return

    devlog.install()  # before anything prints — captures stdout/stderr for the Dev tab

    # Give Windows an explicit AppUserModelID so the taskbar button is treated
    # as its own app (and uses the window's Konseki icon) instead of being
    # grouped under pythonw.exe and borrowing Python's icon.
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Konseki")
        except Exception:
            pass

    init_db()
    catalog.init_catalog_db()
    backup.ensure_backup()
    # Short first tick so a brief session still gets its zip offsite. The push
    # itself is never done here — a connect timeout to a sleeping Pi must not
    # sit between launch and the window appearing.
    backup.schedule_backups(delay=backup.FIRST_TICK_SECONDS)

    # Auto-mark existing users as having completed first-run setup so they don't see the prompt
    if get_setting("first_run_complete", "") == "":
        has_data = (_q1("SELECT 1 FROM sessions LIMIT 1") is not None)
        set_setting("first_run_complete", "1" if has_data else "0")

    api              = Api()
    ext_server       = ExtServer(on_import=api._notify)
    api._ext_server  = ext_server
    ext_server.start()

    # Drains the always-on inbox into the DB. No-ops unless inbox_url is set.
    drain_loop       = DrainLoop(on_applied=api._notify)
    api._drain       = drain_loop
    drain_loop.start()

    html_dir  = Path(__file__).parent
    html_path = html_dir / "ui.html"

    # Open in the saved mode and text colour. ui.js only learns the settings
    # in init(), after pywebview's API is up, so the page would paint Dark in
    # the default text colour first and then switch. Both ride in the URL
    # fragment for the inline script at the top of ui.html to apply before
    # first paint (pywebview serves local files over its own HTTP server and
    # keeps a #fragment on the served URL), and the window background matches
    # ui.css's --surface for the moment before the page paints. Anything but
    # light/system opens Dark, same as ui.js.
    mode      = get_setting("theme", "dark")
    light     = mode == "light" or (mode == "system" and _windows_prefers_light())
    window_bg = "#EFEDE7" if light else "#0E0F11"
    start_url = _start_url(html_path, mode, get_setting("text_tint", ""))

    win = webview.create_window(
        APP_NAME,
        start_url,
        js_api=api,
        width=1040,
        height=720,
        min_size=(860, 580),
        background_color=window_bg,
    )
    api._window = win

    # Answer duplicate launches by raising this window (pings queued during the
    # startup work above are handled as soon as the loop starts).
    lock.serve(win.show)

    # GSM WAL watcher — fires pull when GSM writes to its database
    appdata     = os.getenv("APPDATA") or os.path.expanduser("~/.config")
    gsm_dir     = os.path.join(appdata, "GameSentenceMiner")
    gsm_observer = None
    gsm_wal_handler = None
    if os.path.isdir(gsm_dir):
        def _on_gsm_change():
            result = pull_gsm_now()
            if result:
                print(f"[gsm-watch] Auto-pulled: {result.get('chars_read', 0)} chars  "
                      f"| {result.get('title', '')}")
                api._notify()
        debounce = int(get_setting("gsm_debounce_secs", "60"))
        settle   = int(get_setting("gsm_settle_secs", "180"))
        open_gap = int(get_setting("gsm_open_gap_secs", "0"))
        gsm_wal_handler = GsmWalHandler(_on_gsm_change, debounce_secs=debounce,
                                        settle_secs=settle, open_gap_secs=open_gap)
        gsm_observer = Observer()
        gsm_observer.schedule(gsm_wal_handler, gsm_dir, recursive=False)
        gsm_observer.start()
        print(f"[gsm-watch] Watching {gsm_dir} (debounce={debounce}s, "
              f"settle={settle}s, open_gap={open_gap}s)")
    else:
        print(f"[gsm-watch] {gsm_dir} not found — watcher disabled")

    # System tray (requires pystray + Pillow)
    tray_icon = None
    if _TRAY_AVAILABLE:
        _state = {"quitting": False, "restarting": False}

        def _show(icon, item):
            win.show()

        def _pull_gsm(icon, item):
            result = pull_gsm_now()
            if result:
                api._notify()

        def _restart(icon, item):
            _state["quitting"] = True
            _state["restarting"] = True
            icon.stop()
            win.destroy()

        def _quit(icon, item):
            _state["quitting"] = True
            icon.stop()
            win.destroy()

        def _on_closing():
            if _state["quitting"]:
                return True  # allow the destroy from _quit to proceed
            win.hide()
            return False     # cancel user-initiated close; hide instead

        tray_icon = pystray.Icon(
            APP_NAME,
            _make_tray_image(),
            f"{APP_NAME} {__version__}",
            menu=pystray.Menu(
                pystray.MenuItem("Open", _show, default=True),
                pystray.MenuItem("Pull GSM Now", _pull_gsm),
                pystray.MenuItem("Restart", _restart),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit", _quit),
            ),
        )
        tray_icon.run_detached()
        win.events.closing += _on_closing

    try:
        app_icon = Path(__file__).parent / "assets" / "icon.ico"
        webview.start(
            debug=bool(os.environ.get("IMMERSION_TRACKER_DATA_DIR")),
            icon=str(app_icon) if app_icon.exists() else None,
        )
    finally:
        if gsm_observer:
            gsm_observer.stop()
            gsm_observer.join()
        if tray_icon:
            tray_icon.stop()
        drain_loop.stop()
        ext_server.stop()
        lock.release()  # before the spawn below, so the replacement can acquire
        if _TRAY_AVAILABLE and _state.get("restarting"):
            base = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, *sys.argv]
            # Strip any inherited flag so repeated restarts don't accumulate it.
            args = [a for a in base if a != singleton.RESTART_FLAG] + [singleton.RESTART_FLAG]
            subprocess.Popen(args, close_fds=True)


if __name__ == "__main__":
    main()
