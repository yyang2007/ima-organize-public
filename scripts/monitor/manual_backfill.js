#!/usr/bin/env node
/**
 * 手动限速历史回补。
 * 通过本地采集服务的底层接口逐页取元数据、逐篇补正文，带指数退避和断点续跑。
 * 每个账号完成后统一导出、--verify 查重、入库。
 */
const fs = require('fs');
const path = require('path');
const { execFileSync } = require('child_process');

const MONITOR_DIR = __dirname;
const SKILL_DIR = (process.env.USERPROFILE || process.env.HOME) + '/.workbuddy/skills/wechat-article-collector';
const DATA_DIR = process.env.WEREAD_SKILL_DATA_DIR || (process.env.USERPROFILE || process.env.HOME) + '/.wechat-article-collector';
const SERVICE = 'http://127.0.0.1:8765';
const TOKEN = fs.readFileSync(path.join(DATA_DIR, 'local-token'), 'utf8').trim();
const PROGRESS_PATH = path.join(MONITOR_DIR, 'history_reports', 'manual_progress.json');
const SUMMARY_PATH = path.join(MONITOR_DIR, 'history_reports', 'manual_backfill_summary.json');
const STATE_PATH = path.join(MONITOR_DIR, 'state.json');

const TARGETS = ['示例号01', '示例号02', '示例号03', '示例号04', '示例号05'];
const PAGE_DELAY = parseInt(process.env.BACKFILL_PAGE_DELAY_MS || '4500000', 10);
const CONTENT_DELAY = parseInt(process.env.BACKFILL_CONTENT_DELAY_MS || '15000', 10);
const MAX_RATE_RETRIES = parseInt(process.env.BACKFILL_MAX_RATE_RETRIES || '80', 10);
const MAX_CYCLES = parseInt(process.env.BACKFILL_MAX_CYCLES || '2000', 10);

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const now = () => new Date().toISOString();

function loadJson(p, fallback) {
  try { return JSON.parse(fs.readFileSync(p, 'utf8')); } catch (e) { return fallback; }
}

function saveJson(p, value) {
  fs.mkdirSync(path.dirname(p), { recursive: true });
  fs.writeFileSync(p, JSON.stringify(value, null, 2), 'utf8');
}

let progress = loadJson(PROGRESS_PATH, {});
let summary = loadJson(SUMMARY_PATH, { startedAt: now(), accounts: [], finished: false });
let throttle = loadJson(path.join(MONITOR_DIR, 'history_reports', 'manual_throttle.json'),
  { pageDelay: PAGE_DELAY, contentDelay: CONTENT_DELAY, escalations: 0 });

function saveThrottle() { saveJson(path.join(MONITOR_DIR, 'history_reports', 'manual_throttle.json'), throttle); }

function escalateThrottle(action) {
  throttle.escalations = (throttle.escalations || 0) + 1;
  if (action === 'content') {
    throttle.contentDelay = Math.min(60 * 1000, Math.max(throttle.contentDelay || CONTENT_DELAY, CONTENT_DELAY) * 2);
  } else {
    throttle.pageDelay = Math.min(3 * 60 * 60 * 1000, Math.max(throttle.pageDelay || PAGE_DELAY, PAGE_DELAY) * 2);
  }
  saveThrottle();
  log({ action: 'throttle_escalated', target: action, escalations: throttle.escalations,
        pageDelayMinutes: Math.round(throttle.pageDelay / 60000),
        contentDelaySeconds: Math.round(throttle.contentDelay / 1000) });
}

function saveProgress() { saveJson(PROGRESS_PATH, progress); }
function saveSummary() { saveJson(SUMMARY_PATH, summary); }
function log(obj) { console.log(JSON.stringify({ at: now(), ...obj })); }

