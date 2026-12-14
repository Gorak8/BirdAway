# nanit_export

Export your own Nanit baby-monitor data to **JSON and CSV** for analysis (Excel, pandas, Sheets, ...).

Nanit has no official public API. This tool uses the same unofficial `api.nanit.com`
endpoints as these open-source projects:
[wealthystudent/ha-nanit](https://github.com/wealthystudent/ha-nanit) (aionanit),
[indiefan/home_assistant_nanit](https://github.com/indiefan/home_assistant_nanit) and
[gregory-m/nanit](https://github.com/gregory-m/nanit). Nanit can change it at any time.

Needs only Python 3.9+, no extra packages.

## Use

```bash
python3 nanit_export.py login            # email, password, then the 2FA code Nanit sends you
python3 nanit_export.py babies           # list babies on the account
python3 nanit_export.py export --days 30 # last 30 days -> ./nanit_data/
python3 nanit_export.py export --since 2025-01-01 --until 2025-06-30 --format csv --tz America/New_York
```

You log in once. The refresh token is saved to `~/.nanit-export/session.json` (mode 600) and
renewed automatically. **Treat that file like a password**: it gives full access to the account.
`NANIT_EMAIL` / `NANIT_PASSWORD` env vars can be used instead of typing them.

## Output (`nanit_data/`)

| File | Source | Contents |
|---|---|---|
| `care_logs.*` | `GET /babies/{uid}/calendar` | Care Logs: `bottle_feed` (feed_amount ml), `nursing` (left/right_duration s), `diaper_change` (change_type), `pumping`, manual `sleep`; plus camera sleep sessions `auto_sleep` / `semi_auto_sleep` (duration, net_duration s) |
| `sleep_events.*` | `GET /babies/{uid}/feed` | Last `--feed-days` (default 30) of the sleep timeline (slow to page through): `FELL_ASLEEP`, `WOKE_UP`, `PUT_IN_BED`, `REMOVED`, `VISIT`, ... |
| `messages.*` | `GET /babies/{uid}/messages` | Most recent motion / sound alerts (`--messages N`, default 100) |
| `daily_summary.*` | computed | One row per day: sleep hours/sessions, bottles + ml, nursing minutes, diapers by type, event counts |
| `babies.*`, `export_info.json` | `GET /babies` | Baby/camera profile, export metadata |

Every row has `time` (Unix seconds) plus `time_local` (ISO 8601 in your timezone). Signed links
to video clips/images are removed. Sessions in `daily_summary` count on the day they start.

## Notes

- Sleep history depends on your Nanit Insights plan (0, 2, 30 or 365 days). Without Insights
  some endpoints answer HTTP 403; the tool skips those and keeps going.
- Temperature/humidity are only available live over the camera websocket, not as history, so
  they are not exported.

## Charts and app-ready files

```bash
python3 nanit_report.py        # reads ./nanit_data, writes ./nanit_report/
```

- `report.html`: charts (bottle intake, sleep per day, sleep and bottles by time of day, diapers per week). Opens offline in any browser.
- `<baby>_daily.csv` / `.json`: one row per day (bottle oz/ml, feeds, diapers by type, camera sleep hours split at midnight, logged naps, medications). The export day itself is marked `partial_day`.
- `<baby>_entries.csv` / `.json`: one row per entry with `start_local`, `end_local`, `category` (sleep / feed / diaper / medication / pumping), `amount_ml`, `amount_oz`, `duration_min`, `detail`, `note`.
- `<baby>_all_data.json`: the daily rows and all entries together in one file.
- `<baby>_log.csv`: one row per event (date, time, end_time, activity, detail, amount_oz, amount_ml, minutes, source, note), ready for a spreadsheet. `<baby>_log_recent.csv` has only the last 3 days, which is what the daily job uploads. For sleeps with an end time, `minutes` is worked out from the start and end times, because the durations stored on logged sleeps are not reliable.
- Overnight columns in the daily file: `bedtime`, `wake_time`, `night_sleep_hours`, `night_wakings`. They describe the night that ends on that date's morning: camera sleep starting between 7pm the evening before and 7am. A waking is an awake gap of 10 minutes or more.

## Run it every morning (macOS)

`nanit_daily.sh` exports everything since `NANIT_SINCE` through today (today's row holds last night and the morning so far; it is marked `partial_day` and filled in on the next run), rebuilds the report, and copies `<baby>_nanit_all_data.json` and `<baby>_daily.csv` into `NANIT_DRIVE_DIR`. That should be a folder that [Google Drive for desktop](https://www.google.com/drive/download/) syncs. macOS does not let a launchd job write into `~/Library/CloudStorage/GoogleDrive-…` unless the job's program has Full Disk Access. It also refuses to run copies of `/bin/zsh`. To keep the grant narrow, build `nanit_launcher.c` (instructions are at the top of that file), make it the job's only `ProgramArguments` entry, and give only that program Full Disk Access (System Settings > Privacy & Security > Full Disk Access > +). Otherwise, use a local folder that Drive syncs (Drive settings > My Mac > Add folder). If the login has expired or a step fails, it shows a macOS notification. Log in once by hand first (`python3 nanit_export.py login`).

Schedule it with launchd. Create `~/Library/LaunchAgents/com.nanit.daily.plist` with `StartCalendarInterval` (Hour 7, Minute 0) and `ProgramArguments` `/bin/zsh /path/to/nanit_daily.sh`. Set `NANIT_SINCE` and `NANIT_DRIVE_DIR` under `EnvironmentVariables`. Then run `launchctl load ~/Library/LaunchAgents/com.nanit.daily.plist`. If the Mac is asleep at 7, launchd runs the job when it wakes.

To keep a Google Sheet up to date, either paste `sheet_import.gs` into the Sheet (Extensions > Apps Script), set its two names, and run `installDailyTrigger` once. From then on it copies the CSV into the Sheet's first tab every day at about 7:45. Google accounts with Advanced Protection block such scripts, so the other way is a scheduled Claude task that reads the CSV with the Google Drive connector and writes it with the Google Sheets connector. That connector can only see files it created itself, so create the CSV through the connector once and let the Mac overwrite it in place.
