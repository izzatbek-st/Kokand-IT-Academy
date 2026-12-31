// Saytdagi arizalarni shu jadvalga yozadi.
// Sozlash: Project Settings -> Script properties -> SECRET (Render'dagi SHEETS_WEBHOOK_SECRET bilan bir xil).
const HEADERS = ['Sana', 'Ism', 'Telefon', 'Kurs', 'Izoh', 'Holati', 'ID'];

function doPost(e) {
  const lock = LockService.getScriptLock();
  try {
    const data = JSON.parse(e.postData.contents);
    const secret = PropertiesService.getScriptProperties().getProperty('SECRET');
    if (!secret || data.secret !== secret) return reply({ ok: false, error: 'secret' });

    lock.waitLock(8000);
    const book = SpreadsheetApp.getActiveSpreadsheet();
    const sheet = book.getSheetByName('Lidlar') || book.insertSheet('Lidlar');
    if (sheet.getLastRow() === 0) {
      sheet.appendRow(HEADERS);
      sheet.setFrozenRows(1);
    }

    const id = String(data.id || '');
    const repeated = id && sheet.getLastRow() > 1 && sheet
      .getRange(2, HEADERS.length, sheet.getLastRow() - 1, 1)
      .createTextFinder(id).matchEntireCell(true).findNext();
    if (!repeated) {
      sheet.appendRow([
        text(data.submitted_at), text(data.name), text(data.phone),
        text(data.course), text(data.note), 'Yangi', text(id),
      ]);
    }
    return reply({ ok: true });
  } catch (error) {
    return reply({ ok: false, error: String(error) });
  } finally {
    lock.releaseLock();
  }
}

// Boshidagi ' belgisi "+998..." va "=..." ni formula emas, oddiy matn qiladi.
function text(value) {
  return "'" + String(value || '').slice(0, 1000);
}

function reply(body) {
  return ContentService.createTextOutput(JSON.stringify(body)).setMimeType(ContentService.MimeType.JSON);
}