async function api(apiPath, body, method = 'POST') {
  const options = {
    method,
    headers: { 'X-Collector-Key': TOKEN, 'Content-Type': 'application/json' },
    signal: AbortSignal.timeout(240000)
  };
  if (body !== undefined && method !== 'GET') options.body = JSON.stringify(body);
  const response = await fetch(SERVICE + apiPath, options);
  const text = await response.text();
  let parsed;
  try { parsed = JSON.parse(text); } catch (e) { throw new Error('API 返回非 JSON: ' + text.slice(0, 200)); }
  if (!response.ok) throw new Error(apiPath + ' HTTP ' + response.status + ' ' + text.slice(0, 200));
  if (parsed.code !== undefined && parsed.code !== 0) throw new Error(apiPath + ' code=' + parsed.code + ' ' + (parsed.msg || ''));
  if (parsed.code === undefined && !parsed.status) throw new Error(apiPath + ' 返回缺少 code/status');
  return parsed.data !== undefined ? parsed.data : parsed;
}

function classify(result) {
  const message = String(result && result.message || '');
  const status = String(result && result.status || '');
  if (status === 'rate_limited' || message.includes('频率过高') || message.includes('频控') || message.includes('429')) return 'rate_limited';
  if (status === 'session_expired' || status === 'needs_login' || message.includes('登录超时') || message.includes('-2012') || message.includes('重新扫码')) return 'session_expired';
  if (status === 'article_channel' || message.includes('-2041') || message.includes('安全验证') || message.includes('滑块')) return 'captcha';
  if (status === 'error') return 'error';
  return 'ok';
}

async function callWithBackoff(apiPath, body, target, action, key) {
  let retries = 0;
  while (true) {
    const data = await api(apiPath, body);
    const kind = classify(data);
    if (kind === 'ok' || kind === 'partial') return data;
    retries += 1;
    let waitMs = Math.max(30 * 60 * 1000, Number(data.retry_after_seconds || 0) * 1000);
    const escalations = throttle.escalations || 0;
    waitMs = Math.min(waitMs * Math.pow(1.5, Math.min(escalations + retries - 1, 8)), 2 * 60 * 60 * 1000);
    log({ target, action, key, kind, retries, message: String(data.message || '').slice(0, 200), waitMinutes: Math.round(waitMs / 60000) });
    if (kind === 'rate_limited' || kind === 'captcha') escalateThrottle(action);
    progress[target].lastEvent = { at: now(), action, key, kind, message: String(data.message || '').slice(0, 200) };
    saveProgress();
    if (kind === 'session_expired') {
      progress[target].status = 'needs_login';
      saveProgress();
      const error = new Error('SESSION_EXPIRED');
      error.sessionExpired = true;
      throw error;
    }
    if (retries > MAX_RATE_RETRIES) throw new Error('重试次数超限 ' + action + ' ' + String(data.message || '').slice(0, 200));
    await sleep(waitMs);
  }
}

function parseJsonOutput(text) {
  const trimmed = String(text || '').trim();
  try { return JSON.parse(trimmed); } catch (e) { /* fall through */ }
  const start = trimmed.lastIndexOf('{');
  const end = trimmed.lastIndexOf('}');
  if (start >= 0 && end > start) return JSON.parse(trimmed.slice(start, end + 1));
  throw new Error('命令未返回 JSON');
}

function runImaSync(dir, verify) {
  const args = [path.join(MONITOR_DIR, 'ima_sync.js'), '--dir', dir];
  if (verify) args.push('--verify');
  const out = execFileSync('node', args, { encoding: 'utf8', timeout: 900000, maxBuffer: 30 * 1024 * 1024 });
  return parseJsonOutput(out);
}

function fillAccountSummary(name, data) {
  const index = summary.accounts.findIndex(x => x.name === name);
  const entry = { name, ...data, updatedAt: now() };
  if (index >= 0) summary.accounts[index] = { ...summary.accounts[index], ...entry };
  else summary.accounts.push(entry);
  saveSummary();
}

async function resolveAccount(name) {
  const data = await api('/api/collector/accounts', undefined, 'GET');
  const found = data.list.find(x => x.name === name);
  if (!found) throw new Error('采集器名单缺少 ' + name);
  return found;
}

