#!/usr/bin/env bash
# Log in to Nanit and save the login in Secret Manager for the refresher.
# Run in Google Cloud Shell when the sheet's Status tab says the Nanit login expired:
#
#     bash nanit_cloud/relogin.sh
#
# You type your Nanit email, password and the code Nanit texts/emails you. The login is written to a
# temporary file, copied into the "nanit-session" secret, and the temporary file is deleted.
set -euo pipefail
cd "$(dirname "$0")"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
chmod 700 "$TMP"

python3 ../nanit_export/nanit_export.py --session "$TMP/session.json" login
[[ -s "$TMP/session.json" ]] || { echo "Login did not finish; nothing saved." >&2; exit 1; }

gcloud secrets versions add nanit-session --data-file="$TMP/session.json" >/dev/null
echo "Saved the new Nanit login."

# older copies are still working keys to the account: destroy all but the newest
old="$(gcloud secrets versions list nanit-session --filter='state:enabled' \
        --sort-by='~createTime' --format='value(name)' | tail -n +2)"
for v in $old; do
  gcloud secrets versions destroy "$v" --secret nanit-session --quiet >/dev/null
done
echo "Removed $(echo "$old" | grep -c . || true) older copies."
