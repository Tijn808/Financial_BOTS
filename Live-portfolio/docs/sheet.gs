// The live book's Google Sheet. The bot posts its tables here every few minutes; this writes them into tabs.
//
// Setup, once:
//  1. In the Google Sheet: Extensions → Apps Script. Replace everything with this file.
//  2. Change SECRET below to a long random string, and put the same string in the bot's .env as SHEET_SECRET.
//  3. Deploy → New deployment → type "Web app". Execute as: Me. Who has access: Anyone. Deploy, and allow access.
//  4. Copy the web app URL into the bot's .env as SHEET_URL, then restart the bot.
//  5. Share the sheet with the members as Viewer. Format columns however you like: updates keep the formatting.
const SECRET = "change-me";

function doPost(e) {
  const body = JSON.parse(e.postData.contents);
  if (body.secret !== SECRET) return ContentService.createTextOutput("forbidden");
  const book = SpreadsheetApp.getActiveSpreadsheet();
  for (const [name, rows] of Object.entries(body.tables)) {
    const sheet = book.getSheetByName(name) || book.insertSheet(name);
    sheet.clearContents();
    if (rows.length) sheet.getRange(1, 1, rows.length, rows[0].length).setValues(rows);
    sheet.setFrozenRows(1);
  }
  return ContentService.createTextOutput("ok");
}
