/** @OnlyCurrentDoc */
// ↑ скрипт получает доступ только к этой таблице, а не ко всем таблицам аккаунта.

/**
 * Скрипт Google-таблицы для бота «Семейный бюджет».
 * Вставляется в таблицу: Расширения → Apps Script. Публикуется как веб-приложение.
 * Бот шлёт сюда POST-запросы: добавить, удалить, исправить, прочитать операции.
 */

const OPS = 'Операции';
const SUMMARY = 'Сводка';
const HEADERS = ['ID', 'Дата', 'Месяц', 'Кто', 'Тип', 'Сумма', 'Валюта', 'Категория',
                 'Комментарий', 'Что сказали', 'Добавлено'];
const COL = {id: 1, date: 2, month: 3, who: 4, type: 5, amount: 6, currency: 7,
             category: 8, comment: 9, text: 10, added: 11};

function doPost(e) {
  let req;
  try {
    req = JSON.parse(e.postData.contents);
  } catch (err) {
    return json_({ok: false, error: 'bad json'});
  }
  const props = PropertiesService.getScriptProperties();
  const saved = props.getProperty('SECRET');

  // Запросы из мини-приложения в Telegram: вместо секрета — личный токен, подписанный ботом.
  if (req.token !== undefined) {
    if (!verifyToken_(req.token, saved)) return json_({ok: false, error: 'auth'});
    const lock = LockService.getScriptLock();
    lock.waitLock(30000);
    try {
      const sh = setup_();
      switch (req.action) {
        case 'list': return json_(list_(sh, req.from, req.to));
        case 'delete': return json_(delete_(sh, [String(req.id)]));
        case 'update': {
          const f = req.fields || {};
          const fields = {};
          if (typeof f.category === 'string' && f.category.length <= 40) fields.category = f.category;
          if (f.type === 'Расход' || f.type === 'Доход') fields.type = f.type;
          return json_(update_(sh, String(req.id), fields));
        }
        default: return json_({ok: false, error: 'unknown action'});
      }
    } catch (err) {
      return json_({ok: false, error: String(err)});
    } finally {
      lock.releaseLock();
    }
  }

  // Запросы бота. При первом запросе запоминаем секрет бота, дальше пускаем только с ним.
  if (!req.secret || String(req.secret).length < 16) return json_({ok: false, error: 'no secret'});
  if (!saved) props.setProperty('SECRET', String(req.secret));
  else if (saved !== String(req.secret)) return json_({ok: false, error: 'forbidden: wrong secret'});

  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    const sh = setup_();
    switch (req.action) {
      case 'info': return json_(info_());
      case 'append': return json_(append_(sh, req.rows || []));
      case 'delete': return json_(delete_(sh, req.ids || []));
      case 'update': return json_(update_(sh, req.id, req.fields || {}));
      case 'list': return json_(list_(sh, req.from, req.to));
      default: return json_({ok: false, error: 'unknown action'});
    }
  } catch (err) {
    return json_({ok: false, error: String(err)});
  } finally {
    lock.releaseLock();
  }
}

// Открыть ссылку веб-приложения в браузере — увидишь, что скрипт живой.
function doGet() {
  return json_({ok: true, message: 'Скрипт таблицы работает. Ссылку вставь в установщик бота.'});
}

/** Токен вида «uid.срок.подпись», подпись = HMAC-SHA256(секрет бота, «uid.срок»). */
function verifyToken_(token, secret) {
  if (!secret || typeof token !== 'string') return false;
  const p = token.split('.');
  if (p.length !== 3 || !/^\d+$/.test(p[0]) || !/^\d+$/.test(p[1])) return false;
  if (Number(p[1]) * 1000 < Date.now()) return false;
  const raw = Utilities.computeHmacSha256Signature(p[0] + '.' + p[1], secret);
  const hex = raw.map(b => ('0' + (b & 0xff).toString(16)).slice(-2)).join('');
  return hex === p[2];
}

function info_() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  return {ok: true, url: ss.getUrl(), name: ss.getName()};
}

function append_(sh, rows) {
  if (!rows.length) return {ok: true, added: 0};
  const values = rows.map(r => [
    r.id, r.date, r.month, r.who, r.type, Number(r.amount), r.currency,
    r.category, safe_(r.comment), safe_(r.text), r.added,
  ]);
  const start = sh.getLastRow() + 1;
  const range = sh.getRange(start, 1, values.length, HEADERS.length);
  // Текстовые колонки — как текст, чтобы «2026-12» не превратилось в дату.
  [COL.id, COL.month, COL.who, COL.type, COL.currency, COL.category, COL.comment, COL.text, COL.added]
    .forEach(c => sh.getRange(start, c, values.length, 1).setNumberFormat('@'));
  range.setValues(values);
  sh.getRange(start, COL.date, values.length, 1).setNumberFormat('dd.mm.yyyy');
  sh.getRange(start, COL.amount, values.length, 1).setNumberFormat('#,##0.##');
  return {ok: true, added: values.length};
}

