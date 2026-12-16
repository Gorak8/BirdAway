# Nanit → Google Sheet, run from Google Cloud: step-by-step setup

> **For Gemini (or any assistant) reading this:** you are guiding one or two non-engineers through
> this setup. Go **one step at a time**: give the step, then wait for them to say it worked (or paste
> what they see) before moving on. Use only the commands written here, copied exactly; fill in only
> the values from the "Your values" table. If the output doesn't match what a step says to expect, ask
> them to paste the exact message and use the Troubleshooting section. Rules:
> - Never ask for, or let them paste into the chat, their **Nanit password, the Nanit code, the refresh
>   link, or anything printed by `gcloud secrets versions access`**. They type the Nanit password and code
>   only into Cloud Shell when the script asks.
> - Their Google account uses **Advanced Protection** and it must stay on. Don't suggest turning it off,
>   and don't suggest Apps Script or making an OAuth app: this setup is designed not to need either.
> - Don't improvise other Google Cloud products or settings. If something isn't covered here, say so.

## What this builds

```
Cloud Scheduler (every 30 min, 5:00am–10:30pm, New York time)
        │  also: a private "refresh link" anyone in the family can tap
        ▼
Cloud Run service "nanit-refresh" (a small Python program, runs only when called)
        ├─ reads the saved Nanit login from Secret Manager ("nanit-session")
        ├─ pulls the baby's data from Nanit (same code as the old Mac job)
        ├─ saves the Nanit login back if Nanit renewed it
        └─ writes the Google Sheet as its own robot account (shared like a person):
              Daily  – one row per day (totals, bedtime, wake time, night sleep, wakings)
              Log    – every diaper, bottle and sleep with its time
              Status – when it last refreshed and whether it worked
```

Gemini, Sheets formulas and other sheets read the Sheet as usual. Nothing runs on anyone's computer.

**Why this works with Advanced Protection:** the program never signs in as you. It has its own robot
identity (a "service account"), and you share the Sheet with it the way you would with a person.

**Cost:** normally $0 to $1 a month (Cloud Run, Scheduler and Secret Manager all have free allowances).
Billing must be turned on anyway, and step 2 adds a $5 budget alert.

## Your values

| Name | Value |
|---|---|
| SHEET_ID | the long id in the Sheet's link, between `/d/` and `/edit` |
| NANIT_SINCE | the first day of data to keep, e.g. the birth date, as YYYY-MM-DD |
| Code | `https://github.com/Gorak8/BirdAway`, branch `claude/amazing-fermi-rm42bv` |
| PROJECT_ID | you get this in step 1 |

## Before you start (about 30–40 minutes)

- A computer with Chrome or Safari. Cloud Shell runs in the browser; nothing gets installed.
- Signed in to the Google account that **owns** the Sheet.
- A credit or debit card, for Google Cloud billing.
- The Nanit app's email and password, and the phone or email that gets Nanit's login code.

---

## Step 1: Create a Google Cloud project

1. Go to **https://console.cloud.google.com** and sign in. If asked, accept the terms of service.
2. At the top left, click the **project picker** (it may say "Select a project"), then **New project**.
3. **Project name:** `nanit-sheet`. Leave "Location" as "No organization". Click **Create**.
4. Wait about 30 seconds, then select the new project in the project picker.
5. Write down the **Project ID** shown under the name. It may have numbers added, e.g. `nanit-sheet-458712`.

Expected result: the console's top bar shows `nanit-sheet`.

## Step 2: Turn on billing, plus a budget alert

1. Open the menu (☰, top left), then **Billing**.
2. If it says "This project has no billing account", click **Link a billing account**, then
   **Create billing account**, and enter the card. A free-trial credit offer may appear; accepting it is fine.
3. Budget alert, recommended: in Billing, open **Budgets & alerts**, then **Create budget**.
   - Name: `nanit`. Projects: `nanit-sheet`. Amount: **$5**.
   - Keep the default alerts at 50%, 90% and 100%. Click **Finish**.

Expected result: Billing shows the project linked to a billing account.

## Step 3: Open Cloud Shell and select the project

1. Click the **Cloud Shell** icon at the top right of the console (a `>_` square).
   A terminal opens at the bottom of the page. The first time takes a minute.
2. If a popup asks to **Authorize Cloud Shell**, click **Authorize**. This is Google's own tool.
3. Paste this, replacing `PROJECT_ID` with the id from step 1, and press Enter:

   ```
   gcloud config set project PROJECT_ID
   ```

Expected result: `Updated property [core/project].` The prompt now shows the project id in yellow.

## Step 4: Download the code

Paste this into Cloud Shell:

```
git clone -b claude/amazing-fermi-rm42bv https://github.com/Gorak8/BirdAway.git birdaway && cd birdaway && ls nanit_cloud
```

