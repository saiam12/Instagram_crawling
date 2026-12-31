// Google Apps Script V8. 모든 클라이언트는 이 배포 한 곳만 사용해야 한다.
// API 키는 동기화 요청에서만 받아 스크립트 속성에 저장한다. 시트 셀에는 기록하지 않는다.
const SHEET_ID = '1g9sq7tuoiz-WE1OZNbN48M_KA0FY7MXgssE1_ev_-O8';
const FIRST_ROW = 6;
const LOG_WIDTH = 14;
const REQUEST_HEADERS = ['요청 ID', '사용자', '키 별칭', '모델', '집계일(KST)', '요청 시각(KST)', '완료/갱신 시각(KST)', '처리 상태', '입력 토큰', '출력 토큰', '총 토큰', '오류 코드', '제한 종류', '후보 선택 전 잔여량'];
const BUSY = new Set(['후보 예약', '사용중']);
const COUNTED = new Set(['사용중', '성공', '실패', '결과 미확인']);
const RESERVATION_LEASE_MS = 10 * 60 * 1000;
const POOL_MODELS = new Set(['gemini-3.5-flash-lite', 'gemini-3.6-flash', 'gemini-3.8-flash', 'antigravity-preview-09-2026', 'gemini-embedding-2']);
const POOL_DAILY_LIMITS = {'gemini-3.5-flash-lite': 500, 'gemini-3.6-flash': 20, 'gemini-3.8-flash': 20, 'gemini-embedding-2': 1000, 'antigravity-preview-09-2026': 100};
const DISABLED_MODELS = new Set(['gemini-3.5-flash', 'gemini-3.7-flash']);
const SETTINGS_HEADERS = ['키 별칭', '담당자', '모델', 'RPM 한도', 'RPD 한도',
  '사용 여부', '비고', '초기 집계일', '초기 사용량'];

