'use strict';
// Ticket #26 — 离线可执行的迁移验证接缝。
// 校验外部行为：版本一致性、integrity/registry、安装脚本隔离、浏览器解析判定。
// 需网络的 npm ci 与真实浏览器启动标记为 SKIP（待干净联网环境验证），不编造结果。
const fs = require('fs');
const path = require('path');

const EXACT_STABLE_RE = /^\d+\.\d+\.\d+$/;
const SHA512_RE = /^sha512-[A-Za-z0-9+/=]+$/;
const OFFICIAL_REGISTRY = 'https://registry.npmjs.org/';
const INSTALL_HOOKS = ['preinstall', 'install', 'postinstall', 'prepare'];

/** 纯函数：对给定产物做检查，不触碰文件系统。返回 {ok, checks, networkItems}。 */
function verifyArtifacts({ pkg, lock, npmrc }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: !!ok, detail });
  const want = pkg && pkg.dependencies && pkg.dependencies['playwright-core'];

  add('EXACT_STABLE_VERSION', EXACT_STABLE_RE.test(String(want == null ? '' : want)), `playwright-core=${want}`);
  add('PRIVATE_PACKAGE', !!(pkg && pkg.private === true), 'private=true');
  add('NO_FULL_PLAYWRIGHT', !(pkg && pkg.dependencies && pkg.dependencies.playwright), '未依赖完整 playwright(alpha)');
  add('NO_INSTALL_SCRIPTS', !!pkg && INSTALL_HOOKS.every((h) => !(pkg.scripts && pkg.scripts[h])), '无 pre/install/postinstall/prepare 钩子');

  add('LOCKFILE_V3', !!(lock && lock.lockfileVersion === 3), `lockfileVersion=${lock && lock.lockfileVersion}`);
  const rootDep = lock && lock.packages && lock.packages[''] && lock.packages[''].dependencies;
  add('LOCK_MANIFEST_VERSION', !!(rootDep && rootDep['playwright-core'] === want), `lock.root=${rootDep && rootDep['playwright-core']}`);

  const entry = lock && lock.packages && lock.packages['node_modules/playwright-core'];
  add('LOCK_ENTRY_PRESENT', !!entry, '存在 node_modules/playwright-core 锁条目');
  add('LOCK_VERSION_MATCH', !!(entry && entry.version === want), `entry.version=${entry && entry.version}`);
  add('INTEGRITY_SHA512', !!(entry && SHA512_RE.test(String(entry.integrity == null ? '' : entry.integrity))), `integrity=${entry && entry.integrity}`);
  add('OFFICIAL_REGISTRY', !!(entry && String(entry.resolved || '').startsWith(OFFICIAL_REGISTRY)), `resolved=${entry && entry.resolved}`);
  const keys = lock && lock.packages ? Object.keys(lock.packages).sort() : [];
  add('ZERO_TRANSITIVE_DEPS', keys.length === 2 && keys[0] === '' && keys[1] === 'node_modules/playwright-core', `packages=${keys.join(',')}`);

  add('NPMRC_OFFICIAL_REGISTRY', /^registry=https:\/\/registry\.npmjs\.org\/?$/m.test(String(npmrc || '')), 'registry 指向官方源');
  add('NPMRC_IGNORE_SCRIPTS', /^ignore-scripts=true$/m.test(String(npmrc || '')), 'ignore-scripts=true');

  const networkItems = [
    { id: 'NPM_CI_CLEAN_CLONE', status: 'SKIP', reason: '需干净联网环境执行 npm ci（本环境禁止联网/安装）' },
    { id: 'CHROME_PATH_LAUNCH', status: 'SKIP', reason: '需真实 Chrome 二进制，离线不可启动' },
    { id: 'CHROMIUM_FALLBACK_LAUNCH', status: 'SKIP', reason: '需先联网 npx playwright-core install chromium' },
  ];
  const offlineOk = checks.every((c) => c.ok);
  const pending = networkItems.filter((n) => n.status !== 'PASS').map((n) => n.id);
  const verified = offlineOk && pending.length === 0;
  return {
    ok: offlineOk,
    verified,
    status: verified ? 'VERIFIED' : 'UNVERIFIED',
    pending,
    checks,
    networkItems,
  };
}

function loadFrom(dir) {
  return {
    pkg: JSON.parse(fs.readFileSync(path.join(dir, 'package.json'), 'utf8')),
    lock: JSON.parse(fs.readFileSync(path.join(dir, 'package-lock.json'), 'utf8')),
    npmrc: fs.readFileSync(path.join(dir, '.npmrc'), 'utf8'),
  };
}

module.exports = { verifyArtifacts, loadFrom };

if (require.main === module) {
  const arg = process.argv.find((a) => a.startsWith('--dir='));
  const dir = arg ? path.resolve(arg.slice('--dir='.length)) : path.resolve(__dirname, '../..');
  let r;
  try {
    r = verifyArtifacts(loadFrom(dir));
  } catch (e) {
    console.error(`ERROR\t${e.code || 'LOAD_FAIL'}\t${e.message}`);
    process.exit(2);
  }
  let fails = 0;
  for (const c of r.checks) {
    console.log(`${c.ok ? 'PASS' : 'FAIL'}\t${c.id}\t${c.detail}`);
    if (!c.ok) fails++;
  }
  for (const n of r.networkItems) console.log(`${n.status}\t${n.id}\t${n.reason}`);
  const skipped = r.networkItems.filter((n) => n.status === 'SKIP').length;
  console.log(`RESULT\tFAIL=${fails}\tSKIP=${skipped}\tOFFLINE_PASS=${r.ok}\tOK=${r.verified}\tUNVERIFIED=${!r.verified}\tSTATUS=${r.status}`);
  // 0=全部验证通过；1=离线检查失败；2=输入错误；3=核心项待联网/真实浏览器验证。
  process.exit(fails ? 1 : (r.verified ? 0 : 3));
}
