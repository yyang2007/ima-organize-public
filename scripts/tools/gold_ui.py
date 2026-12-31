#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
用途：生成盲标标注台（单文件 HTML，离线可用，零 API 调用）
只读：读 data/gold/gold_60_blind.csv + data/gold/folders_<date>.json
写入：data/gold/标注台.html（覆盖生成）
用法：python scripts/tools/gold_ui.py [YYYYMMDD]
说明：HTML 内嵌的只有「序号 + 标题 + 155 个目录名」，不含任何规则预测，
      保证盲标；进度存 localStorage，可关掉重开续填。
"""
import csv, json, sys
from pathlib import Path

ROOT = Path(r'<repo_root>')
GOLD = ROOT / 'data' / 'gold'


def main():
    """位置参数 day 保持兼容；其余可选，供 holdout 批次复用同一套标注台。"""
    argv = sys.argv[1:]
    day = argv[0] if argv and not argv[0].startswith('-') else '20261213'
    blind_name, out_name, store, dl = 'gold_60_blind.csv', '标注台.html', 'gold60', 'gold_60_blind.csv'
    sink = 'http://127.0.0.1:18080/save'
    for i, x in enumerate(argv):
        if x == '--blind' and i + 1 < len(argv):
            blind_name = argv[i + 1]
        elif x == '--out' and i + 1 < len(argv):
            out_name = argv[i + 1]
        elif x == '--store' and i + 1 < len(argv):
            store = argv[i + 1]
        elif x == '--download' and i + 1 < len(argv):
            dl = argv[i + 1]
        elif x == '--sink' and i + 1 < len(argv):
            sink = argv[i + 1]

    tree_raw = json.loads((GOLD / f'folders_{day}.json').read_text(encoding='utf-8'))
    folders = tree_raw['folders']
    tree = {}
    for key in folders:
        a, b = key.split('||', 1)
        tree.setdefault(a, []).append(b)
    for a in tree:
        tree[a].sort()

    rows = list(csv.DictReader(open(GOLD / blind_name, encoding='utf-8-sig')))
    items = [{'no': r['序号'], 'title': r['标题']} for r in rows]

    html = TPL.replace('__HASH__', tree_raw['folders_hash']) \
              .replace('__STORE__', store) \
              .replace('__DL__', dl)               .replace('__SINK__', sink) \
              .replace('__ITEMS__', json.dumps(items, ensure_ascii=False)) \
              .replace('__TREE__', json.dumps(tree, ensure_ascii=False))
    out = GOLD / out_name
    out.write_text(html, encoding='utf-8')
    print(f'生成 {out}  条目 {len(items)}  分组 {len(tree)}  二级夹 {sum(len(v) for v in tree.values())}  store={store}')


TPL = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>金标准盲标 · 60 条</title>
<style>
  :root{
    --bg:#fbfaf7; --card:#fff; --line:#e6e2d9; --ink:#1f2328; --mute:#6b7280;
    --accent:#2f6f5e; --accent-soft:#e8f2ee; --warn:#b45309; --warn-soft:#fdf3e3;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);
    font:15px/1.6 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
  header{position:sticky;top:0;z-index:10;background:rgba(251,250,247,.94);
    backdrop-filter:blur(8px);border-bottom:1px solid var(--line);padding:14px 20px}
  .bar{display:flex;align-items:center;gap:16px;flex-wrap:wrap;max-width:960px;margin:0 auto}
  h1{font-size:16px;margin:0;font-weight:650;letter-spacing:.2px}
  .prog{flex:1;min-width:180px;height:6px;background:#eee9df;border-radius:3px;overflow:hidden}
  .prog>i{display:block;height:100%;width:0;background:var(--accent);transition:width .18s}
  .stat{font-variant-numeric:tabular-nums;color:var(--mute);font-size:13px}
  button{font:inherit;cursor:pointer;border-radius:8px;border:1px solid var(--line);
    background:#fff;padding:6px 12px;transition:.12s}
  button:hover{border-color:#c9c2b4}
  button.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
  button.primary:hover{filter:brightness(1.06)}
  main{max-width:960px;margin:0 auto;padding:18px 20px 120px}
  .tip{background:var(--accent-soft);border-radius:10px;padding:12px 14px;font-size:13.5px;
    color:#245048;margin-bottom:16px}
  .tip b{font-weight:650}
  .card{background:var(--card);border:1px solid var(--line);border-radius:12px;
    padding:14px 16px;margin-bottom:10px;transition:.15s}
  .card.done{border-color:#cfe3da;background:#fcfdfc}
  .card.focus{box-shadow:0 0 0 3px var(--accent-soft);border-color:var(--accent)}
  .top{display:flex;gap:10px;align-items:baseline}
  .no{font:12px/1 ui-monospace,Menlo,monospace;color:var(--mute);
    background:#f4f1ea;border-radius:5px;padding:4px 6px;flex:none}
  .title{font-weight:520;word-break:break-word}
  .opts{display:flex;gap:6px;flex-wrap:wrap;margin-top:11px;align-items:center}
  .opt{min-width:40px;text-align:center;padding:6px 9px;border-radius:8px;font-size:14px}
  .opt.on{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:650}
  .opt.q.on{background:var(--warn);border-color:var(--warn)}
  .sub{margin-left:6px;flex:1;min-width:180px;font:inherit;font-size:13.5px;
    padding:6px 9px;border-radius:8px;border:1px solid var(--line);background:#fff;color:var(--ink)}
  .note{margin-top:8px;width:100%;font:inherit;font-size:13px;padding:6px 9px;
    border-radius:8px;border:1px solid var(--line);background:#fff;color:var(--ink);display:none}
  .card.focus .note{display:block}
  footer{position:fixed;bottom:0;left:0;right:0;background:rgba(251,250,247,.96);
    backdrop-filter:blur(8px);border-top:1px solid var(--line);padding:12px 20px}
  .fbar{max-width:960px;margin:0 auto;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
  .fbar .sp{flex:1}
  .hint{font-size:12.5px;color:var(--mute)}
  kbd{font:12px ui-monospace,monospace;background:#f4f1ea;border:1px solid var(--line);
    border-radius:4px;padding:1px 5px}
  @media(prefers-color-scheme:dark){
    :root{--bg:#16181a;--card:#1d2023;--line:#2f3438;--ink:#e8e6e1;--mute:#9aa0a6;
      --accent:#4f9c85;--accent-soft:#1f2f2b;--warn:#d08b3a;--warn-soft:#2e2419}
    header{background:rgba(22,24,26,.94)} footer{background:rgba(22,24,26,.96)}
    .no{background:#24282b} .prog{background:#24282b} button{background:#1d2023}
  }
</style>
</head>
<body>
<header>
  <div class="bar">
    <h1>金标准盲标 · 60 条</h1>
    <div class="prog"><i id="pi"></i></div>
    <div class="stat" id="st">0 / 60</div>
    <button onclick="jumpNext()">跳到下一条未标</button>
  </div>
</header>

<main>
  <div class="tip">
    <b>只凭标题判断它属于哪个一级夹</b>，拿不准就点 <b>?</b>（这个比例正是要测的上限，不是失败）。
    二级夹可留空；想填就选，选项已按一级过滤。<br>
    快捷键：<kbd>1</kbd>–<kbd>7</kbd> 选一级 · <kbd>0</kbd> 标 ? · <kbd>↑</kbd><kbd>↓</kbd> 移动
  </div>
  <div id="list"></div>
</main>

<footer>
  <div class="fbar" id="banner" style="display:none;border-radius:8px;padding:8px 12px;
    font-size:13.5px;margin-bottom:10px"></div>
  <div class="fbar">
    <button class="primary" onclick="saveFile()">保存到文件（推荐）</button>
    <button onclick="exportCsv()">下载 CSV</button>
    <button onclick="copyCsv()">复制到剪贴板</button>
    <button onclick="showCsv()">显示 CSV 文本</button>
    <div class="sp"></div>
    <div class="hint" id="hint">进度自动保存在本机浏览器</div>
    <button onclick="resetAll()">清空重填</button>
  </div>
  <div class="fbar" style="margin-top:10px;display:none" id="csvwrap">
    <textarea id="csvbox" readonly spellcheck="false"
      style="width:100%;height:120px;font:12px ui-monospace,monospace;border-radius:8px;
      border:1px solid var(--line);padding:8px;background:#fff;color:var(--ink)"></textarea>
  </div>
</footer>

<script>
const ITEMS = __ITEMS__;
const TREE  = __TREE__;
const HASH  = "__HASH__";
const L1 = Object.keys(TREE).sort();
const KEY = "__STORE__:" + HASH;
let state = JSON.parse(localStorage.getItem(KEY) || "{}");
let focus = 0;

const list = document.getElementById("list");
function save(){ localStorage.setItem(KEY, JSON.stringify(state)); paint(); }

function initials(){ return L1.map(s => s.replace(/^([①-⑦]).*/, "$1")); }

function build(){
  const ini = initials();
  list.innerHTML = ITEMS.map((it, i) => {
    const s = state[it.no] || {};
    const opts = L1.map((name, j) =>
      `<button class="opt${s.l1===name?' on':''}" data-i="${i}" data-v="${name}"
        onclick="pick(${i},'${name}')">${ini[j]}</button>`).join("");
    return `<div class="card" id="c${i}" data-i="${i}">
      <div class="top"><span class="no">${it.no}</span><span class="title">${esc(it.title)}</span></div>
      <div class="opts">${opts}
        <button class="opt q${s.l1==='?'?' on':''}" data-i="${i}" onclick="pick(${i},'?')">?</button>
        <input class="sub" id="s${i}" list="dl${i}" placeholder="二级夹（可留空）"
          value="${esc(s.l2||'')}" onchange="setL2(${i},this.value)">
        <datalist id="dl${i}">${(TREE[s.l1]||[]).map(x=>`<option value="${esc(x)}">`).join("")}</datalist>
      </div>
      <input class="note" placeholder="备注（可选）" value="${esc(s.note||'')}"
        onchange="setNote(${i},this.value)">
    </div>`;
  }).join("");
}

function esc(s){ return String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

function pick(i, v){
  const no = ITEMS[i].no;
  const prev = (state[no] || {}).l1 || "";
  const nv = (prev === v && v !== '?') ? '' : v;
  state[no] = state[no] || {};
  state[no].l1 = nv;
  if (nv !== prev) state[no].l2 = "";   // 换一级必须清掉旧二级，避免串夹
  save(); build();                       // 重建以刷新高亮与二级 datalist
  if (nv) nextUnmarked(i); else setFocus(i);
}
function setL2(i,v){ const no=ITEMS[i].no; state[no]=state[no]||{}; state[no].l2=v; save(); }
function setNote(i,v){ const no=ITEMS[i].no; state[no]=state[no]||{}; state[no].note=v; save(); }

function nextUnmarked(from){
  for (let k = 1; k <= ITEMS.length; k++){
    const j = (from + k) % ITEMS.length;
    if (!(state[ITEMS[j].no]||{}).l1){ setFocus(j); return; }
  }
}
function jumpNext(){ nextUnmarked(focus - 1); }

function setFocus(i){
  focus = Math.max(0, Math.min(ITEMS.length - 1, i));
  document.querySelectorAll(".card").forEach(c => c.classList.remove("focus"));
  const c = document.getElementById("c" + focus);
  if (c){ c.classList.add("focus"); c.scrollIntoView({block:"center", behavior:"smooth"}); }
}

function paint(){
  const done = ITEMS.filter(it => (state[it.no]||{}).l1).length;
  document.getElementById("st").textContent = done + " / " + ITEMS.length;
  document.getElementById("pi").style.width = (done / ITEMS.length * 100) + "%";
  document.querySelectorAll(".card").forEach((c, i) => {
    c.classList.toggle("done", !!(state[ITEMS[i].no]||{}).l1);
  });
  const q = ITEMS.filter(it => (state[it.no]||{}).l1 === '?').length;
  document.getElementById("hint").textContent =
    done === ITEMS.length ? `已全部标完 · ? 共 ${q} 条（${(q/ITEMS.length*100).toFixed(0)}%）`
                          : `还剩 ${ITEMS.length - done} 条 · 进度已保存`;
}

function csvText(){
  const head = "序号,标题,一级夹(填①-⑦),二级夹(可留空/写不确定),备注";
  const q = s => '"' + String(s==null?"":s).replace(/"/g,'""') + '"';
  const lines = ITEMS.map(it => {
    const s = state[it.no] || {};
    return [q(it.no), q(it.title), q(s.l1||''), q(s.l2||''), q(s.note||'')].join(",");
  });
  return "\ufeff" + [head, ...lines].join("\r\n");
}
function exportCsv(){
  const done = ITEMS.filter(it => (state[it.no]||{}).l1).length;
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([csvText()], {type:"text/csv;charset=utf-8"}));
  a.download = "__DL__"; a.click();
  setTimeout(()=>URL.revokeObjectURL(a.href), 5000);
  banner("已触发下载；若 Downloads 里没有文件，改用「保存到文件」", true);
}
async function copyCsv(){
  const txt = csvText().replace(/^\ufeff/, "");
  try{
    await navigator.clipboard.writeText(txt);
    banner("已复制到剪贴板（" + txt.split("\n").length + " 行）", true);
  }catch(e){
    // 沙箱 iframe 里 clipboard / alert 都可能被禁，退回「文本框 + 手动 Ctrl+C」
    showCsv();
    banner("剪贴板不可用（" + (e.message || e) + "）；已展开文本框，全选 Ctrl+C 即可", false);
  }
}
function showCsv(){
  const w = document.getElementById("csvwrap"), t = document.getElementById("csvbox");
  t.value = csvText().replace(/^\ufeff/, "");
  w.style.display = w.style.display === "none" ? "block" : "none";
  if (w.style.display === "block"){ t.focus(); t.select(); }
}
const SINK = "__SINK__";

function banner(msg, ok){
  const b = document.getElementById("banner");
  b.style.display = "block";
  b.textContent = msg;
  b.style.background = ok ? "var(--accent-soft)" : "var(--warn-soft)";
  b.style.color = ok ? "#245048" : "var(--warn)";
}

async function saveFile(){
  const txt = csvText();
  banner("正在保存…", true);
  try{
    const r = await fetch(SINK, {method:"POST",
      headers:{"Content-Type":"text/plain;charset=utf-8"}, body:txt});
    const j = await r.json();
    if (j.ok) banner(`已保存 ${j.rows} 条 → ${j.path}（备份 ${j.backup}）`, true);
    else { banner("保存被拒：" + j.error + "；已展开文本框，可手动复制", false); showCsv(); }
  }catch(e){
    try{   // 回读被 CSP 拦时退化为 no-cors，仍然把内容送出去
      await fetch(SINK, {method:"POST", mode:"no-cors",
        headers:{"Content-Type":"text/plain"}, body:txt});
      banner("已发送（回读被拦），回对话确认是否落盘", true);
    }catch(e2){
      banner("保存失败：" + (e.message || e) + "；已展开文本框，请手动复制", false);
      showCsv();
    }
  }
}

let resetArmed = false;
function resetAll(){
  // 沙箱 iframe 里 confirm 会被静默吞掉，改「再点一次确认」
  if (!resetArmed){
    resetArmed = true;
    banner("再点一次「清空重填」确认清空（5 秒内有效）", false);
    setTimeout(() => { resetArmed = false; }, 5000);
    return;
  }
  resetArmed = false;
  state = {}; save(); build(); setFocus(0);
  banner("已清空", true);
}

document.addEventListener("keydown", e => {
  if (e.target.tagName === "INPUT" && e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
  const ini = initials();
  if (e.key >= "1" && e.key <= "7" && +e.key <= L1.length){ pick(focus, L1[+e.key - 1]); e.preventDefault(); }
  else if (e.key === "0"){ pick(focus, '?'); e.preventDefault(); }
  else if (e.key === "ArrowDown" || e.key === "j"){ setFocus(focus + 1); e.preventDefault(); }
  else if (e.key === "ArrowUp" || e.key === "i"){ setFocus(focus - 1); e.preventDefault(); }
});

build(); paint(); setFocus(0);
</script>
</body>
</html>'''

if __name__ == '__main__':
    main()