async function fetchMetadata(name, account) {
  const p = progress[name];
  while (!p.metadataDone) {
    const result = await callWithBackoff('/api/collector/history/page',
      { account_id: account.id, cursor: p.cursor || 0, count: 20 }, name, 'metadata', p.cursor || 0);
    const rows = result.rows || [];
    p.pages = (p.pages || 0) + 1;
    p.metadata = (p.metadata || 0) + rows.length;
    p.new = (p.new || 0) + Number(result.new_count || 0);
    if (result.has_more && Number(result.next_cursor || 0) > Number(p.cursor || 0)) {
      p.cursor = Number(result.next_cursor);
    } else {
      p.metadataDone = true;
      p.cursor = 0;
    }
    p.lastEvent = { at: now(), action: 'metadata', cursor: p.cursor, rows: rows.length, has_more: !!result.has_more };
    saveProgress();
    log({ target: name, action: 'metadata', pages: p.pages, metadata: p.metadata, cursor: p.cursor, done: p.metadataDone });
    if (!p.metadataDone) await sleep(throttle.pageDelay || PAGE_DELAY);
  }
}

async function buildContentQueue(name, account, force = false) {
  const p = progress[name];
  if (!force && p.contentQueue) return;
  const queue = [];
  let offset = 0;
  while (true) {
    const params = new URLSearchParams({ account_id: String(account.id), limit: '100', offset: String(offset), date_from: '', date_to: '' });
    const data = await api('/api/collector/articles?' + params.toString(), undefined, 'GET');
    const rows = data.list || [];
    for (const row of rows) if (!String(row.content || '').trim()) queue.push(row.source_id);
    offset += rows.length;
    if (!rows.length || offset >= Number(data.total || 0)) break;
  }
  progress[name].contentQueue = queue;
  progress[name].contentIndex = 0;
  saveProgress();
  log({ target: name, action: 'content_queue', size: queue.length });
}

async function fetchContent(name) {
  const p = progress[name];
  const queue = p.contentQueue || [];
  while (p.contentIndex < queue.length) {
    const sourceId = queue[p.contentIndex];
    const result = await callWithBackoff('/api/collector/history/content', { source_id: sourceId }, name, 'content', p.contentIndex);
    if (result.status === 'ok') p.contentFilled = (p.contentFilled || 0) + 1;
    else p.partial = (p.partial || 0) + 1;
    p.contentIndex += 1;
    p.lastEvent = { at: now(), action: 'content', index: p.contentIndex, total: queue.length, status: result.status };
    saveProgress();
    if (p.contentIndex % 5 === 0 || p.contentIndex === queue.length) {
      log({ target: name, action: 'content', filled: p.contentFilled, partial: p.partial, index: p.contentIndex, total: queue.length });
    }
    await sleep(throttle.contentDelay || CONTENT_DELAY);
  }
}

async function exportAndImport(name, account) {
  const p = progress[name];
  if (!p.exportDone) {
    const today = new Date().toISOString().slice(0, 10);
    const result = await api('/api/collector/history/export', { account_id: account.id, since: '2013-01-01', until: today });
    p.exportDone = true;
    p.export = { saved: (result.saved || []).length, partial: (result.partial || []).length };
    saveProgress();
    log({ target: name, action: 'export', ...p.export });
  }

  const archiveDir = path.join(DATA_DIR, 'archive', name);
  if (!p.verifyDone) {
    const verify = runImaSync(archiveDir, true);
    const verifyPath = path.join(MONITOR_DIR, 'history_reports', `verify_${name}.json`);
    saveJson(verifyPath, verify);
    p.verify = {
      path: verifyPath,
      total: verify.total || 0,
      wouldImport: (verify.details || []).filter(x => x.status === 'would_import').length,
      duplicates: (verify.details || []).filter(x => x.status === 'duplicate_in_ima').length,
      partial: (verify.details || []).filter(x => x.status === 'skipped_partial').length
    };
    p.verifyDone = true;
    saveProgress();
    log({ target: name, action: 'verify', ...p.verify });
  }

  if (!p.importedDone) {
    const imported = runImaSync(archiveDir, false);
    p.imported = {
      added: (imported.imported || []).length,
      skippedState: (imported.skipped_state || []).length,
      skippedIma: (imported.skipped_ima || []).length,
      skippedPartial: (imported.skipped_partial || []).length,
      failed: (imported.failed || []).length
    };
    if (p.imported.failed > 0) {
      p.lastEvent = { at: now(), action: 'import', kind: 'import_failed', failed: p.imported.failed };
      saveProgress();
      throw new Error('入库失败 ' + p.imported.failed + ' 篇');
    }
    p.importedDone = true;
    p.status = 'done';
    saveProgress();
    log({ target: name, action: 'import', ...p.imported });
  }
}

