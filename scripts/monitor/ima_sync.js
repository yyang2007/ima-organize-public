#!/usr/bin/env node
/**
 * ima 去重同步脚本
 * 将 wechat-article-collector 导出的 Markdown 同步到 ima 知识库，三层去重：
 *   1. monitor/state.json 的 imported URL 记录（历史入库）
 *   2. ima search_knowledge 按标题查重（知识库已有内容，标题只认归一化精确相等）
 *   3. 文件上传前 check_repeated_names（同名文件）
 * 默认上传采集到的 md 全文，保证标题和正文可读。
 * 旧 --url-mode（URL 批量入库）已按 spec #34 / issue #38 退役：所有 URL 入库统一经
 * scripts/tools/write_gateway.py（og:url 三元组门禁 + append-only 台账）；本脚本
 * 收到 --url-mode 直接拒绝（exit 2）并给出迁移指针，不做任何写入。
 * weread.qq.com/web/mp/content 这类阅读器链接不是稳定原文 URL，禁止入库。
 *
 * 用法: node ima_sync.js --dir <导出目录> [--dry-run] [--verify]
 * --verify 会跨当前账号全部 ima 知识库做只读核对，输出逐篇明细，不写入任何状态。
 */
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { execFileSync } = require('child_process');
// spec #34 / issue #38：URL 入库路径已退役，收口到 scripts/tools/write_gateway.py
// （写前 og:url 三元组门禁 + append-only 台账 + 预算/限流）。--url-mode 在加载任何
// 本地状态/依赖前即拒绝并给出迁移指针，不做任何写入。
if (process.argv.includes('--url-mode')) {
  console.error(JSON.stringify({
    error: 'DEPRECATED_URL_MODE',
    replacement: 'python scripts/tools/write_gateway.py backfill --input <items.jsonl> --state <state.json> --ledger-dir <dir>',
    note: 'URL 入库必须经统一写入网关；旧 --url-mode 不再调用 IMA 也不写 state',
  }));
  process.exit(2);
}
const stateLock = require(path.join(__dirname, 'state_lock.js'));

const SKILL_DIR = process.env.IMA_SKILL_DIR || ((process.env.USERPROFILE || process.env.HOME) + '/.workbuddy/skills/ima-skills');
const MONITOR_DIR = __dirname;

function arg(name, def) {
  const i = process.argv.indexOf('--' + name);
  return i > -1 && process.argv[i + 1] ? process.argv[i + 1] : def;
}

const exportDir = arg('dir');
const dryRun = process.argv.includes('--dry-run');
const verify = process.argv.includes('--verify');
const checkAllKb = verify || process.argv.includes('--all-kb');
const actualDryRun = dryRun || verify;
// --ignore-state：仅用于 ima 已清空、需重建本地 state 的场景。
// 跳过 L2 标题指纹与 L3 URL 精确键，只保留 L1 ima 实时标题查重。
const ignoreState = process.argv.includes('--ignore-state');
if (!exportDir || !fs.existsSync(exportDir)) {
  console.error(JSON.stringify({ error: '导出目录不存在', dir: exportDir }));
  process.exit(1);
}

