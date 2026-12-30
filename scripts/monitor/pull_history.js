#!/usr/bin/env node
/**
 * 历史文章分段拉取 + 全量去重同步
 *
 * 用法:
 *   node pull_history.js --name "示例号01" --since 2013-01-01 --until 2026-11-27 [--chunk-days 30] [--max-pages 20] [--dry-run]
 *
 * 每段只采集，不逐个扫描 ima。全部段落完成后，统一做一次 --verify 和一次入库。
 * partial 段落自动拆成 7 天，再拆成 1 天，直到正文补齐。
 * state.historyChunks 记录已完成区间，重跑自动跳过。
 */
const fs = require('fs');
const path = require('path');
const { execFileSync } = require('child_process');

const MONITOR_DIR = __dirname;
const SKILL_PY = (process.env.USERPROFILE || process.env.HOME) + '/.workbuddy/skills/wechat-article-collector/scripts/run.py';
const DATA_DIR = process.env.WEREAD_SKILL_DATA_DIR || (process.env.USERPROFILE || process.env.HOME) + '/.wechat-article-collector';

function arg(name, def) {
  const i = process.argv.indexOf('--' + name);
  return i > -1 && process.argv[i + 1] ? process.argv[i + 1] : def;
}

const name = arg('name');
const since = arg('since');
const until = arg('until');
const chunkDays = Math.max(1, Math.min(365, parseInt(arg('chunk-days', '30'), 10) || 30));
const maxPages = Math.max(1, Math.min(20, parseInt(arg('max-pages', '5'), 10) || 5));
const dryRun = process.argv.includes('--dry-run');
if (!name || !/^\d{4}-\d{2}-\d{2}$/.test(since) || !/^\d{4}-\d{2}-\d{2}$/.test(until)) {
  console.error(JSON.stringify({ error: '参数不完整', usage: 'node pull_history.js --name "公众号" --since YYYY-MM-DD --until YYYY-MM-DD [--chunk-days 30] [--max-pages 20] [--dry-run]' }));
  process.exit(1);
}

const statePath = path.join(MONITOR_DIR, 'state.json');
const state = JSON.parse(fs.readFileSync(statePath, 'utf8'));
state.historyChunks = state.historyChunks || {};

function saveState() {
  fs.writeFileSync(statePath, JSON.stringify(state, null, 2), 'utf8');
}

