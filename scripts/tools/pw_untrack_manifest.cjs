'use strict';
// Ticket #26 — 停止跟踪 vendored 依赖：仅生成待确认清单 / dry-run。
// 本脚本从不执行 git rm、不删除任何本地文件；执行须在兼容验证通过后由人工逐项确认。
const fs = require('fs');
const path = require('path');
const { execFileSync } = require('child_process');

const ROOT = path.resolve(__dirname, '../..');
const VENDORED = '_pw_probe/node_modules';

function listTrackedVendored(root) {
  let out = '';
  try {
    out = execFileSync('git', ['ls-files', VENDORED], { cwd: root, encoding: 'utf8' });
  } catch (e) {
    return [];
  }
  return out.split('\n').map((s) => s.trim()).filter(Boolean);
}

function buildManifest(root, now = new Date()) {
  const files = listTrackedVendored(root);
  const lines = [
    '# 待人工确认：停止跟踪 vendored Playwright 依赖（DRY-RUN，本脚本未执行 git rm）',
    `# 生成时间：${now.toISOString()}`,
    `# 候选文件数（${VENDORED}）：${files.length}`,
    '# 前置条件：稳定版兼容验证通过（干净联网环境 npm ci + CHROME_PATH/Chromium 启动验证），并经人工逐项确认。',
    '# 确认后由人工自行执行（本脚本不执行）：',
    `#   git rm --cached -r ${VENDORED}`,
    '# 另需人工审查：_pw_probe/package.json 与 _pw_probe/package-lock.json（alpha 清单）如何退役。',
    '# 边界：不删除本地文件、不删除归档副本、不重写 Git 历史。',
    '',
    ...files.map((f) => `UNTRACK_CANDIDATE\t${f}`),
  ];
  return { files, text: lines.join('\n') + '\n' };
}

module.exports = { buildManifest, listTrackedVendored, VENDORED };

if (require.main === module) {
  const write = process.argv.includes('--write-manifest');
  const m = buildManifest(ROOT);
  process.stdout.write(m.text);
  if (write) {
    const out = path.join(ROOT, 'docs/evidence/ticket26-untrack-manifest.txt');
    fs.writeFileSync(out, m.text, 'utf8');
    console.log(`\n[DRY-RUN] 清单已写入（仅供人工确认，未执行任何 git rm）：${path.relative(ROOT, out)}`);
  } else {
    console.log('\n[DRY-RUN] 未写入文件。加 --write-manifest 生成待确认清单；本脚本从不执行 git rm。');
  }
  process.exit(0);
}