async function processAccount(name) {
  const current = progress[name] || (progress[name] = { status: 'pending', cursor: 0, pages: 0, metadata: 0, new: 0, contentFilled: 0, partial: 0, contentIndex: 0, createdAt: now() });
  if (current.status === 'done') return;
  current.status = 'running';
  saveProgress();
  const account = await resolveAccount(name);
  const hasMetadata = Number(current.metadata || 0) > 0;
  if (hasMetadata && !current.prefillDone) {
    await buildContentQueue(name, account, true);
    await fetchContent(name);
    current.prefillDone = true;
    saveProgress();
    log({ target: name, action: 'prefill_content_done' });
  }
  if (!current.metadataDone) await fetchMetadata(name, account);
  await buildContentQueue(name, account, true);
  await fetchContent(name);
  await exportAndImport(name, account);
}

async function main() {
  const health = await api('/api/health', undefined, 'GET').catch(e => ({ status: 'error', message: e.message }));
  if (health.status !== 'ok') throw new Error('服务不健康: ' + JSON.stringify(health));
  const status = await api('/api/collector/weread/status', undefined, 'GET');
  if (!status.login_status) throw new Error('SESSION_EXPIRED');

  for (let cycle = 1; cycle <= MAX_CYCLES; cycle++) {
    let allDone = true;
    let sessionExpired = false;
    for (const name of TARGETS) {
      if (progress[name] && progress[name].status === 'done') continue;
      allDone = false;
      try {
        await processAccount(name);
        fillAccountSummary(name, {
          status: 'done', pages: progress[name].pages || 0, metadata: progress[name].metadata || 0,
          found: progress[name].metadata || 0, imported: progress[name].imported ? progress[name].imported.added : 0,
          duplicateSkipped: progress[name].verify ? progress[name].verify.duplicates : 0,
          partial: progress[name].partial || 0, failed: 0,
          verifyReport: progress[name].verify ? progress[name].verify.path : null
        });
      } catch (e) {
        if (e.sessionExpired || String(e.message).includes('SESSION_EXPIRED')) {
          sessionExpired = true;
          fillAccountSummary(name, { status: 'needs_login', message: '会话失效，需扫码' });
          break;
        }
        progress[name].status = 'error';
        progress[name].lastEvent = { at: now(), action: 'account', kind: 'error', message: String(e.message).slice(0, 300) };
        saveProgress();
        fillAccountSummary(name, { status: 'error', message: String(e.message).slice(0, 300) });
        log({ target: name, action: 'account_error', message: String(e.message).slice(0, 300) });
      }
    }
    if (sessionExpired) break;
    if (allDone) {
      try { execFileSync('node', [path.join(MONITOR_DIR, 'generate_dashboard.js')], { encoding: 'utf8' }); } catch (e) { /* ignore */ }
      summary.finished = true;
      summary.finishedAt = now();
      saveSummary();
      log({ action: 'all_done' });
      break;
    }
    log({ action: 'cycle_done', cycle, remaining: TARGETS.filter(n => !progress[n] || progress[n].status !== 'done').length });
    await sleep(60000);
  }

  if (!summary.finished) {
    summary.finishedAt = now();
    summary.finished = false;
    saveSummary();
  }
  console.log(JSON.stringify(summary, null, 2));
}

main().catch(e => {
  summary.finishedAt = now();
  summary.finished = false;
  summary.error = String(e.message || e);
  saveSummary();
  console.error(JSON.stringify({ error: summary.error }, null, 2));
  process.exit(1);
});