function addDays(dateStr, days) {
  const d = new Date(dateStr + 'T00:00:00Z');
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

function splitRange(start, end, days) {
  const out = [];
  let cursor = start;
  while (cursor <= end) {
    const next = addDays(cursor, days - 1);
    const stop = next > end ? end : next;
    out.push([cursor, stop]);
    cursor = addDays(stop, 1);
  }
  return out;
}

function parseJsonOutput(text) {
  const trimmed = String(text || '').trim();
  try { return JSON.parse(trimmed); } catch (e) { /* 尝试截取最后一段 JSON */ }
  const start = trimmed.lastIndexOf('{');
  const end = trimmed.lastIndexOf('}');
  if (start >= 0 && end > start) return JSON.parse(trimmed.slice(start, end + 1));
  throw new Error('命令未返回 JSON');
}

function runCommand(command, args, timeout = 900000) {
  const stdout = execFileSync(command, args, { encoding: 'utf8', timeout, maxBuffer: 30 * 1024 * 1024 });
  return parseJsonOutput(stdout);
}

function chunkKey(start, end) {
  return `${name}|${start}|${end}`;
}

function record(key, data) {
  state.historyChunks[key] = { ...(state.historyChunks[key] || {}), ...data, account: name };
  saveState();
}

const report = {
  account: name, since, until, chunkDays, maxPages, dryRun,
  topLevelChunks: splitRange(since, until, chunkDays).length,
  processed: [], skipped: [], failed: [], verifyReport: '', importSummary: null
};

function processRange(start, end, level) {
  const key = chunkKey(start, end);
  const done = state.historyChunks[key];
  if (done && done.status === 'completed') {
    report.skipped.push({ since: start, until: end, finishedAt: done.finishedAt, resolvedBy: done.resolvedBy || 'direct' });
    return true;
  }
  if (dryRun) {
    report.processed.push({ since: start, until: end, mode: 'dry-run', level });
    return true;
  }

  try {
    const collected = runCommand('py', ['-3', SKILL_PY, 'run', '--name', name,
      '--since', start, '--until', end, '--format', 'md', '--max-pages', String(maxPages), '--wait-seconds', '300']);
    if (collected.status !== 'completed') {
      const msg = collected.message || collected.status;
      report.failed.push({ since: start, until: end, status: collected.status, message: msg });
      record(key, { status: 'failed', message: msg, checkedAt: new Date().toISOString() });
      return false;
    }

    const partialCount = ((collected.export && collected.export.partial) || []).length;
    const savedCount = ((collected.export && collected.export.saved) || []).length;

    if (partialCount > 0 && level < 2) {
      const subDays = level === 0 ? 7 : 1;
      const subs = splitRange(start, end, subDays);
      let ok = true;
      for (const [s, e] of subs) {
        if (!processRange(s, e, level + 1)) ok = false;
      }
      record(key, {
        status: ok ? 'completed' : 'partial',
        resolvedBy: `split_${subDays}d`,
        finishedAt: new Date().toISOString(),
        partialLeft: ok ? 0 : partialCount,
        saved: savedCount
      });
      report.processed.push({ since: start, until: end, level, status: ok ? 'split_resolved' : 'split_partial', partialBefore: partialCount, saved: savedCount });
      return ok;
    }

    record(key, {
      status: partialCount === 0 ? 'completed' : 'partial',
      finishedAt: new Date().toISOString(),
      newCount: collected.newCount || 0,
      saved: savedCount,
      partialLeft: partialCount
    });
    report.processed.push({ since: start, until: end, level, status: partialCount === 0 ? 'completed' : 'partial', newCount: collected.newCount || 0, saved: savedCount, partialLeft: partialCount });
    return partialCount === 0;
  } catch (e) {
    const msg = String(e.message || e).slice(0, 300);
    report.failed.push({ since: start, until: end, error: msg });
    record(key, { status: 'failed', message: msg, checkedAt: new Date().toISOString() });
    return false;
  }
}

const topRanges = splitRange(since, until, chunkDays);
for (const [start, end] of topRanges) {
  if (!processRange(start, end, 0)) break;
}

if (!dryRun && report.failed.length === 0) {
  const archiveDir = path.join(DATA_DIR, 'archive', name);
  const safeName = name.replace(/[^\w\u4e00-\u9fa5-]+/g, '_');
  const verifyPath = path.join(MONITOR_DIR, `verify_history_${safeName}.json`);
  const verifyRaw = execFileSync('node', [path.join(MONITOR_DIR, 'ima_sync.js'), '--dir', archiveDir, '--verify'], { encoding: 'utf8', timeout: 900000 });
  fs.writeFileSync(verifyPath, verifyRaw, 'utf8');
  report.verifyReport = verifyPath;
  const verify = parseJsonOutput(verifyRaw);
  report.verifySummary = {
    total: verify.total || 0,
    wouldImport: (verify.details || []).filter(x => x.status === 'would_import').length,
    duplicates: (verify.details || []).filter(x => x.status === 'duplicate_in_ima').length,
    partial: (verify.details || []).filter(x => x.status === 'skipped_partial').length
  };

  const importRaw = execFileSync('node', [path.join(MONITOR_DIR, 'ima_sync.js'), '--dir', archiveDir], { encoding: 'utf8', timeout: 900000 });
  const imported = parseJsonOutput(importRaw);
  report.importSummary = {
    added: (imported.imported || []).length,
    skippedState: (imported.skipped_state || []).length,
    skippedIma: (imported.skipped_ima || []).length,
    skippedSameName: (imported.skipped_same_name || []).length,
    skippedPartial: (imported.skipped_partial || []).length,
    failed: (imported.failed || []).length
  };
}

saveState();
console.log(JSON.stringify(report, null, 2));
