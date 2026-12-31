process.env.NODE_PATH = '<repo_root>/_pw_probe/node_modules';
require('module').Module._initPaths();
const { chromium } = require('playwright');
const fs = require('fs');
// 用法: node wechat_search_multi.js [输出路径] [关键词1] [关键词2] ...
// 不传参数则用默认关键词与默认输出路径（向后兼容）
const argv = process.argv.slice(2);
const outPath = argv[0] && argv[0].endsWith('.json') ? argv[0] : '<repo_root>/outputs/wx_headed_multi.json';
const queries = argv.length && !(argv[0] && argv[0].endsWith('.json'))
  ? argv
  : (argv.length > 1 ? argv.slice(1) : ['Orca Agent 编程', 'Orca 开源 IDE', 'Orca 多智能体', 'Orca 实战教程']);
// 标题规范化：中间链 signature 每次不同，URL 不可作去重键，按标题去重
const normTitle = (s) => String(s || '').toLowerCase().replace(/[\s\W_]+/g, '').slice(0, 70);

(async () => {
  const browser = await chromium.launch({
    headless: false,
    executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
    args: ['--no-sandbox'],
  });
  const all = new Map();
  for (const q of queries) {
    const page = await browser.newPage();
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(
      'https://www.sogou.com/iweixin?tab=weixin_vertical&query=' + encodeURIComponent(q),
      { waitUntil: 'domcontentloaded', timeout: 40000 }
    );
    await page.waitForTimeout(3000);
    const items = await page.evaluate(() => {
      const seen = new Map();
      document.querySelectorAll('a[href*="mp.weixin.qq.com"]').forEach((a) => {
        const log = a.getAttribute('data-log') || '';
        let kind = '';
        try { kind = (JSON.parse(log) || {}).linkid || ''; } catch (e) {}
        const txt = (a.innerText || '').trim().replace(/\s+/g, ' ');
        if (!seen.has(a.href)) seen.set(a.href, { url: a.href, title: '', summary: '', account: '', date: '' });
        const it = seen.get(a.href);
        if (kind === 'title' && txt && !it.title) it.title = txt;
        else if (kind === 'metainfo') {
          const spans = Array.from(a.querySelectorAll('span')).map((s) => s.innerText.trim()).filter(Boolean);
          if (spans[0] && !it.account) it.account = spans[0];
          const d = spans.find((s) => /^\d{4}-\d{2}/.test(s));
          if (d && !it.date) it.date = d.slice(0, 10);
        } else if (!it.title && txt.length > 8 && txt.length < 120) {
          it.title = txt;
        }
      });
      return Array.from(seen.values()).filter((x) => x.title);
    });
    let added = 0;
    for (const it of items) {
      const k = normTitle(it.title);
      if (!k) continue;
      if (!all.has(k)) { all.set(k, it); added++; }
    }
    console.log('query', q, 'found', items.length, 'new-by-title', added);
    await page.close();
    await new Promise((r) => setTimeout(r, 1500));
  }
  fs.writeFileSync(
    outPath,
    JSON.stringify({ source: 'sogou_headed_multi', total: all.size, articles: Array.from(all.values()) }, null, 2),
    'utf-8'
  );
  console.log('TOTAL unique-by-title', all.size, 'saved to', outPath);
  await browser.close();
})().catch((e) => { console.error('ERR', e.message); process.exit(1); });
