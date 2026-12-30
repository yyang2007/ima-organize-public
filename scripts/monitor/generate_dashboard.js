#!/usr/bin/env node
/**
 * 公众号监控工作台看板生成器
 * 读取 config.json 与 state.json，生成自包含的 dashboard.html
 * 用法: node generate_dashboard.js
 */
const fs = require('fs');
const path = require('path');

const dir = __dirname;
const config = JSON.parse(fs.readFileSync(path.join(dir, 'config.json'), 'utf8'));
const state = JSON.parse(fs.readFileSync(path.join(dir, 'state.json'), 'utf8'));

const accounts = config.accounts || [];
const imported = state.imported || {};
const runs = state.runs || [];

const articles = Object.entries(imported)
  .map(([url, info]) => ({ url, ...info }))
  .sort((a, b) => (b.date || '').localeCompare(a.date || ''));

const lastRun = runs[0] || null;

const esc = s => String(s == null ? '' : s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

const accDisplayName = a => typeof a === 'string' ? a : (a.name || a.wechat_id || '未命名账号');

function accountCard(acc) {
  const name = accDisplayName(acc);
  const list = articles.filter(a => a.account === name);
  const latest = list[0];
  const lastDate = latest ? (latest.date || '').slice(0, 10) : '暂无';
  const sub = typeof acc === 'object' && acc.wechat_id ? `微信号 ${acc.wechat_id} · 最近入库 ${esc(lastDate)}` : `最近入库 ${esc(lastDate)}`;
  return `
    <div class="card">
      <div class="card-head"><span class="avatar">${esc(name.slice(0, 1))}</span>
        <div><div class="card-title">${esc(name)}</div>
        <div class="card-sub">${sub}</div></div>
      </div>
      <div class="card-num">${list.length}<span> 篇</span></div>
    </div>`;
}

function runRow(r) {
  const statusCls = r.failed > 0 ? 'warn' : 'ok';
  const statusText = r.failed > 0 ? `成功 ${r.added}，失败 ${r.failed}` : (r.found === 0 ? '无新文章' : `入库 ${r.added} 篇`);
  return `<tr>
    <td>${esc((r.date || '').slice(0, 16).replace('T', ' '))}</td>
    <td>${esc((r.accounts || []).map(accDisplayName).join('、'))}</td>
    <td>${r.found}</td>
    <td><span class="tag ${statusCls}">${esc(statusText)}</span></td>
  </tr>`;
}

function articleRow(a, i) {
  return `<tr>
    <td>${i + 1}</td>
    <td class="t-title"><a href="${esc(a.url)}" target="_blank" rel="noopener">${esc(a.title || a.url)}</a></td>
    <td>${esc(a.account || '-')}</td>
    <td>${esc((a.date || '').slice(0, 16).replace('T', ' '))}</td>
  </tr>`;
}

const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>公众号监控工作台</title>
<style>
  :root {
    --bg: #f5f6f8; --panel: #ffffff; --border: #e5e7eb;
    --text: #1f2329; --muted: #8a919f; --accent: #3478f6;
    --ok-bg: #e8f7ee; --ok-text: #1a7f4b; --warn-bg: #fdf3e7; --warn-text: #b26b00;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--bg); color: var(--text);
    font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; padding: 32px; }
  .wrap { max-width: 1080px; margin: 0 auto; }
  h1 { font-size: 22px; font-weight: 600; }
  .meta { color: var(--muted); font-size: 13px; margin-top: 6px; }
  .stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin: 24px 0; }
  .stat { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 18px 20px; }
  .stat .num { font-size: 26px; font-weight: 600; }
  .stat .lbl { color: var(--muted); font-size: 13px; margin-top: 4px; }
  .section { background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 20px; margin-bottom: 20px; }
  .section h2 { font-size: 15px; font-weight: 600; margin-bottom: 14px; }
  .cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 14px; }
  .card { border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
  .card-head { display: flex; gap: 10px; align-items: center; }
  .avatar { width: 34px; height: 34px; border-radius: 8px; background: var(--accent); color: #fff;
    display: flex; align-items: center; justify-content: center; font-size: 15px; flex-shrink: 0; }
  .card-title { font-size: 14px; font-weight: 600; }
  .card-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .card-num { font-size: 20px; font-weight: 600; margin-top: 12px; }
  .card-num span { font-size: 12px; font-weight: 400; color: var(--muted); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th { text-align: left; color: var(--muted); font-weight: 500; padding: 8px 10px;
    border-bottom: 1px solid var(--border); }
  td { padding: 9px 10px; border-bottom: 1px solid var(--border); }
  tr:last-child td { border-bottom: none; }
  td.t-title a { color: var(--text); text-decoration: none; }
  td.t-title a:hover { color: var(--accent); }
  .tag { display: inline-block; padding: 2px 10px; border-radius: 20px; font-size: 12px; }
  .tag.ok { background: var(--ok-bg); color: var(--ok-text); }
  .tag.warn { background: var(--warn-bg); color: var(--warn-text); }
  .empty { color: var(--muted); font-size: 13px; padding: 12px 0; }
  .hint { background: #f0f6ff; border: 1px solid #cfe0fb; border-radius: 10px;
    padding: 14px 18px; font-size: 13px; color: #2b5db9; margin-bottom: 20px; }
  .hint code { background: #fff; border: 1px solid var(--border); border-radius: 4px; padding: 1px 6px; }
  .link-more { font-size: 12px; color: var(--muted); margin-top: 10px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>公众号监控工作台</h1>
  <div class="meta">计划：${esc(config.schedule || '')} · 入库目标：${esc((config.knowledge_base || {}).kb_name || '')} · 最近运行：${esc(lastRun ? (lastRun.date || '').slice(0, 16).replace('T', ' ') : '尚未运行')}</div>

  <div class="stats">
    <div class="stat"><div class="num">${accounts.length}</div><div class="lbl">监控公众号</div></div>
    <div class="stat"><div class="num">${articles.length}</div><div class="lbl">累计入库文章</div></div>
    <div class="stat"><div class="num">${runs.length}</div><div class="lbl">运行次数</div></div>
    <div class="stat"><div class="num">${lastRun ? lastRun.found : 0}</div><div class="lbl">最近一次发现</div></div>
  </div>

  ${accounts.length === 0 ? '<div class="hint">暂无监控账号。在 <code>monitor/config.json</code> 的 accounts 数组中填入公众号名称，保存后下次定时运行自动生效。</div>' : ''}

  <div class="section">
    <h2>监控账号</h2>
    ${accounts.length === 0 ? '<div class="empty">暂无账号</div>' : `<div class="cards">${accounts.map(accountCard).join('')}</div>`}
  </div>

  <div class="section">
    <h2>最近运行记录</h2>
    ${runs.length === 0 ? '<div class="empty">暂无运行记录</div>' : `<table><thead><tr><th>时间</th><th>账号</th><th>发现文章</th><th>结果</th></tr></thead><tbody>${runs.slice(0, 10).map(runRow).join('')}</tbody></table>`}
  </div>

  <div class="section">
    <h2>已入库文章</h2>
    ${articles.length === 0 ? '<div class="empty">暂无入库文章</div>' : `<table><thead><tr><th style="width:40px">#</th><th>标题</th><th>公众号</th><th>入库时间</th></tr></thead><tbody>${articles.slice(0, 50).map(articleRow).join('')}</tbody></table>${articles.length > 50 ? `<div class="link-more">仅显示最近 50 篇，共 ${articles.length} 篇</div>` : ''}`}
  </div>
</div>
</body>
</html>`;

fs.writeFileSync(path.join(dir, 'dashboard.html'), html, 'utf8');
console.log('dashboard.html generated:', articles.length, 'articles,', accounts.length, 'accounts,', runs.length, 'runs');