function findRows_(sh, ids) {
  const last = sh.getLastRow();
  if (last < 2) return [];
  const col = sh.getRange(2, COL.id, last - 1, 1).getValues();
  const want = new Set(ids.map(String));
  const found = [];
  col.forEach((v, i) => { if (want.has(String(v[0]))) found.push(i + 2); });
  return found;
}

function delete_(sh, ids) {
  const rows = findRows_(sh, ids).sort((a, b) => b - a);
  rows.forEach(r => sh.deleteRow(r));
  return {ok: true, deleted: rows.length};
}

function update_(sh, id, fields) {
  const rows = findRows_(sh, [id]);
  if (!rows.length) return {ok: false, error: 'запись не найдена в таблице'};
  const r = rows[0];
  if (fields.category) sh.getRange(r, COL.category).setValue(fields.category);
  if (fields.type) sh.getRange(r, COL.type).setValue(fields.type);
  return {ok: true};
}

function list_(sh, from, to) {
  const last = sh.getLastRow();
  if (last < 2) return {ok: true, rows: []};
  const tz = SpreadsheetApp.getActiveSpreadsheet().getSpreadsheetTimeZone();
  const values = sh.getRange(2, 1, last - 1, HEADERS.length).getValues();
  const rows = [];
  values.forEach(v => {
    const d = toIso_(v[COL.date - 1], tz);
    if (!d || (from && d < from) || (to && d >= to)) return;
    rows.push({
      id: String(v[COL.id - 1]), date: d, who: String(v[COL.who - 1]), type: String(v[COL.type - 1]),
      amount: Number(v[COL.amount - 1]) || 0, currency: String(v[COL.currency - 1]),
      category: String(v[COL.category - 1]), comment: String(v[COL.comment - 1]),
    });
  });
  return {ok: true, rows: rows};
}

function toIso_(v, tz) {
  if (v instanceof Date) return Utilities.formatDate(v, tz, 'yyyy-MM-dd');
  const s = String(v).trim();
  let m = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (m) return m[1] + '-' + m[2] + '-' + m[3];
  m = s.match(/^(\d{1,2})\.(\d{1,2})\.(\d{4})$/);
  if (m) return m[3] + '-' + ('0' + m[2]).slice(-2) + '-' + ('0' + m[1]).slice(-2);
  return '';
}

function safe_(s) {
  s = s == null ? '' : String(s);
  return /^[=+\-@]/.test(s) ? "'" + s : s;
}

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

/** Создаёт листы «Операции» и «Сводка», если их ещё нет. */
function setup_() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let sh = ss.getSheetByName(OPS);
  if (!sh) {
    const first = ss.getSheets()[0];
    const fresh = first.getLastRow() === 0 && first.getName().match(/^(Sheet|Лист)\s*1$/);
    sh = fresh ? first.setName(OPS) : ss.insertSheet(OPS, 0);
    sh.getRange(1, 1, 1, HEADERS.length).setValues([HEADERS])
      .setFontWeight('bold').setBackground('#e8f0fe');
    sh.setFrozenRows(1);
    sh.hideColumns(COL.id);
    sh.hideColumns(COL.month);
    sh.setColumnWidth(COL.comment, 220);
    sh.setColumnWidth(COL.text, 320);
  }
  if (!ss.getSheetByName(SUMMARY)) buildSummary_(ss);
  return sh;
}

function buildSummary_(ss) {
  const s = ss.insertSheet(SUMMARY, 1);
  const src = "'" + OPS + "'!A2:K";
  s.getRange('A1').setValue('Итоги по месяцам').setFontWeight('bold');
  s.getRange('A2').setFormula(
    '=IFERROR(QUERY(' + src + ', "select C, G, sum(F) where C <> \'\' group by C, G pivot E ' +
    'order by C desc label C \'Месяц\', G \'Валюта\'", 0), "Пока нет записей")');
  s.getRange('F1').setValue('Расходы по категориям').setFontWeight('bold');
  s.getRange('F2').setFormula(
    '=IFERROR(QUERY(' + src + ', "select C, H, G, sum(F) where E = \'Расход\' group by C, H, G ' +
    'order by C desc, sum(F) desc label C \'Месяц\', H \'Категория\', G \'Валюта\', sum(F) \'Сумма\'", 0), ' +
    '"Пока нет расходов")');
  s.getRange('K1').setValue('Кто сколько потратил').setFontWeight('bold');
  s.getRange('K2').setFormula(
    '=IFERROR(QUERY(' + src + ', "select C, D, G, sum(F) where E = \'Расход\' group by C, D, G ' +
    'order by C desc label C \'Месяц\', D \'Кто\', G \'Валюта\', sum(F) \'Сумма\'", 0), ' +
    '"Пока нет расходов")');
  s.setFrozenRows(1);
}

/** Запусти вручную один раз (кнопка ▶ «Выполнить»), чтобы создать листы и выдать доступ. */
function setup() {
  setup_();
}
