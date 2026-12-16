#!/usr/bin/env bash
# One-time setup (and later re-deploys) of the Nanit -> Google Sheet refresher in your own
# Google Cloud project. Run it in Google Cloud Shell, from anywhere:
#
#     SHEET_ID=<your sheet id> NANIT_SINCE=<first day, YYYY-MM-DD> bash nanit_cloud/setup.sh
#
# Safe to run again: steps that are already done are skipped, and the service is re-deployed.
set -euo pipefail
cd "$(dirname "$0")"

say()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }
die()  { printf '\n\033[31mSTOP: %s\033[0m\n' "$*" >&2; exit 1; }

PROJECT="$(gcloud config get-value project 2>/dev/null || true)"
[[ -n "$PROJECT" && "$PROJECT" != "(unset)" ]] || die "No project selected. Run: gcloud config set project <PROJECT_ID>"
SHEET_ID="${SHEET_ID:-}"
[[ "$SHEET_ID" =~ ^[A-Za-z0-9_-]{30,}$ ]] || die "Set SHEET_ID to the long id in the sheet's link (between /d/ and /edit)"
NANIT_SINCE="${NANIT_SINCE:-}"
[[ -z "$NANIT_SINCE" || "$NANIT_SINCE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || die "NANIT_SINCE must look like 2026-09-13"
REGION="${REGION:-us-east1}"
SCHEDULE="${SCHEDULE:-*/30 5-22 * * *}"   # every 30 minutes, 5:00am to 10:30pm
TIMEZONE="${TIMEZONE:-America/New_York}"
SERVICE=nanit-refresh
SA_NAME=nanit-refresher
SA="$SA_NAME@$PROJECT.iam.gserviceaccount.com"
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"

echo "Project: $PROJECT   Region: $REGION   Sheet: $SHEET_ID"

say "1/7 Turning on the Google Cloud services this uses (takes a minute or two)"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com cloudscheduler.googleapis.com sheets.googleapis.com

say "2/7 Creating the robot account ($SA_NAME)"
if ! gcloud iam service-accounts describe "$SA" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$SA_NAME" --display-name="Nanit sheet refresher"
  sleep 10  # a new account takes a moment to be usable in permissions
fi
# lets Cloud Build build the app from source (new projects don't always grant this)
gcloud projects add-iam-policy-binding "$PROJECT" --condition=None --quiet \
  --member="serviceAccount:$PROJECT_NUMBER-compute@developer.gserviceaccount.com" \
  --role=roles/run.builder >/dev/null

say "3/7 Creating the two secrets (Nanit login, refresh-link key)"
for s in nanit-session nanit-refresh-key; do
  gcloud secrets describe "$s" >/dev/null 2>&1 || gcloud secrets create "$s" --replication-policy=automatic
done
if [[ -z "$(gcloud secrets versions list nanit-refresh-key --filter='state:enabled' --format='value(name)')" ]]; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(24), end="")' \
    | gcloud secrets versions add nanit-refresh-key --data-file=-
fi
gcloud secrets add-iam-policy-binding nanit-session --member="serviceAccount:$SA" \
  --role=roles/secretmanager.secretAccessor >/dev/null
gcloud secrets add-iam-policy-binding nanit-session --member="serviceAccount:$SA" \
  --role=roles/secretmanager.secretVersionManager >/dev/null
gcloud secrets add-iam-policy-binding nanit-refresh-key --member="serviceAccount:$SA" \
  --role=roles/secretmanager.secretAccessor >/dev/null

say "4/7 Nanit login"
if [[ -z "$(gcloud secrets versions list nanit-session --filter='state:enabled' --format='value(name)')" ]]; then
  echo "No saved Nanit login yet. Log in now (your password and code are typed into Nanit only)."
  bash ./relogin.sh
else
  echo "A Nanit login is already saved. (To replace it: bash nanit_cloud/relogin.sh)"
fi

say "5/7 Building and deploying the service (takes 3-5 minutes the first time)"
cp ../nanit_export/nanit_export.py ../nanit_export/nanit_report.py .
ENV_VARS="SHEET_ID=$SHEET_ID,NANIT_TZ=$TIMEZONE,TZ=$TIMEZONE"
[[ -n "$NANIT_SINCE" ]] && ENV_VARS="$ENV_VARS,NANIT_SINCE=$NANIT_SINCE"
gcloud run deploy "$SERVICE" --source . --region "$REGION" --quiet \
  --service-account "$SA" --allow-unauthenticated \
  --max-instances 1 --concurrency 10 --timeout 900 --memory 512Mi --cpu 1 \
  --set-env-vars "$ENV_VARS" \
  --set-secrets REFRESH_KEY=nanit-refresh-key:latest
URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
KEY="$(gcloud secrets versions access latest --secret nanit-refresh-key)"
LINK="$URL/refresh?key=$KEY"

say "6/7 Scheduling automatic refreshes ($SCHEDULE, $TIMEZONE)"
JOB_ARGS=(--location "$REGION" --schedule "$SCHEDULE" --time-zone "$TIMEZONE"
          --uri "$LINK&by=schedule" --http-method GET --attempt-deadline 900s)
if gcloud scheduler jobs describe nanit-refresh --location "$REGION" >/dev/null 2>&1; then
  gcloud scheduler jobs update http nanit-refresh "${JOB_ARGS[@]}" >/dev/null
else
  gcloud scheduler jobs create http nanit-refresh "${JOB_ARGS[@]}" --max-retry-attempts 1 >/dev/null
fi

say "7/7 Done"
cat <<EOF

  1. Share the sheet with this robot account as an EDITOR (untick "Notify people"):

       $SA

  2. Your refresh link (open it to update the sheet now; bookmark it; keep it within the family):

       $LINK

  The schedule also refreshes the sheet by itself. The sheet's "Status" tab shows the last refresh.
EOF
