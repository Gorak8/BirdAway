#!/bin/zsh
# Daily Nanit refresh, meant to be run by launchd (see README "Run it every morning").
#   1. export from NANIT_SINCE through today into ./nanit_data (today = last night + this morning)
#   2. rebuild ./nanit_report (charts, daily CSV, combined JSON)
#   3. copy <baby>_nanit_all_data.json, <baby>_daily.csv and <baby>_log_recent.csv into NANIT_DRIVE_DIR
#      (a folder that Google Drive for desktop syncs), overwriting yesterday's copies
# Nothing here needs your password: it uses the saved session from `nanit_export.py login`.
set -u
cd "${0:A:h}" || exit 1

SINCE="${NANIT_SINCE:-$(date -v-90d +%Y-%m-%d)}"
UNTIL="$(date +%Y-%m-%d)"
DRIVE_DIR="${NANIT_DRIVE_DIR:-}"

notify() {  # a macOS notification, so a failure doesn't go unnoticed
  /usr/bin/osascript -e "display notification \"$1\" with title \"Nanit daily export\"" >/dev/null 2>&1
}

echo "=== $(date '+%Y-%m-%d %H:%M:%S') daily run, $SINCE to $UNTIL"

if ! out=$(/usr/bin/python3 nanit_export.py export --since "$SINCE" --until "$UNTIL" --out nanit_data 2>&1); then
  print -r -- "$out"
  if [[ "$out" == *"login"* ]]; then
    notify "Nanit login expired. Open Terminal and run: python3 nanit_export.py login"
  else
    notify "Export failed. See daily.log in the Nanit folder."
  fi
  exit 1
fi
print -r -- "$out" | tail -5

if ! /usr/bin/python3 nanit_report.py --data nanit_data --out nanit_report; then
  notify "Report step failed. See daily.log in the Nanit folder."
  exit 1
fi

if [[ -z "$DRIVE_DIR" || ! -d "$DRIVE_DIR" ]]; then
  echo "Drive folder not found ('$DRIVE_DIR'): files were not copied"
  notify "Export done, but the Google Drive folder was not found."
  exit 1
fi

for f in nanit_report/*_all_data.json; do
  slug="${${f:t}%_all_data.json}"
  cp "$f" "$DRIVE_DIR/${slug}_nanit_all_data.json" || { notify "Copy to Google Drive failed."; exit 1; }
  cp "nanit_report/${slug}_daily.csv" "$DRIVE_DIR/${slug}_daily.csv" || { notify "Copy to Google Drive failed."; exit 1; }
  cp "nanit_report/${slug}_log_recent.csv" "$DRIVE_DIR/${slug}_log_recent.csv" || { notify "Copy to Google Drive failed."; exit 1; }
  echo "copied ${slug} files to $DRIVE_DIR"
done
echo "done"
