#!/usr/bin/env node
/**
 * 跨语言 state 文件锁 + 原子写（Node 侧，协议与 state_lock.py 一致）。
 *
 * 锁协议：
 *   - 锁目录 <target>.lockdir，mkdir 成功即持锁（原子，跨语言通用）。
 *   - 陈旧判定：锁目录 mtime 距今 > STALE_MS 视为死锁并清理。
 *   - 等待上限 TIMEOUT_MS，超时抛错，禁止静默覆盖。
 *   - owner.json 仅辅助信息，不参与持锁判定。
 * 原子写：写同目录临时文件 -> fsync -> renameSync 覆盖目标。
 */
const fs = require('fs');
const path = require('path');

const TIMEOUT_MS = 60000;
const STALE_MS = 30000;
const RETRY_MS = 200;

function sleepSync(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

function acquire(targetPath, opts) {
  const timeout = (opts && opts.timeoutMs) || TIMEOUT_MS;
  const stale = (opts && opts.staleMs) || STALE_MS;
  const lockDir = targetPath + '.lockdir';
  const ownerPath = path.join(lockDir, 'owner.json');
  const deadline = Date.now() + timeout;

  while (true) {
    let got = false;
    try { fs.mkdirSync(lockDir); got = true; }
    catch (e) { if (e.code !== 'EEXIST') throw e; }

    if (got) {
      const owner = {
        pid: process.pid,
        at: new Date().toISOString(),
        nonce: Math.random().toString(36).slice(2),
      };
      try { fs.writeFileSync(ownerPath, JSON.stringify(owner)); }
      catch (e) { try { fs.rmdirSync(lockDir); } catch (_) {} throw e; }
      return { lockDir, ownerPath, owner };
    }

    // 陈旧锁清理：以锁目录 mtime 为准，避免 owner 尚未写入时的竞态误删。
    try {
      const age = Date.now() - fs.statSync(lockDir).mtimeMs;
      if (age > stale) {
        try { fs.unlinkSync(ownerPath); } catch (_) {}
        try { fs.rmdirSync(lockDir); } catch (_) {}
        continue;
      }
    } catch (_) {}

    if (Date.now() >= deadline) {
      throw new Error('acquire state lock timeout: ' + lockDir);
    }
    sleepSync(RETRY_MS);
  }
}

function release(lock) {
  try { fs.unlinkSync(lock.ownerPath); } catch (_) {}
  try { fs.rmdirSync(lock.lockDir); } catch (_) {}
}

function atomicWrite(targetPath, obj) {
  const tmp = targetPath + '.tmp.' + process.pid + '.' + Date.now();
  fs.writeFileSync(tmp, JSON.stringify(obj, null, 2), 'utf8');
  const fd = fs.openSync(tmp, 'r+');
  try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  fs.renameSync(tmp, targetPath);
}

function withLock(targetPath, fn, opts) {
  const lock = acquire(targetPath, opts);
  try { return fn(); } finally { release(lock); }
}

module.exports = { acquire, release, atomicWrite, withLock };
