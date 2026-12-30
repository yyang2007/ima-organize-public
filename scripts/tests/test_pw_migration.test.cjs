'use strict';
// Ticket #26 — Playwright 稳定锁定依赖迁移的外部行为回归测试。
// 只测外部行为：版本一致性、CHROME_PATH/Chromium 回退判定、退出码、负向注入检测。
// 不测内部结构；全部离线可执行（node:test，无第三方依赖、无网络、无浏览器）。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');
const { spawnSync } = require('node:child_process');

const ROOT = path.resolve(__dirname, '../..');
const pwBrowser = require(path.join(ROOT, 'scripts/tools/pw_browser.cjs'));
const verifier = require(path.join(ROOT, 'scripts/tools/verify_pw_migration.cjs'));

function readJson(rel) {
  return JSON.parse(fs.readFileSync(path.join(ROOT, rel), 'utf8'));
}
function readText(rel) {
  return fs.readFileSync(path.join(ROOT, rel), 'utf8');
}

test('根级 package.json 固定精确稳定版 playwright-core，且无完整 playwright / 无安装钩子', () => {
  const pkg = readJson('package.json');
  assert.equal(pkg.private, true, '根包应为私有，避免误发布');
  const ver = pkg.dependencies && pkg.dependencies['playwright-core'];
  assert.match(ver, /^\d+\.\d+\.\d+$/, `playwright-core 必须是精确稳定版本，实际=${ver}`);
  assert.equal(pkg.dependencies.playwright, undefined, '不应再依赖完整 playwright（alpha 来源）');
  for (const hook of ['preinstall', 'install', 'postinstall', 'prepare']) {
    assert.equal(pkg.scripts && pkg.scripts[hook], undefined, `禁止依赖安装脚本 ${hook}`);
  }
});

test('锁文件与包清单版本一致、使用官方 registry、integrity 为合法 sha512、零传递依赖', () => {
  const pkg = readJson('package.json');
  const lock = readJson('package-lock.json');
  const want = pkg.dependencies['playwright-core'];
  assert.equal(lock.lockfileVersion, 3);
  assert.equal(lock.packages[''].dependencies['playwright-core'], want, '锁文件根依赖版本应一致');
  const entry = lock.packages['node_modules/playwright-core'];
  assert.ok(entry, '锁文件应包含 playwright-core 条目');
  assert.equal(entry.version, want, '锁文件包版本应与清单一致');
  assert.match(entry.integrity, /^sha512-[A-Za-z0-9+/=]+$/, 'integrity 必须是 sha512');
  assert.ok(entry.resolved.startsWith('https://registry.npmjs.org/'), 'resolved 必须指向官方 npm registry');
  assert.deepEqual(Object.keys(lock.packages).sort(), ['', 'node_modules/playwright-core'], 'playwright-core 无传递依赖');
});

test('.npmrc 固定官方 registry 并默认禁止安装脚本', () => {
  const npmrc = readText('.npmrc');
  assert.match(npmrc, /^registry=https:\/\/registry\.npmjs\.org\/?$/m, 'registry 必须为官方源');
  assert.match(npmrc, /^ignore-scripts=true$/m, '必须默认 ignore-scripts');
});

test('浏览器解析：设置 CHROME_PATH 且文件存在 → 使用该 Chrome', () => {
  const chrome = 'C:/Program Files/Google/Chrome/Application/chrome.exe';
  const d = pwBrowser.decideBrowser({ chromePath: chrome, exists: () => true });
  assert.equal(d.mode, 'chrome');
  assert.equal(d.executablePath, chrome);
  const opts = pwBrowser.resolveLaunchOptions({ chromePath: chrome, exists: () => true });
  assert.equal(opts.executablePath, chrome);
  assert.equal(opts.headless, false);
  assert.deepEqual(opts.args, ['--no-sandbox']);
});