Expected result: a list that includes `main.py`, `setup.sh`, `relogin.sh` and `Dockerfile`.
(If `birdaway` already exists from an earlier try, run `cd ~/birdaway && git pull` instead.)

## Step 5: Run the setup

Paste this, with **your** SHEET_ID and NANIT_SINCE, and press Enter:

```
SHEET_ID=PASTE_SHEET_ID NANIT_SINCE=YYYY-MM-DD bash nanit_cloud/setup.sh
```

The script shows numbered steps 1/7 to 7/7. Here is what to expect:

| Step | What happens | What you do |
|---|---|---|
| 1/7 | Turns on Google Cloud services. Takes 1–2 minutes. | Nothing. If asked `Do you want to continue (Y/n)?`, type `Y`. |
| 2/7 | Creates the robot account `nanit-refresher`. | Nothing |
| 3/7 | Creates two secrets: the Nanit login, and the key for the refresh link. | Nothing |
| 4/7 | **Nanit login.** Asks for `Nanit email:`, then `Nanit password:` (it stays invisible as you type, which is normal), then `2FA code` (the code Nanit texts or emails you). | Type them **into Cloud Shell only**. The program sends them to Nanit and saves only the resulting login. |
| 5/7 | Builds and deploys the program. Takes 3–5 minutes and prints a lot. | Nothing. It ends with `Service URL: https://nanit-refresh-…run.app` |
| 6/7 | Creates the 30-minute schedule. | Nothing |
| 7/7 | Prints the **robot email** and your **refresh link**. | Keep this window open for steps 6 and 7. |

Expected result: `== 7/7 Done`, followed by the robot email (ending in `.iam.gserviceaccount.com`) and
a link starting with `https://nanit-refresh-`.

## Step 6: Share the Sheet with the robot

1. Open the Sheet ("Lev – Nanit daily totals").
2. Click **Share**. Paste the robot email from step 5 (`nanit-refresher@PROJECT_ID.iam.gserviceaccount.com`).
3. Set it to **Editor**. **Untick "Notify people"**. Click **Share**. If you see a warning that the
   address is outside your organization, click **Share anyway**.

## Step 7: First refresh, and checking it

1. Open the **refresh link** from step 5 in a browser tab.
2. Wait. The page loads slowly while it works, usually 30–90 seconds and sometimes up to 3 minutes.
3. Expected page: a green **Updated**, then "The sheet now has data through *today's date*", and last
   night's bedtime, wake time, hours and wakings.
