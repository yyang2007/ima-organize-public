process.env.NODE_PATH = '<repo_root>/_pw_probe/node_modules';
require('module').Module._initPaths();
const { chromium } = require('playwright');
const fs = require('fs');

(async () => {
  const query = process.argv[2] || 'Orca';
  const out = process.argv[3] || 'wx_headed.json';
  const browser = await chromium.launch({
    headless: false,
    executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
    args: ['--no-sandbox'],
  });
  const page = await browser.newPage();
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(
    'https://www.sogou.com/iweixin?tab=weixin_vertical&query=' + encodeURIComponent(query),
    { waitUntil: 'domcontentloaded', timeout: 40000 }
  );
  await page.waitForTimeout(4000);
  const items = await page.evaluate(() => {
    const seen = new Map();
    document.querySelectorAll('a[href*="mp.weixin.qq.com"]').forEach((a) => {
      const href = a.href;
      const log = a.getAttribute('data-log') || '';
      let kind = '';
      try { kind = (JSON.parse(log) || {}).linkid || ''; } catch (e) {}
      const txt = (a.innerText || '').trim().replace(/\s+/g, ' ');
      if (!seen.has(href)) {
        seen.set(href, { url: href, title: '', summary: '', account: '', date: '' });
      }
      const it = seen.get(href);
      if (kind === 'title' && txt && !it.title) it.title = txt;
      else if (kind === 'summary' && txt && !it.summary) it.summary = txt;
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
  fs.writeFileSync(out, JSON.stringify({ query, source: 'sogou_headed', total: items.length, articles: items }, null, 2), 'utf-8');
  console.log('SAVED', out, 'total', items.length);
  await browser.close();
})().catch((e) => { console.error('ERR', e.message); process.exit(1); });
