'use strict';
// Ticket #26 — 浏览器解析：优先 CHROME_PATH，未设置则回退 Playwright 自带 Chromium。
// 纯决策模块：不加载 playwright-core、不启动浏览器，可完全离线测试。
// CHROME_PATH 已设置但文件不存在时失败关闭（PW_CHROME_MISSING），不静默回退到某个机器路径。
const fs = require('fs');

const DEFAULT_ARGS = ['--no-sandbox'];

/**
 * 决定浏览器模式。
 * @param {{chromePath?:string, exists?:(p:string)=>boolean}} opts
 * @returns {{mode:'chrome'|'chromium', executablePath?:string, error?:string, chromePath?:string}}
 */
function decideBrowser(opts = {}) {
  const cp = typeof opts.chromePath === 'string' ? opts.chromePath.trim() : '';
  const exists = typeof opts.exists === 'function' ? opts.exists : fs.existsSync;
  if (cp) {
    if (!exists(cp)) {
      return { mode: 'chrome', error: 'PW_CHROME_MISSING', chromePath: cp, executablePath: undefined };
    }
    return { mode: 'chrome', chromePath: cp, executablePath: cp };
  }
  return { mode: 'chromium', executablePath: undefined };
}

/** 产出可直接传给 chromium.launch() 的选项；缺失 CHROME_PATH 时抛错。 */
function resolveLaunchOptions(opts = {}) {
  const d = decideBrowser(opts);
  if (d.error) {
    const e = new Error(`CHROME_PATH 指定的文件不存在：${d.chromePath}`);
    e.code = d.error;
    throw e;
  }
  const out = { headless: false, args: DEFAULT_ARGS.slice() };
  if (d.executablePath) out.executablePath = d.executablePath;
  return out;
}

/** 读取环境变量的便捷封装，便于现有脚本迁移后调用。 */
function fromEnv(env = process.env, exists) {
  return decideBrowser({ chromePath: env && env.CHROME_PATH ? env.CHROME_PATH : '', exists });
}

module.exports = { decideBrowser, resolveLaunchOptions, fromEnv, DEFAULT_ARGS };

// CLI: node scripts/tools/pw_browser.cjs --resolve
// 打印决策 JSON；退出码 0=可用（chrome/chromium），3=CHROME_PATH 缺失。
if (require.main === module) {
  const d = fromEnv(process.env);
  console.log(JSON.stringify(d, null, 2));
  process.exit(d.error ? 3 : 0);
}
