# Konseki

A language-immersion tracker for Windows. It pulls your reading/listening stats/sessions
from [GameSentenceMiner (GSM)](https://github.com/bpwhelan/GameSentenceMiner), [ッツ Reader (ttsu)](https://reader.ttsu.app), and Youtube, and aggregates everything into one place. It's intended to run in your tray and update itself as you read.

## Features

- **Automatic GSM stats** — watches GSM's database and pulls new sessions hands-off
  (or pull manually with a button / tray menu if you'd rather opt out of auto-logging).
- **ッツ Reader sync** — via the browser extension (below).
- **Video tracking** — semi-automatic, via the browser extension.
- **Manual log entry** — for reading/listening done anywhere else.
- **Goals, stats & charts** — daily/weekly totals, streaks, reading speed,
  per-title detail, activity breakdowns, and heatmaps.
- **Reading catalog** — a spreadsheet-style ledger of titles read.
- **7-day rolling backups** of your data.

## Requirements

- Windows 10/11
- Python 3 (only if running from source — see below)

## Install & run

Download `Konseki.exe` from the [latest release](https://github.com/au40/Konseki/releases/latest)
and run it. It isn't code-signed, so Windows SmartScreen may say "Windows protected your
PC" — click **More info → Run anyway**.

To run from source:

```
pip install -r requirements.txt
python src/tracker.py
```

Konseki is meant to stay open in your tray, monitoring GSM for changes and updating
automatically. Closing the window hides it to the tray, so quit from the tray menu.

## Browser extension (optional)

The Firefox extension ("Konseki Sync") is needed for **ッツ Reader automatic imports**
and **video tracking**. Download the `.xpi` from the
[latest release](https://github.com/au40/Konseki/releases/latest), then in Firefox open
`about:addons`, click the gear, and choose **Install Add-on From File…**. It's signed by
Mozilla and updates itself. Use the extension version that matches your app.

It talks to the app over a local-only HTTP server (`127.0.0.1`) secured with a shared
token. To work on it, load `ext/` instead via `about:debugging` → **Load Temporary Add-on**.

## Anki add-on (optional)

Posts your Anki review time to Konseki. Download the `.ankiaddon` from the
[latest release](https://github.com/au40/Konseki/releases/latest) and install it in Anki
with **Tools → Add-ons → Install from file…**, or from source with
`python tools/install_anki_addon.py`. See [anki/README.md](anki/README.md).

## Data

Everything lives in `~/immersion-tracker/`:

- `tracker.db` — sessions and stats
- `catalog.db` — the reading catalog
- backups are kept here too (7-day rolling)

## Development

`dev.ps1` launches the app against an isolated `dev-data/` folder so your real data is
untouched:

```
.\dev.ps1          # launch with existing dev data
.\dev.ps1 -Fresh   # wipe dev data first (simulate a fresh install)
```

## Releasing

The app and the extension share one version number: bump `src/version.py` and
`ext/manifest.json` together. Then:

```
python tools/release.py 1.2.0 --dry-run   # rehearse from what's in git now
git tag v1.2.0; git push origin v1.2.0
python tools/release.py 1.2.0             # build, sign, draft the GitHub release
```

The script builds from a clean checkout of the tag in a fresh venv pinned by
`requirements-lock.txt`, runs the tests, signs the extension through Mozilla
(unlisted; needs `WEB_EXT_API_KEY` / `WEB_EXT_API_SECRET`), and creates a **draft**
release. After publishing it, commit and push `updates.json`, which is what tells
installed copies of the extension about the new version. Details are at the top of
[tools/release.py](tools/release.py).

## License

MIT — see [LICENSE](LICENSE). Bundled third-party libraries (Chart.js,
flatpickr) keep their own licenses; see [THIRD-PARTY.md](THIRD-PARTY.md).