function dayAt(now) {
  return Utilities.formatDate(new Date(now), 'America/Los_Angeles', 'yyyy-MM-dd');
}
function sheetDayValue(value) {
  return value instanceof Date ? Utilities.formatDate(value, 'Asia/Seoul', 'yyyy-MM-dd') : String(value || '');
}
function timeAt(now) {
  return Utilities.formatDate(new Date(now), 'Asia/Seoul', 'HH:mm:ss');
}
function timestampMillis(value) {
  return value instanceof Date ? value.getTime() : (Date.parse(value) || 0);
}
function formatRequestTimes(book, sheet) {
  book.setSpreadsheetTimeZone('Asia/Seoul');
  const count = sheet.getLastRow() - FIRST_ROW + 1;
  if (count > 0) {
    const range = sheet.getRange(FIRST_ROW, 6, count, 2);
    const values = range.getValues().map(row => row.map(value =>
      typeof value === 'string' && /^\d{4}-\d{2}-\d{2}T/.test(value) && Number.isFinite(Date.parse(value))
        ? new Date(value) : value));
    range.setValues(values);
  }
  sheet.getRange('F6:G').setNumberFormat('HH:mm:ss');
  sheet.getRange('F5:G5').setValues([['요청 시각(KST)', '완료/갱신 시각(KST)']]);
}
function retryNote(existing, retryAt) {
  const text = String(existing || '').split('\n').filter(line => !line.startsWith('KEY_POOL_RETRY_AT:')).join('\n');
  return text + (retryAt ? (text ? '\n' : '') + 'KEY_POOL_RETRY_AT:' + retryAt : '');
}
function migrateRequestSchema(sheet) {
  const readHeaders = () => sheet.getRange(5, 1, 1, Math.min(17, sheet.getMaxColumns())).getDisplayValues()[0];
  let currentHeaders = readHeaders();
  const find = prefix => currentHeaders.findIndex(value => String(value).startsWith(prefix)) + 1;
  if (find('모델') !== 4 && find('프로젝트 별칭') === 0) throw new Error('요청 기록 열 구성을 확인하세요.');
  let changed = false;
  const projectColumn = find('프로젝트 별칭');
  if (projectColumn) { sheet.deleteColumn(projectColumn); currentHeaders = readHeaders(); changed = true; }
  const dayColumn = find('집계일');
  if (!dayColumn) throw new Error('집계일 열이 없습니다.');
  if (dayColumn !== 5) { sheet.moveColumns(sheet.getRange(1, dayColumn, sheet.getMaxRows(), 1), 5); currentHeaders = readHeaders(); changed = true; }
  const retryColumn = find('재시도 가능');
  if (retryColumn) {
    const count = sheet.getLastRow() - FIRST_ROW + 1;
    if (count > 0) {
      const deadlines = sheet.getRange(FIRST_ROW, retryColumn, count, 1).getValues();
      const limitRange = sheet.getRange(FIRST_ROW, find('제한 종류'), count, 1);
      limitRange.setNotes(limitRange.getNotes().map((row, i) => [retryNote(row[0], deadlines[i][0])]));
    }
    sheet.deleteColumn(retryColumn); currentHeaders = readHeaders(); changed = true;
  }
  const countColumn = find('후보 선택 전 요청 수');
  if (countColumn) { sheet.deleteColumn(countColumn); changed = true; }
  if (changed) {
    sheet.getRange(5, 1, 1, LOG_WIDTH).setValues([REQUEST_HEADERS]);
    sheet.getRange('E6:E').setNumberFormat('yyyy-mm-dd');
    SpreadsheetApp.flush();
  }
  return changed;
}
function groupKey(project, model) { return JSON.stringify([project, model]); }
function clean(value) {
  const s = String(value == null ? '' : value);
  if (s.length > 200 || /^[=+@\-]/.test(s)) throw new Error('별칭/사용자 값이 올바르지 않습니다.');
  return s;
}
function readRows(sheet, width) {
  const count = sheet.getLastRow() - FIRST_ROW + 1;
  if (count <= 0) return [];
  const range = sheet.getRange(FIRST_ROW, 1, count, width);
  const rows = range.getValues();
  if (width === LOG_WIDTH) {
    const displayed = range.getDisplayValues(), notes = range.getNotes();
    rows.forEach((row, i) => {
      if (row[4] instanceof Date) row[4] = displayed[i][4];
      row.retryAt = (notes[i][12].match(/KEY_POOL_RETRY_AT:([^\n]+)/) || [])[1] || '';
    });
  }
  return rows;
}
function migrateSettingsSchema(sheet) {
  const headers = sheet.getRange(5, 1, 1, 10).getDisplayValues()[0];
  const migrated = headers[0] === '프로젝트 별칭' && headers[1] === '키 별칭';
  if (!migrated && SETTINGS_HEADERS.every((header, index) => headers[index] === header)) {
    return false;
  }
  if (migrated) {
    const count = sheet.getLastRow() - FIRST_ROW + 1;
    if (count > 0) {
      const labels = sheet.getRange(FIRST_ROW, 2, count, 1).getValues();
      sheet.getRange(FIRST_ROW, 1, count, 1).setValues(labels);
    }
    sheet.deleteColumn(2);
  }
  sheet.getRange(5, 1, 1, SETTINGS_HEADERS.length).setValues([SETTINGS_HEADERS]);
  SpreadsheetApp.flush();
  return migrated;
}
function settingsFrom(rows) {
  const config = [], seen = new Set();
  rows.forEach(r => {
    if (!r.slice(0, 7).some(v => v !== '')) return;
    if (r[5] !== '사용') return;
    const [label, , model, rpm, rpd] = r, project = label;
    if (DISABLED_MODELS.has(model)) return;
    if (!POOL_MODELS.has(model)) throw new Error('3.5 Flash Lite, 3.6/3.8 Flash, Antigravity 가이드 및 Embedding 2만 사용 가능합니다.');
    if (![label, model].every(v => typeof v === 'string' && v.trim()) ||
        !Number.isInteger(rpm) || rpm < 0 || !Number.isInteger(rpd) || rpd < 0)
      throw new Error('사용 설정 행에는 별칭/모델과 정수 RPM/RPD를 입력하세요.');
    [label, model].forEach(clean);
    const pair = groupKey(label, model);
    if (seen.has(pair)) throw new Error('키 별칭 + 모델 설정이 중복되었습니다.');
    seen.add(pair);
    const baselineDay = r[7] instanceof Date ? sheetDayValue(r[7]) : (r[7] || '');
    const baseline = r[8] === '' || r[8] == null ? 0 : r[8];
    if (!Number.isInteger(baseline) || baseline < 0 || (baseline > 0 && !/^\d{4}-\d{2}-\d{2}$/.test(baselineDay)))
      throw new Error('초기 사용량은 0 이상 정수, 초기 집계일은 YYYY-MM-DD로 입력하세요.');
    const c = {project, key_label: label, model, rpm, rpd, baseline, baselineDay};
    config.push(c);
  });
  return config;
}
function statsFor(c, logs, now) {
  const day = dayAt(now);
  const rows = logs.filter(r => r[2] === c.project && r[3] === c.model);
  const active = rows.filter(r => BUSY.has(r[7]) &&
    (timestampMillis(r[6]) || timestampMillis(r[5])) > now - RESERVATION_LEASE_MS);
  // Sheets가 YYYY-MM-DD 문자열을 Date로 자동 변환해도 기록된 날짜 문자열 그대로 비교한다.
  const today = rows.filter(r => sheetDayValue(r[4]) === day);
  return {
    count: today.filter(r => COUNTED.has(r[7])).length + (c.baselineDay === day ? c.baseline : 0),
    // 날짜가 바뀌어도 실제 진행 중인 분석은 계속 사용중이다.
    busy: active.length > 0,
    users: [...new Set(active.map(r => String(r[1] || '')).filter(Boolean))],
    daily: today.some(r => r[12] === '일일'),
    retry: Math.max(0, ...rows.map(r => timestampMillis(r.retryAt))),
    lastUsed: Math.max(0, ...rows.filter(r => COUNTED.has(r[7])).map(r => timestampMillis(r[5]))),
    rpm: rows.filter(r => COUNTED.has(r[7]) && timestampMillis(r[5]) > now - 60000).length,
  };
}
function sampleCandidates(config, logs, offered, now, random) {
  const allowed = new Set(offered.map(c => groupKey(c.key_label, c.model)));
  const unique = new Map();
  config.forEach(c => {
    if (!allowed.has(groupKey(c.key_label, c.model))) return;
    const s = statsFor(c, logs, now);
    if (!s.busy && !s.daily && s.count < c.rpd && s.rpm < c.rpm && s.retry <= now)
      if (!unique.has(groupKey(c.project, c.model))) unique.set(groupKey(c.project, c.model),
        {...c, day_count: s.count, remaining: c.rpd - s.count});
  });
  const list = [...unique.values()], sample = [];
  while (list.length && sample.length < 2) sample.push(list.splice(Math.floor(random() * list.length), 1)[0]);
  return sample;
}
function selectRows(rows) {
  // 잔여량이 많은 후보를 고르고, 동률이면 높은 Flash 모델을 쓴다.
  const modelVersion = row => Number(String(row[3]).match(/^gemini-(\d+(?:\.\d+)?)-flash$/)?.[1] || 0);
  const remaining = row => Number(row[13]);
  const winner = rows.reduce((a, b) => remaining(a) > remaining(b) ||
    (remaining(a) === remaining(b) && modelVersion(a) >= modelVersion(b)) ? a : b);
  rows.forEach(r => { r[7] = r === winner ? '사용중' : '선택 해제'; });
  return winner;
}
function replyFrom(rows) {
  const winner = rows.find(r => r[7] === '사용중');
  if (!winner) throw new Error('이미 종료된 예약입니다. 새 요청 ID가 필요합니다.');
  return {
    ok: true,
    selected: {request_id: winner[0], key_label: winner[2], model: winner[3], project: winner[2]},
    sampled: rows.map(r => ({key_label: r[2], model: r[3], remaining: r[13]})),
  };
}
function acquire(sheet, config, logs, body, now) {
  if (!/^[a-f0-9-]{36}$/.test(body.request_id || '') || !Array.isArray(body.candidates))
    throw new Error('예약 요청 형식이 올바르지 않습니다.');
  const prior = logs.filter(r => String(r[0]).startsWith(body.request_id + ':'));
  if (prior.length) {
    if (prior.some(r => r[1] !== body.user)) throw new Error('예약 소유자가 다릅니다.');
    if (prior.every(r => r[7] === '후보 예약')) {
      selectRows(prior);
      // 1차 기록 직후 응답 유실도 같은 요청 ID로 복구한다.
      sheet.getRange(FIRST_ROW + logs.indexOf(prior[0]), 1, prior.length, LOG_WIDTH).setValues(prior);
      SpreadsheetApp.flush();
    }
    return replyFrom(prior);
  }
  const sample = sampleCandidates(config, logs, body.candidates, now, Math.random);
  if (!sample.length) {
    const allowed = new Set(body.candidates.map(c => groupKey(c.key_label, c.model)));
    const relevant = config.filter(c => allowed.has(groupKey(c.key_label, c.model)));
    const terminal = !relevant.some(c => {
      const s = statsFor(c, logs, now);
      return !s.daily && s.count < c.rpd && c.rpm > 0;
    });
    return {ok: true, selected: null, terminal,
      reason: '사용 가능한 조합 없음: 별칭/모델 설정, 일일 한도, 사용중 예약 및 대기 시간을 확인하세요.'};
  }
  const requestedAt = new Date(now);
  const rows = sample.map((c, i) => [body.request_id + ':' + i, clean(body.user),
    c.key_label, c.model, dayAt(now), requestedAt, requestedAt, '후보 예약', '', '', '', '', '', c.remaining]);
  const range = sheet.getRange(FIRST_ROW + logs.length, 1, rows.length, LOG_WIDTH);
  range.setValues(rows); // 두 후보를 한 번의 쓰기로 함께 예약
  SpreadsheetApp.flush();
  selectRows(rows);
  range.setValues(rows); // 미선택 후보 즉시 해제, 선택 후보만 사용중
  SpreadsheetApp.flush();
  if (logs !== sheet.rows) logs.push(...rows);
  return replyFrom(rows);
}
function finish(sheet, logs, body, now) {
  const index = logs.findIndex(r => r[0] === body.request_id && r[1] === body.user);
  if (index < 0) throw new Error('요청 ID 또는 예약 소유자를 확인하세요.');
  const row = logs[index];
  if (['성공', '실패', '결과 미확인'].includes(row[7])) return {ok: true};
  if (row[7] !== '사용중') throw new Error('선택된 예약만 종료할 수 있습니다.');
  if (!['성공', '실패', '결과 미확인'].includes(body.status)) throw new Error('처리 상태가 올바르지 않습니다.');
  row[7] = body.status; row[6] = new Date(now);
  ['input_tokens', 'output_tokens', 'total_tokens'].forEach((name, i) => {
    const n = body[name];
    if (n != null && (!Number.isInteger(n) || n < 0)) throw new Error('토큰 수가 올바르지 않습니다.');
    row[8 + i] = n == null ? '' : n;
  });
  row[11] = Number.isInteger(body.error_code) ? body.error_code : '';
  row[12] = ['일일', '일시'].includes(body.limit) ? body.limit : '없음';
  row.retryAt = row[12] === '일시' ? new Date(now + Math.max(1, Math.min(86400, Number(body.retry_seconds) || 300)) * 1000).toISOString() : '';
  sheet.getRange(FIRST_ROW + index, 1, 1, LOG_WIDTH).setValues([row]);
  sheet.getRange(FIRST_ROW + index, 13).setNote(retryNote(sheet.getRange(FIRST_ROW + index, 13).getNote(), row.retryAt));
  SpreadsheetApp.flush();
  return {ok: true};
}
function heartbeat(sheet, logs, body, now) {
  const index = logs.findIndex(r => r[0] === body.request_id && r[1] === body.user);
  if (index < 0) throw new Error('heartbeat 요청 ID 또는 예약 소유자를 확인하세요.');
  const row = logs[index];
  if (!BUSY.has(row[7])) return {ok: true};
  row[6] = new Date(now);
  sheet.getRange(FIRST_ROW + index, 1, 1, LOG_WIDTH).setValues([row]);
  SpreadsheetApp.flush();
  return {ok: true};
}
function mergeSharedKeys(stored, submitted, user, now) {
  if (!Array.isArray(stored) || !Array.isArray(submitted)) throw new Error('공유 키 목록 형식이 올바르지 않습니다.');
  const byLabel = new Map();
  stored.forEach(item => {
    if (!item || typeof item.key_label !== 'string' || typeof item.api_key !== 'string' ||
        typeof item.owner !== 'string') throw new Error('저장된 공유 키 형식이 올바르지 않습니다.');
    byLabel.set(item.key_label, item);
  });
  const storedLabels = new Set(stored.map(item => item.key_label));
  const submittedByLabel = new Map(submitted.map(item => [item?.key_label, item?.api_key]));
  const hasExplicitOwners = submitted.some(item => item?.owner != null && String(item.owner).trim());
  const owners = new Set(stored.map(item => item.owner));
  let owner_renamed = 0;
  if (!hasExplicitOwners && stored.length && owners.size === 1 && !owners.has(user) &&
      submittedByLabel.size === storedLabels.size &&
      stored.every(item => submittedByLabel.get(item.key_label) === item.api_key)) {
    byLabel.forEach(item => { item.owner = user; });
    owner_renamed = stored.length;
  }
  let vault_added = 0, vault_updated = 0;
  submitted.forEach(item => {
    const label = clean(item?.key_label), key = String(item?.api_key || '');
    const owner = clean(item?.owner || user).trim();
    if (!label || !key || key.length > 500 || /[{},:\"\r\n]/.test(key))
      throw new Error('동기화할 키 별칭 또는 API 키 형식이 올바르지 않습니다.');
    if (!owner || /[{},:\r\n]/.test(owner)) throw new Error('키 담당자 값이 올바르지 않습니다.');
    const current = byLabel.get(label);
    if (!current) {
      byLabel.set(label, {key_label: label, api_key: key, owner,
        updated_at: new Date(now).toISOString()});
      vault_added++;
    } else {
      const next = {...current};
      let changed = false;
      if (current.owner === user && current.api_key !== key) {
        next.api_key = key;
        vault_updated++;
        changed = true;
      }
      if (hasExplicitOwners && current.owner !== owner) {
        next.owner = owner;
        owner_renamed++;
        changed = true;
      }
      if (changed) {
        next.updated_at = new Date(now).toISOString();
        byLabel.set(label, next);
      }
    }
  });
  return {keys: [...byLabel.values()], vault_added, vault_updated, owner_renamed};
}
function arrangePoolRows(rows, modelColumn, labelColumn, width) {
  const group = row => /^gemini-3\.[68]-flash$/.test(row[modelColumn]) ? 0 : row[modelColumn] === 'gemini-3.5-flash-lite' ? 1 : row[modelColumn] === 'antigravity-preview-09-2026' ? 2 : row[modelColumn] === 'gemini-embedding-2' ? 3 : 4;
  const sorted = rows.filter(row => row.some(value => value !== '')).slice().sort((a,b) =>
    group(a)-group(b) || String(a[labelColumn]).localeCompare(String(b[labelColumn]),'en',{numeric:true}) || String(a[modelColumn]).localeCompare(String(b[modelColumn])));
  const result = [];
  sorted.forEach((row,i) => {
    if (i && group(row) !== group(sorted[i-1])) result.push(Array(width).fill(''));
    result.push(row);
  });
  return result;
}
function syncSettings(sheet, rows, sharedKeys) {
  const previousHeight = rows.length;
  rows = rows.filter(row => row.some(value => value !== ''));
  const owners = new Map(sharedKeys.map(item => [item.key_label, item.owner]));
  const labels = [...owners.keys()], wanted = new Set(labels), supported = [...POOL_MODELS];
  const migrating = new Set(rows.filter(row => DISABLED_MODELS.has(row[2]) && row[5] === '사용').map(row => row[0]));
  const aliases = new Map();
  rows.forEach(row => {
    const label = String(row[0] || '');
    if (!label) return;
    if (!aliases.has(label)) aliases.set(label, []);
    aliases.get(label).push(row);
  });
  let added = 0, updated = 0, enabled = 0, stopped = 0;
  rows.forEach(row => {
    const label = String(row[0] || ''), isWanted = wanted.has(label);
    if (isWanted) {
      let changed = false;
      if (row[1] !== owners.get(label)) { row[1] = owners.get(label); changed = true; }
      if (Object.hasOwn(POOL_DAILY_LIMITS, row[2]) && row[4] !== POOL_DAILY_LIMITS[row[2]]) { row[4] = POOL_DAILY_LIMITS[row[2]]; changed = true; }
      if (changed) updated++;
    }
    if (!isWanted) return;
    const shouldUse = POOL_MODELS.has(String(row[2] || ''));
    // Reenable legacy 3.8 rows only while retiring this alias's old active models.
    const next = shouldUse && (row[5] !== '중지' || (row[2] === 'gemini-3.8-flash' && migrating.has(label))) ? '사용' : '중지';
    if (row[5] !== next) {
      row[5] = next;
      shouldUse ? enabled++ : stopped++;
    }
  });
  labels.forEach(label => {
    const existing = aliases.get(label) || [];
    supported.forEach(model => {
      if (existing.some(row => row[2] === model)) return;
      const group = rows.find(row => row[0] === label && row[2] === model);
      rows.push([label, owners.get(label), model,
        Number.isInteger(group?.[3]) ? group[3] : 5,
        POOL_DAILY_LIMITS[model],
        '사용', '명령어 자동 동기화', group?.[7] || '', group?.[8] || '']);
      added++;
    });
  });
  const arranged = arrangePoolRows(rows,2,0,9), height = Math.max(previousHeight,arranged.length);
  if (height) sheet.getRange(FIRST_ROW, 1, height, 9).setValues(Array.from({length:height},(_,i)=>arranged[i] || Array(9).fill('')));
  SpreadsheetApp.flush();
  return {ok: true, added, updated, enabled, stopped};
}
function refreshOverview(book, config, logs, now) {
  const sheet = book.getSheetByName('사용 현황');
  if (!sheet) return;
  const groups = [...new Map(config.map(c => [groupKey(c.project, c.model), c])).values()];
  const rows = groups.map(c => {
    const s = statsFor(c, logs, now);
    const status = s.busy ? '사용중' : s.daily || s.count >= c.rpd ? '일일 소진' :
      s.retry > now || s.rpm >= c.rpm ? '일시 대기' : '사용 가능';
    return [dayAt(now), c.project, c.model, s.count, s.busy ? 1 : 0,
      s.daily ? 0 : Math.max(0, c.rpd - s.count), status,
      s.lastUsed ? timeAt(s.lastUsed) : '', timeAt(now), s.users.join(', ')];
  });
  sheet.getRange('A2').setValue('공용 기록 집계 — 요청 수는 예약 시 보수적으로 차감합니다. 외부 사용량은 미반영입니다.');
  sheet.getRange('A5').setValue('집계일(KST)');
  sheet.getRange('B5').setValue('키 별칭');
  sheet.getRange('H5').setValue('마지막 사용 시각(KST)');
  sheet.getRange('I5').setValue('마지막 갱신(KST)');
  sheet.getRange('J5').setValue('사용 중 사용자');
  const arranged = arrangePoolRows(rows,2,1,10);
  const height = Math.max(arranged.length, sheet.getLastRow() - FIRST_ROW + 1);
  if (height > 0) sheet.getRange(FIRST_ROW, 1, height, 10).setValues(
    Array.from({length: height}, (_, i) => arranged[i] || Array(10).fill('')));
  return rows;
}
function doPost(e) {
  let lock;
  let result;
  try {
    const body = JSON.parse(e.postData.contents);
    const properties = PropertiesService.getScriptProperties();
    const token = properties.getProperty('POOL_TOKEN');
    if (!token || token.length < 32 || body.token !== token) throw new Error('인증 실패');
    if (!body.user || typeof body.user !== 'string') throw new Error('사용자 별칭이 필요합니다.');
    clean(body.user);
    if (!['acquire', 'finish', 'heartbeat', 'status', 'sync'].includes(body.action)) throw new Error('지원하지 않는 요청');
    lock = LockService.getScriptLock();
    lock.waitLock(10000);
    const book = SpreadsheetApp.openById(SHEET_ID);
    const settings = book.getSheetByName('프로젝트 설정'), log = book.getSheetByName('요청 기록');
    if (!settings || !log) throw new Error('설정/요청 기록 탭을 확인하세요.');
    migrateSettingsSchema(settings);
    migrateRequestSchema(log);
    const logs = readRows(log, LOG_WIDTH), now = Date.now();
    let cachedConfig = null;
    // 설정 오류가 생겨도 이미 진행 중인 예약은 해제할 수 있어야 한다.
    if (body.action === 'finish') result = finish(log, logs, body, now);
    else if (body.action === 'heartbeat') result = heartbeat(log, logs, body, now);
    else if (body.action === 'sync') {
      let stored;
      try { stored = JSON.parse(properties.getProperty('GEMINI_SHARED_KEYS') || '[]'); }
      catch (_) { throw new Error('저장된 공유 키 JSON을 확인하세요.'); }
      const merged = mergeSharedKeys(stored, body.keys, body.user, now);
      properties.setProperty('GEMINI_SHARED_KEYS', JSON.stringify(merged.keys));
      result = syncSettings(settings, readRows(settings, 9), merged.keys);
      result.log_updated = 0;
      formatRequestTimes(book, log);
      result.vault_added = merged.vault_added;
      result.vault_updated = merged.vault_updated;
      result.owner_renamed = merged.owner_renamed;
      result.keys = merged.keys.map(item => ({
        key_label: item.key_label, api_key: item.api_key, owner: item.owner,
      }));
    }
    else {
      cachedConfig = settingsFrom(readRows(settings, 9));
      result = body.action === 'acquire' ? acquire(log, cachedConfig, logs, body, now) : {ok: true};
    }
    // 요청 기록이 원본이다. 현황 갱신 실패가 성공한 예약/종료를 취소하지 않는다. heartbeat는 현황 재집계를 생략한다.
    if (body.action !== 'heartbeat') {
      try {
        const config = cachedConfig || settingsFrom(readRows(settings, 9));
        result.rows = refreshOverview(book, config, logs, now);
      } catch (_) { result.overview_pending = true; }
    }
  } catch (err) {
    result = {ok: false, error: String(err.message)};
  } finally {
    if (lock && lock.hasLock()) lock.releaseLock();
  }
  return ContentService.createTextOutput(JSON.stringify(result)).setMimeType(ContentService.MimeType.JSON);
}

// Explicit maintenance action; never called by the web endpoint or key sync.
function removeRetiredModelRecords() {
  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    const book = SpreadsheetApp.openById(SHEET_ID), report = {};
    const targets = [['프로젝트 설정', 9, 2], ['사용 현황', 10, 2], ['요청 기록', LOG_WIDTH, 3]];
    const plans = targets.map(([name, width, modelColumn]) => {
      const sheet = book.getSheetByName(name), rows = readRows(sheet, width);
      const indices = rows.flatMap((row, i) => DISABLED_MODELS.has(row[modelColumn]) ? [i] : []);
      if (name === '요청 기록' && indices.some(i => BUSY.has(rows[i][7]) &&
          timestampMillis(rows[i][6] || rows[i][5]) > Date.now() - RESERVATION_LEASE_MS))
        throw new Error('종료되지 않은 구형 모델 예약이 있습니다. 실행 종료 후 정리하세요.');
      return {name, sheet, indices};
    });
    for (const {name, sheet, indices} of plans) {
      for (let i = indices.length - 1; i >= 0;) {
        const end = indices[i]; let start = end;
        while (--i >= 0 && indices[i] === start - 1) start--;
        sheet.deleteRows(FIRST_ROW + start, end - start + 1);
      }
      report[name] = indices.length;
    }
    SpreadsheetApp.flush();
    console.log(JSON.stringify(report));
    return report;
  } finally { lock.releaseLock(); }
}

// Node의 모의 시트 테스트에서만 사용. Apps Script에서는 실행되지 않는다.
if (typeof module !== 'undefined') module.exports = {
  dayAt, timeAt, readRows, migrateSettingsSchema, settingsFrom, statsFor, sampleCandidates, selectRows, acquire, finish, heartbeat,
  mergeSharedKeys, syncSettings, refreshOverview, doPost, removeRetiredModelRecords, formatRequestTimes, migrateRequestSchema,
};