test('浏览器解析：未设置 CHROME_PATH → 回退 Playwright Chromium（不带 executablePath）', () => {
  const d = pwBrowser.decideBrowser({ chromePath: '', exists: () => false });
  assert.equal(d.mode, 'chromium');
  assert.equal(d.executablePath, undefined);
  const opts = pwBrowser.resolveLaunchOptions({ chromePath: '', exists: () => false });
  assert.equal('executablePath' in opts, false, '回退时不应注入固定 Chrome 路径');
});

test('浏览器解析：CHROME_PATH 已设置但文件缺失 → 失败关闭（PW_CHROME_MISSING），不静默回退', () => {
  const d = pwBrowser.decideBrowser({ chromePath: 'X:/missing/chrome.exe', exists: () => false });
  assert.equal(d.error, 'PW_CHROME_MISSING');
  assert.throws(
    () => pwBrowser.resolveLaunchOptions({ chromePath: 'X:/missing/chrome.exe', exists: () => false }),
    (e) => e.code === 'PW_CHROME_MISSING'
  );
});

test('依赖安装与浏览器安装分离为两个独立命令', () => {
  const pkg = readJson('package.json');
  assert.match(pkg.scripts['deps:install'], /npm ci/, '依赖安装用 npm ci');
  assert.match(pkg.scripts['browser:install'], /playwright-core.*install.*chromium/i, '浏览器单独按需安装');
  assert.equal(pkg.scripts['deps:install'].includes('install chromium'), false, '依赖安装不应夹带浏览器安装');
});

test('负向注入：锁版本漂移 → verifyArtifacts 判定不通过', () => {
  const pkg = readJson('package.json');
  const lock = readJson('package-lock.json');
  lock.packages['node_modules/playwright-core'].version = '1.65.9';
  const r = verifier.verifyArtifacts({ pkg, lock, npmrc: readText('.npmrc') });
  assert.equal(r.ok, false);
  assert.ok(r.checks.some((c) => c.id === 'LOCK_VERSION_MATCH' && !c.ok), '应捕获锁版本漂移');
});

test('负向注入：integrity 非 sha512 → verifyArtifacts 判定不通过', () => {
  const pkg = readJson('package.json');
  const lock = readJson('package-lock.json');
  lock.packages['node_modules/playwright-core'].integrity = 'md5-not-a-real-hash';
  const r = verifier.verifyArtifacts({ pkg, lock, npmrc: readText('.npmrc') });
  assert.equal(r.ok, false);
  assert.ok(r.checks.some((c) => c.id === 'INTEGRITY_SHA512' && !c.ok), '应捕获非法 integrity');
});

test('负向注入：registry 回退到镜像源 → verifyArtifacts 判定不通过', () => {
  const pkg = readJson('package.json');
  const lock = readJson('package-lock.json');
  lock.packages['node_modules/playwright-core'].resolved = 'https://registry.npmmirror.com/playwright-core/-/x.tgz';
  const r = verifier.verifyArtifacts({ pkg, lock, npmrc: readText('.npmrc') });
  assert.equal(r.ok, false);
  assert.ok(r.checks.some((c) => c.id === 'OFFICIAL_REGISTRY' && !c.ok), '应捕获非官方源');
});

test('正例：当前仓库产物通过 verifyArtifacts 全部检查', () => {
  const r = verifier.verifyArtifacts({
    pkg: readJson('package.json'),
    lock: readJson('package-lock.json'),
    npmrc: readText('.npmrc'),
  });
  assert.equal(r.ok, true, `应全部通过，实际失败项=${JSON.stringify(r.checks.filter((c) => !c.ok))}`);
});

test('联网/浏览器项未验证时整体为 UNVERIFIED，不得输出 OK=true 或退出 0', () => {
  const proc = spawnSync(process.execPath,
    [path.join(ROOT, 'scripts/tools/verify_pw_migration.cjs')],
    { cwd: ROOT, encoding: 'utf8' });
  assert.notEqual(proc.status, 0, `待验证状态不应判通过\n${proc.stdout}${proc.stderr}`);
  assert.match(proc.stdout, /UNVERIFIED=true/);
  assert.doesNotMatch(proc.stdout, /(?:^|\t)OK=true/);
});