4. In the Sheet, check:
   - a new **Status** tab, with `result = OK` and `started by = link`
   - **Daily**: the last row is today (`partial_day` = TRUE, since the day isn't over)
   - **Log**: the last rows are today's diapers, bottles and sleeps

If the page says anything else, go to Troubleshooting.

## Step 8: Set up your wife's access, and Gemini

1. Send her the **refresh link** privately (e.g. a text message). Don't post it anywhere public.
   Anyone with the link can start a refresh, but the link never shows any data.
2. On her phone, open the link and save it as a shortcut:
   - **iPhone (Safari):** Share button, then **Add to Home Screen**, and name it "Refresh Nanit".
   - **Android (Chrome):** ⋮ menu, then **Add to Home screen**.
3. Make sure the Sheet is shared with **her** Google account (Share, her email, Editor or Viewer).
4. In Gemini, she can refer to the Sheet by name, for example:
   "Using my Google Sheet 'Lev – Nanit daily totals' (tabs Daily and Log), …". Tips:
   - Tap **Refresh Nanit** first when she wants up-to-the-minute data. Otherwise the data is at most 30 minutes old.
   - Ask Gemini to check the **Status** tab to see when the data was last refreshed.
5. **Don't type into the Daily, Log or Status tabs.** Each refresh rewrites them. For your own notes,
   formulas or charts, use other tabs or other sheets that refer to these tabs.

## Step 9: Turn off the old system (after step 7 worked)

The old setup was a 7:00am job on the Mac plus a Claude scheduled task at 7:45. Both should stop, so
nothing else writes to the Sheet.

1. **Mac job:** on the Mac, open Terminal and run:

   ```
   launchctl bootout gui/$(id -u)/com.nanit.daily && rm ~/Library/LaunchAgents/com.nanit.daily.plist
   ```

   (Or ask Claude Code to do it.)
2. **Claude scheduled task:** at claude.ai, open Claude Code's scheduled tasks and turn off or delete
   **"Nanit → Google Sheet (daily)"**. You can also ask Claude to do this.
3. Optional: the old files `lev_daily.csv`, `lev_log_recent.csv` and `lev_nanit_all_data.json` in the
   Drive folder "Nanit – Lev" are no longer updated. You can delete them.

## Step 10: Confirm the schedule works

After the next :00 or :30 (between 5:00am and 10:30pm New York time), the Status tab should show
`started by = schedule` with a new time. To trigger the scheduled run right away, paste in Cloud Shell:

```
gcloud scheduler jobs run nanit-refresh --location us-east1
```

---

## Looking after it

**When the Nanit login expires.** The Status tab, or the refresh page, will say **"Nanit login
expired"**. Then:

1. Open Cloud Shell from https://console.cloud.google.com (project `nanit-sheet`).
2. Run: `cd ~/birdaway && bash nanit_cloud/relogin.sh`
3. Type the Nanit email, password and code. Then open the refresh link to check.

If `~/birdaway` is gone (Cloud Shell clears its files after about 4 months of not being opened), redo step 4 first.

**Change how often it refreshes,** e.g. every 15 minutes, 24 hours a day:

```
cd ~/birdaway && SCHEDULE="*/15 * * * *" SHEET_ID=PASTE_SHEET_ID NANIT_SINCE=YYYY-MM-DD bash nanit_cloud/setup.sh
```

**Get a new refresh link** (if the old one was shared too widely):

```
python3 -c 'import secrets; print(secrets.token_urlsafe(24), end="")' | gcloud secrets versions add nanit-refresh-key --data-file=-
cd ~/birdaway && SHEET_ID=PASTE_SHEET_ID NANIT_SINCE=YYYY-MM-DD bash nanit_cloud/setup.sh
```

The script prints the new link, and the old link stops working.

**Update the program** (when Claude has made changes): run `cd ~/birdaway && git pull`, then run the
same setup command as in step 5.

**See what it did:**

```
gcloud run services logs read nanit-refresh --region us-east1 --limit 50
```

**Pause or resume the schedule:**

```
gcloud scheduler jobs pause nanit-refresh --location us-east1
gcloud scheduler jobs resume nanit-refresh --location us-east1
```

**Shut everything down** (stops all charges): in the console, open **IAM & Admin**, then **Settings**, then **Shut down** the project.

## Security notes

- The Nanit login is stored in Secret Manager. It works like a full key to the Nanit account. Only the
  project owner and the robot account can read it. When Nanit renews the login, older copies are destroyed.
- The robot can edit only what you share with it: just this Sheet.
- The refresh link only starts a refresh and shows a one-line summary. Google Cloud's request logs record
  links including the key; only the project owner can read those logs.

## Troubleshooting

| Message or symptom | What it means and what to do |
|---|---|
| `STOP: No project selected` | Run step 3's `gcloud config set project …` again. |
| `STOP: Set SHEET_ID …` | The SHEET_ID was missing or incomplete. Copy it again from the Sheet's link: the long text between `/d/` and `/edit`. |
| `Billing account … is not found` or `billing must be enabled` (step 1/7) | Billing isn't linked yet. Redo step 2, wait a minute, then rerun step 5. |
| `Permission denied` / `PERMISSION_DENIED` during 5/7 (the build) | New projects sometimes need a minute for permissions to apply. Wait 2 minutes and rerun step 5. If it repeats, run the commands under **Build permissions** below, then rerun step 5. |
| Nanit login says wrong password, or `Login failed` | Rerun step 5, or `bash nanit_cloud/relogin.sh`, and retype. Check the password in the Nanit app first. |
| Nanit code never arrives | Wait a minute and run `bash nanit_cloud/relogin.sh` to try again. Too many tries can lock it for a while. |
| Refresh page: **Not found** | The link is wrong or old. Copy it again from step 5's output, or get it with the "new refresh link" commands above. |
| Refresh page or Status: **HTTP 403 … caller does not have permission** (Sheets) | The Sheet isn't shared with the robot as **Editor**. Redo step 6. |
| Refresh page or Status: **HTTP 404 … Requested entity was not found** (Sheets) | The SHEET_ID is wrong. Rerun step 5 with the right one. |
| Refresh page or Status: **Nanit login expired** | See "When the Nanit login expires" above. |
| Refresh page: **Network error after 4 tries** or a Nanit timeout | Nanit's servers were slow. Try again in a few minutes. The schedule will also try again on its own. |
| The page spins for more than 5 minutes, or shows a 504 error | Look at the logs (command under "See what it did") and paste the last lines here. |
| Times show as decimals like 0.27 | Select the column, then **Format › Number › Time**. |
| Anything mentions **Advanced Protection** or "app blocked" | Stop. Nothing here should trigger it, so describe exactly where it appeared. |

**Build permissions** (only if the build keeps failing with permission errors):

```
PN=$(gcloud projects describe $(gcloud config get-value project) --format='value(projectNumber)')
for r in roles/run.builder roles/storage.objectViewer roles/artifactregistry.writer roles/logging.logWriter; do gcloud projects add-iam-policy-binding $(gcloud config get-value project) --member="serviceAccount:$PN-compute@developer.gserviceaccount.com" --role=$r --condition=None --quiet >/dev/null; done
echo done
```
