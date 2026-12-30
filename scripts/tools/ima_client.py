#!/usr/bin/env python3
"""IMA OpenAPI 轻量客户端，供新增脚本复用。

抽取自 scripts/tools/list_uncat_root.py 的 call()：cursor 分页、limit=50、
1.2 秒间隔、200001/220021 重试 3 次。存量脚本一律不改动。

凭据与运行路径只从环境变量读取；仓库内不保存凭据值。离线检查不 import 本模块。
"""
import json
import os
import random
import subprocess
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
NODE = os.environ.get("IMA_NODE", "node")
API = os.environ.get("IMA_API_CJS")
CONFIG = os.environ.get("IMA_CONFIG", str(REPO_ROOT / "scripts/monitor/config.json"))
STATE = os.environ.get("IMA_STATE")
RETRY_CODES = (200001, 220021)
TELEMETRY = Path(os.environ.get(
    "IMA_TELEMETRY", str(REPO_ROOT / "data/telemetry/ratelimit.jsonl")
)).expanduser()


def _telemetry(method, code, attempt, msg=''):
    """只观测，不改行为：记录限流/重试事件，用于 14 天后定 budget。"""
    try:
        TELEMETRY.parent.mkdir(parents=True, exist_ok=True)
        rec = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S'), 'method': method,
               'code': code, 'attempt': attempt, 'msg': str(msg)[:80]}
        with open(TELEMETRY, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass


def _parse_err(out):
    """ima_api.cjs 失败时把 JSON 写 stderr 并 exit 1（见其 :200-214）。
    原实现只读 stdout，真实错误码因此被压成 retry_exhausted。"""
    for stream in (out.stdout or '', out.stderr or ''):
        s = stream.strip()
        if not s or '{' not in s:
            continue
        try:
            d = json.loads(s[s.find('{'):s.rfind('}') + 1])
        except Exception:
            continue
        if isinstance(d, dict) and d.get('code') not in (None, 0):
            return d.get('code'), d.get('msg', '')
    return None, ''


def _credential(env_value, env_path, default_name):
    value = os.environ.get(env_value)
    if value:
        return value.strip()
    path = Path(os.environ.get(env_path, str(Path.home() / '.config' / 'ima' / default_name))).expanduser()
    return path.read_text(encoding='utf-8').strip()


def opts():
    """Return credentials from env or external files; never embed them in code."""
    cid = _credential('IMA_CLIENT_ID', 'IMA_CLIENT_ID_PATH', 'client_id')
    ak = _credential('IMA_API_KEY', 'IMA_API_KEY_PATH', 'api_key')
    return json.dumps({'clientId': cid, 'apiKey': ak})


def call(method, body, retry=3):
    """返回 data 字典；失败时带 _err / _msg。"""
    if not API:
        raise RuntimeError('IMA_API_CJS is required for online calls; see config/credentials.example.env')
    api = Path(API).expanduser()
    if not api.exists():
        raise RuntimeError(f'IMA_API_CJS does not exist: {api}')
    o = opts()
    last = (None, '')
    for attempt in range(retry + 1):
        out = subprocess.run(
            [NODE, str(api), method, json.dumps(body, ensure_ascii=False), o],
            capture_output=True, text=True, encoding='utf-8', timeout=120)
        time.sleep(1.2)
        d = None
        if (out.stdout or '').strip():
            try:
                s = out.stdout
                d = json.loads(s[s.find('{'):s.rfind('}') + 1])
            except Exception:
                d = None
        if not isinstance(d, dict):
            code, msg = _parse_err(out)
            if code is None:
                # 实测：apiPath 不存在时 ima_api.cjs 打印空 body 且 rc=0（不抛错）。
                # 空 body + rc=0 无法当成成功，也不能重试——重试只会重复 4 次空响应。
                if (out.returncode or 0) == 0 and not (out.stdout or '').strip():
                    _telemetry(method, 'empty_response', attempt, 'rc=0 len=0')
                    return {'_err': 'empty_response',
                            '_msg': f'{method} 返回空 body 且 rc=0', 'knowledge_list': []}
                time.sleep(2)
                continue
            last = (code, msg)
            if code in RETRY_CODES:
                _telemetry(method, code, attempt, msg)
                time.sleep(3)
                continue
            return {'_err': code, '_msg': msg, 'knowledge_list': []}
        if d.get('code') == 0:
            return d.get('data', {}) or {}
        if d.get('code') in RETRY_CODES:
            _telemetry(method, d.get('code'), attempt, d.get('msg', ''))
            time.sleep(3)
            continue
        return {'_err': d.get('code'), '_msg': d.get('msg'), 'knowledge_list': []}
    _telemetry(method, 'retry_exhausted', retry, last[1])
    return {'_err': last[0] or 'retry_exhausted', '_msg': last[1],
            'knowledge_list': []}


def call_once(api_cjs, method, body, node=None, opts_json=None, timeout=120):
    """单次节点调用（不重试、不休眠），供统一写入网关自行做退避/预算。

    返回原始响应 {'code':..., 'msg':..., 'data':...}（code==0 为成功）；
    调用/解析失败返回 {'_err': <code 或标签>, '_msg': ...}。
    """
    api = Path(api_cjs).expanduser()
    if not api.exists():
        raise RuntimeError(f'IMA_API_CJS does not exist: {api}')
    o = opts_json if opts_json is not None else opts()
    out = subprocess.run(
        [node or NODE, str(api), method, json.dumps(body, ensure_ascii=False), o],
        capture_output=True, text=True, encoding='utf-8', timeout=timeout)
    d = None
    if (out.stdout or '').strip():
        try:
            s = out.stdout
            d = json.loads(s[s.find('{'):s.rfind('}') + 1])
        except Exception:
            d = None
    if isinstance(d, dict):
        return d
    code, msg = _parse_err(out)
    if code is not None:
        return {'_err': code, '_msg': msg}
    if (out.returncode or 0) == 0 and not (out.stdout or '').strip():
        return {'_err': 'empty_response', '_msg': f'{method} 返回空 body 且 rc=0'}
    return {'_err': 'bad_response',
            '_msg': ((out.stderr or out.stdout or '')[-200:]).strip()}


class Pacer:
    """全局最小间隔闸：所有调用方共享，request start 间隔 >= min_interval 秒。

    用于并发只读脚本，避免短时间突发触发 200001。time.monotonic 单调时钟，
    锁内只计算下次可发时间，锁外 sleep，不阻塞其他线程取号。
    """

    def __init__(self, min_interval):
        self.min_interval = float(min_interval)
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self):
        with self._lock:
            now = time.monotonic()
            at = max(now, self._next_at)
            self._next_at = at + self.min_interval
        if at > now:
            time.sleep(at - now)


