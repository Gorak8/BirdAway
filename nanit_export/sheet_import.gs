/**
 * Google Apps Script for the daily-totals Google Sheet.
 *
 * Copies <baby>_daily.csv from your Drive folder into the Sheet's first tab,
 * replacing what is there. nanit_daily.sh puts a fresh CSV in that folder
 * each morning; this script runs a little later.
 *
 * Set up once:
 *   1. Open the Sheet, then Extensions > Apps Script.
 *   2. Replace everything in Code.gs with this file and click Save.
 *   3. Pick installDailyTrigger in the function menu and click Run. Allow access when asked.
 *      This runs one import now and schedules one every day around 7:45.
 */

// Change these two to match your Drive folder and baby (the CSV is <baby>_daily.csv).
const FOLDER_NAME = 'Nanit';
const CSV_NAME = 'baby_daily.csv';

function importNanitDaily() {
  const folders = DriveApp.getFoldersByName(FOLDER_NAME);
  if (!folders.hasNext()) throw new Error('Drive folder not found: ' + FOLDER_NAME);
  const files = folders.next().getFilesByName(CSV_NAME);
  if (!files.hasNext()) throw new Error('File not found in ' + FOLDER_NAME + ': ' + CSV_NAME);
  const rows = Utilities.parseCsv(files.next().getBlob().getDataAsString()).map(row =>
    row.map(v => {
      if (v === 'True' || v === 'False') return v === 'True';
      if (/^-?\d+(\.\d+)?$/.test(v)) return Number(v);
      return v;
    })
  );
  if (rows.length < 2) throw new Error(CSV_NAME + ' has no data rows');
  const sheet = SpreadsheetApp.getActive().getSheets()[0];
  sheet.clearContents();
  sheet.getRange(1, 1, rows.length, rows[0].length).setValues(rows);
  sheet.setFrozenRows(1);
}

function installDailyTrigger() {
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'importNanitDaily')
    .forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('importNanitDaily').timeBased().everyDays(1).atHour(7).nearMinute(45).create();
  importNanitDaily();
}