const config = JSON.parse(fs.readFileSync(path.join(MONITOR_DIR, 'config.json'), 'utf8'));
const statePath = path.join(MONITOR_DIR, '..', '..', 'data', 'monitor', 'state.json');
const state = JSON.parse(fs.readFileSync(statePath, 'utf8'));
// 本次运行增量：写回时在锁内重读最新 state 后按 key 合并，避免并发整体覆盖导致 last-write-wins。
const delta = { imported: {}, fingerprints: {}, batchId: (process.pid + '-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8)) };

// 归一化标题：去空白与常见标点后比对
const norm = s => String(s || '').toLowerCase().replace(/[\s　,.。:：;；!！?？，、"'“”‘’()（）\[\]【】《》—\-–·…]+/g, '');

state.fingerprints = state.fingerprints || {};
// 兼容旧 state：用已入库文章的标题补建指纹
for (const item of Object.values(state.imported || {})) {
  if (item && item.title) {
    const fp = crypto.createHash('sha1').update(norm(item.title)).digest('hex').slice(0, 16);
    if (!state.fingerprints[fp]) state.fingerprints[fp] = { title: item.title, date: item.date || '' };
  }
}
const KB = (config.knowledge_base || {}).kb_id;
if (!KB) { console.error(JSON.stringify({ error: 'config.json 缺少 knowledge_base.kb_id' })); process.exit(1); }

function imaCall(apiPath, body) {
  const clientId = fs.readFileSync(process.env.IMA_CLIENT_ID_PATH || (process.env.USERPROFILE || process.env.HOME) + '/.config/ima/client_id', 'utf8').trim();
  const apiKey = fs.readFileSync(process.env.IMA_API_KEY_PATH || (process.env.USERPROFILE || process.env.HOME) + '/.config/ima/api_key', 'utf8').trim();
  const opts = JSON.stringify({ clientId, apiKey });
  const out = execFileSync('node', [path.join(SKILL_DIR, 'ima_api.cjs'), apiPath, JSON.stringify(body), opts], { encoding: 'utf8', timeout: 120000 });
  // stderr 上的更新检查信息不影响 stdout 主响应
  return JSON.parse(out.trim().split('\n').filter(l => l.trim().startsWith('{')).pop() || '{}');
}

function walkMd(dir) {
  const files = [];
  for (const name of fs.readdirSync(dir)) {
    const p = path.join(dir, name);
    if (fs.statSync(p).isDirectory()) files.push(...walkMd(p));
    else if (name.endsWith('.md')) files.push(p);
  }
  return files;
}

function parseMd(p) {
  const text = fs.readFileSync(p, 'utf8');
  const lines = text.split('\n');
  let title = '', url = '', account = '';
  for (const line of lines.slice(0, 20)) {
    if (!title && line.startsWith('# ')) title = line.slice(2).trim();
    const mUrl = line.match(/^- 原文：\s*(\S+)\s*$/);
    if (mUrl) url = mUrl[1];
    const mAcc = line.match(/^- 公众号：\s*(.+?)\s*$/);
    if (mAcc) account = mAcc[1];
  }
  return { path: p, title, url, account, partial: p.endsWith('.partial.md') };
}

const mdFiles = walkMd(exportDir);
const articles = mdFiles.map(parseMd).filter(a => a.title);

let kbListCache = null;
function loadKbList() {
  if (kbListCache) return kbListCache;
  kbListCache = [];
  let cursor = '';
  try {
    for (let page = 0; page < 20; page++) {
      const resp = imaCall('openapi/wiki/v1/search_knowledge_base', { query: '', cursor, limit: 20 });
      if (resp.code !== 0) break;
      for (const it of (resp.data && resp.data.info_list) || []) {
        kbListCache.push({ kbId: it.kb_id, kbName: it.kb_name || '' });
      }
      if (resp.data.is_end) break;
      cursor = resp.data.next_cursor || '';
      if (!cursor) break;
    }
  } catch (e) { /* 拉取失败时退化为仅目标知识库 */ }
  if (!kbListCache.length) kbListCache.push({ kbId: KB, kbName: (config.knowledge_base || {}).kb_name || '' });
  return kbListCache;
}

const titleCache = new Map();
let kbTitles = null;
function loadKbTitles() {
  if (kbTitles) return kbTitles;
  kbTitles = [];
  const scopes = checkAllKb ? loadKbList() : [{ kbId: KB, kbName: (config.knowledge_base || {}).kb_name || '' }];
  try {
    for (const scope of scopes) {
      let cursor = '';
      for (let page = 0; page < 500; page++) {
        const resp = imaCall('openapi/wiki/v1/get_knowledge_list', { knowledge_base_id: scope.kbId, cursor, limit: 50 });
        if (resp.code !== 0) break;
        for (const it of (resp.data && resp.data.knowledge_list) || []) {
          const t = norm(it.title);
          if (t) kbTitles.push({ title: it.title || '', norm: t, kbId: scope.kbId, kbName: scope.kbName });
        }
        if (resp.data.is_end) break;
        cursor = resp.data.next_cursor || '';
        if (!cursor) break;
      }
    }
  } catch (e) { /* 拉取失败时不阻断，退化为仅 state 去重 */ }
  return kbTitles;
}

// spec #34 / ADR-0006：移除标题模糊匹配（LCS）自动跳过；标题只认归一化精确相等，
// 相似标题仅由写入网关列入候选交人工（scripts/tools/write_gateway.py dedup_check）。
function imaHasTitle(title) {
  const key = norm(title);
  if (!key) return null;
  if (titleCache.has(key)) return titleCache.get(key);
  const hit = loadKbTitles().find(x => x.norm === key) || null;
  titleCache.set(key, hit);
  return hit;
}

const scopeList = checkAllKb ? loadKbList() : [{ kbId: KB, kbName: (config.knowledge_base || {}).kb_name || '' }];
const report = {
  total: articles.length,
  mode: verify ? 'verify' : (dryRun ? 'dry-run' : 'apply'),
  dedupeScope: checkAllKb ? 'all_ima_knowledge_bases' : 'target_knowledge_base',
  knowledgeBasesScanned: scopeList.map(x => x.kbName || x.kbId),
  details: [],
  imported: [], skipped_state: [], skipped_ima: [], skipped_same_name: [], skipped_partial: [], failed: []
};

for (const a of articles) {
  const fp = crypto.createHash('sha1').update(norm(a.title)).digest('hex').slice(0, 16);
  const imaMatch = imaHasTitle(a.title);
  if (a.partial) {
    report.skipped_partial.push(a.title);
    report.details.push({ title: a.title, status: 'skipped_partial', reason: 'partial_summary_only' });
    continue;
  }
  if (imaMatch) {
    report.skipped_ima.push(a.title);
    report.details.push({ title: a.title, status: 'duplicate_in_ima', matchedTitle: imaMatch.title, matchedKnowledgeBase: imaMatch.kbName, matchedBy: 'normalized_title_exact' });
    continue;
  }
  if (!ignoreState && state.fingerprints[fp]) {
    report.skipped_state.push(a.title);
    report.details.push({ title: a.title, status: 'duplicate_in_state', matchedBy: 'title_sha1_fingerprint', fingerprint: fp });
    continue;
  }
  if (!ignoreState && a.url && state.imported[a.url]) {
    report.skipped_state.push(a.title);
    report.details.push({ title: a.title, status: 'duplicate_in_state', matchedBy: 'url', matchedUrl: a.url });
    continue;
  }
  // md 文件上传流程（URL 入库路径已在前方被拒绝并指向 write_gateway.py）
  if (actualDryRun) {
    report.imported.push({ title: a.title, mode: 'upload(dry-run)' });
    report.details.push({ title: a.title, status: 'would_import', mode: 'md_upload' });
    continue;
  }
  try {
    const pf = JSON.parse(execFileSync('node', [path.join(SKILL_DIR, 'knowledge-base/scripts/preflight-check.cjs'), '--file', a.path], { encoding: 'utf8' }));
    if (!pf.pass) { report.failed.push({ title: a.title, msg: pf.reason }); continue; }
    const chk = imaCall('openapi/wiki/v1/check_repeated_names', { params: [{ name: pf.file_name, media_type: pf.media_type }], knowledge_base_id: KB });
    const repeated = chk.code === 0 && (chk.data.results || chk.data.params || []).some(r => r.is_repeated);
    if (repeated) {
      report.skipped_same_name.push(a.title);
      report.details.push({ title: a.title, status: 'duplicate_in_ima', matchedBy: 'check_repeated_names' });
      continue;
    }
    const create = imaCall('openapi/wiki/v1/create_media', { file_name: pf.file_name, file_size: pf.file_size, content_type: pf.content_type, knowledge_base_id: KB, file_ext: pf.file_ext });
    if (create.code !== 0) { report.failed.push({ title: a.title, msg: create.msg }); continue; }
    const cred = create.data.cos_credential;
    execFileSync('node', [path.join(SKILL_DIR, 'knowledge-base/scripts/cos-upload.cjs'),
      '--file', a.path, '--secret-id', cred.secret_id, '--secret-key', cred.secret_key, '--token', cred.token,
      '--bucket', cred.bucket_name, '--region', cred.region, '--cos-key', cred.cos_key,
      '--content-type', pf.content_type, '--start-time', String(cred.start_time), '--expired-time', String(cred.expired_time), '--timeout', '300000'], { stdio: 'ignore', timeout: 320000 });
    const add = imaCall('openapi/wiki/v1/add_knowledge', { media_type: pf.media_type, media_id: create.data.media_id, title: pf.file_name, knowledge_base_id: KB, file_info: { cos_key: cred.cos_key, file_size: pf.file_size, file_name: pf.file_name } });
    if (add.code !== 0) { report.failed.push({ title: a.title, msg: add.msg }); continue; }
    const key = a.url || ('file://' + a.path);
    const rec = { title: a.title, account: a.account || '未知', date: new Date().toISOString(), source: 'collector-md' };
    state.imported[key] = rec;
    delta.imported[key] = rec;
    state.fingerprints[fp] = { title: a.title, date: new Date().toISOString() };
    delta.fingerprints[fp] = state.fingerprints[fp];
    report.imported.push({ title: a.title, mode: 'md-upload' });
    report.details.push({ title: a.title, status: 'imported', mode: 'md_upload' });
  } catch (e) {
    report.failed.push({ title: a.title, msg: String(e.message || e).slice(0, 200) });
    report.details.push({ title: a.title, status: 'failed', reason: String(e.message || e).slice(0, 200) });
  }
}

if (!actualDryRun) {
  // 锁内重读最新 state -> 按 key 合并本次增量 -> 原子替换。
  // 关键：不能用开头读入的 state 直接覆盖，否则并发进程（step4 回填 + 手动同步）
  // 会互相抹掉对方已入库的条目（last-write-wins，即 53 条与 1 条不一致的根因）。
  stateLock.withLock(statePath, () => {
    const fresh = JSON.parse(fs.readFileSync(statePath, 'utf8'));
    fresh.fingerprints = fresh.fingerprints || {};
    fresh.imported = fresh.imported || {};
    fresh.runs = fresh.runs || [];
    for (const [k, v] of Object.entries(delta.imported)) fresh.imported[k] = v;
    for (const [k, v] of Object.entries(delta.fingerprints)) fresh.fingerprints[k] = v;
    fresh.runs.unshift({
      date: new Date().toISOString(),
      source: 'ima_sync',
      batch_id: delta.batchId,
      accounts: config.accounts || [],
      found: report.total,
      added: report.imported.filter(x => !String(x.mode).includes('dry')).length,
      failed: report.failed.length,
      mode: 'md',
    });
    if (fresh.runs.length > 60) fresh.runs.length = 60;
    stateLock.atomicWrite(statePath, fresh);
  });
  try { execFileSync('node', [path.join(MONITOR_DIR, 'generate_dashboard.js')], { encoding: 'utf8' }); } catch (e) { /* 看板生成失败不影响同步结果 */ }
}

console.log(JSON.stringify(report, null, 2));