def call_paced(method, body, api_cjs, pacer=None, *, node=None, opts_json=None,
               timeout=120, tries=6, backoff_base=5.0, jitter=1.5,
               retry_codes=RETRY_CODES, sleep=None, rand=None):
    """单次只读调用 + 全局限速 + 限流指数退避抖动。

    返回 (result, attempts, rate_limited)：
      - result：成功为 data 字典（可能为空），失败为 {'_err': code, '_msg': ...}
      - attempts：实际尝试次数
      - rate_limited：是否曾命中限流码
    sleep/rand 可注入，便于离线单测；无 pacer 时不限制间隔。
    """
    sleep = sleep or time.sleep
    rand = rand or (lambda: random.uniform(0, jitter))
    retry_codes = tuple(retry_codes)
    last = {'_err': 'retry_exhausted', '_msg': ''}
    rate_limited = False
    for attempt in range(1, tries + 1):
        if pacer is not None:
            pacer.wait()
        result = call_once(api_cjs, method, body, node=node,
                           opts_json=opts_json, timeout=timeout)
        code = result.get('code')
        err = result.get('_err')
        hit = code in retry_codes or err in retry_codes
        if hit:
            rate_limited = True
            last = result
            if attempt < tries:
                sleep(backoff_base * (2 ** (attempt - 1)) + rand())
                continue
            return last, attempt, True
        if err is not None and err != 'bad_response':
            # 非限流的确定性错误（empty_response / api 报错）不重试。
            return result, attempt, rate_limited
        if err == 'bad_response' and attempt < tries:
            last = result
            sleep(2)
            continue
        return result, attempt, rate_limited
    return last, tries, rate_limited


def list_folder(kb, folder=None, max_pages=300, non_folder_only=True):
    """列举一个目录下全部条目，自动 cursor 翻页。返回 (items, err)。"""
    folder = folder or kb
    items, cur, err = [], '', None
    for _ in range(max_pages):
        body = {'cursor': cur, 'limit': 50,
                'knowledge_base_id': kb, 'folder_id': folder}
        data = call('openapi/wiki/v1/get_knowledge_list', body)
        if data.get('_err'):
            err = '%s:%s' % (data['_err'], data.get('_msg', ''))
            break
        lst = data.get('knowledge_list', [])
        for x in lst:
            if non_folder_only and str(x.get('media_type')) == '99':
                continue
            items.append(x)
        if data.get('is_end', True) or not data.get('next_cursor'):
            break
        cur = data['next_cursor']
    return items, err


def uncat_kb():
    """未分类库 ID 一律从 config 读，禁止写死。"""
    path = Path(CONFIG).expanduser()
    return json.loads(path.read_text(encoding='utf-8'))['knowledge_base']['kb_id']


def load_state():
    """Read the external reorg state nominated by IMA_STATE."""
    if not STATE:
        raise RuntimeError('IMA_STATE is required for online checks; see config/credentials.example.env')
    return json.loads(Path(STATE).expanduser().read_text(encoding='utf-8'))
