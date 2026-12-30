#!/usr/bin/env python3
"""Adapter：官方 OpenAPI（经 node ima_api.cjs 子进程）。

覆盖 OpenAPI 独有的能力：
- 在线态查询 get_media_info()；
- 通用调用 raw_call()/call()：任何 OpenAPI 方法（含 move_knowledge / import_urls
  等写方法）都可透传，只做子进程调用与响应规范化，不做业务判断、不写台账；
  写入必须由 write_gateway 统一编排（预算、退避、台账）。
- search_knowledge()：按关键词搜一个库（OpenAPI 认 ima_kb_* 编号）。
- opts_json()/telemetry 回调：供调用方复用凭据串、保留限流重试埋点（只观测，
  回调异常不影响调用结果）。
列表/删除一律走内部 adapter。OpenAPI 认 ima_kb_* 编号与 media_id；
client_id/api_key 作为依赖从外部传入。

路径与凭据全部延迟解析，import 期不读环境变量也不读凭据文件：
- node 脚本：环境变量 IMA_API_CJS，缺省 ~/.workbuddy/skills/ima-skills/ima_api.cjs
- 凭据：构造参数 client_id/api_key > 环境变量 IMA_CLIENT_ID/IMA_API_KEY
  > 文件路径 IMA_CLIENT_ID_PATH/IMA_API_KEY_PATH（缺省 ~/.config/ima/{client_id,api_key}）
- node 可执行文件：环境变量 IMA_NODE，缺省 node
"""
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .model import ImaError, MediaInfo

RATE_CODES = (200001, 220021)
GET_MEDIA_INFO = "openapi/wiki/v1/get_media_info"
SEARCH_KNOWLEDGE = "openapi/wiki/v1/search_knowledge"


def _api_cjs_from_env() -> Path:
    raw = os.environ.get("IMA_API_CJS")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".workbuddy" / "skills" / "ima-skills" / "ima_api.cjs"


def _credential(env_value: str, env_path: str, filename: str) -> str:
    value = os.environ.get(env_value)
    if value:
        return value.strip()
    raw = os.environ.get(env_path)
    path = Path(raw).expanduser() if raw else Path.home() / ".config" / "ima" / filename
    return path.read_text(encoding="utf-8").strip()


class OpenApi:
    def __init__(self, *, api_cjs: Optional[str] = None, client_id: Optional[str] = None,
                 api_key: Optional[str] = None, retries: int = 4,
                 sleep: Callable[[float], None] = time.sleep,
                 run: Callable[..., Any] = subprocess.run,
                 node: Optional[str] = None,
                 telemetry: Optional[Callable[[Dict[str, Any]], None]] = None):
        self._api = str(Path(api_cjs).expanduser()) if api_cjs is not None else str(_api_cjs_from_env())
        self._client_id = client_id
        self._api_key = api_key
        self._retries = retries
        self._sleep = sleep
        self._run = run
        self._node = node or os.environ.get("IMA_NODE", "node")
        self._telemetry = telemetry

    def _opts(self) -> str:
        cid = self._client_id if self._client_id is not None else _credential(
            "IMA_CLIENT_ID", "IMA_CLIENT_ID_PATH", "client_id")
        ak = self._api_key if self._api_key is not None else _credential(
            "IMA_API_KEY", "IMA_API_KEY_PATH", "api_key")
        return json.dumps({"clientId": cid, "apiKey": ak})

    def opts_json(self) -> str:
        """凭据 JSON 串（供调用方像旧 opts() 一样复用/容错）。"""
        return self._opts()

    def _emit(self, method: str, code: Any, attempt: int, msg: str = "") -> None:
        """限流/重试埋点：只观测，回调异常不影响调用结果。"""
        if self._telemetry is None:
            return
        try:
            self._telemetry({"method": method, "code": code, "attempt": attempt,
                             "msg": str(msg or "")[:80]})
        except Exception:
            pass

    def _invoke(self, method: str, body: Dict[str, Any]) -> Dict[str, Any]:
        try:
            out = self._run(
                [self._node, self._api, method, json.dumps(body, ensure_ascii=False), self._opts()],
                capture_output=True, text=True, encoding="utf-8", timeout=120)
        except Exception as e:  # 子进程超时/启动失败按空响应处理，由调用循环决定是否重试
            return {"code": None, "msg": f"subprocess_error: {e!r}"}
        text = (out.stdout or "").strip()
        if "{" in text:
            try:
                d = json.loads(text[text.find("{"):text.rfind("}") + 1])
                if isinstance(d, dict):
                    return d
            except ValueError:
                pass
        return {"code": None, "msg": "empty_response"}

    @staticmethod
    def _parse_err(out: Any) -> tuple:
        """从 stdout/stderr 中取 JSON 错误体（ima_api.cjs 失败时写 stderr 并 exit 1）。"""
        for stream in (getattr(out, "stdout", "") or "", getattr(out, "stderr", "") or ""):
            s = stream.strip()
            if not s or "{" not in s:
                continue
            try:
                d = json.loads(s[s.find("{"):s.rfind("}") + 1])
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("code") not in (None, 0):
                return d.get("code"), str(d.get("msg") or "")
        return None, ""

    def raw_call(self, method: str, body: Dict[str, Any], *, opts_json: Optional[str] = None,
                 timeout: Optional[float] = None) -> Dict[str, Any]:
        """通用单次调用：不重试、不休眠，返回规范化后的原始响应。

        成功或业务失败（code != 0）都原样返回服务端字典 {'code','msg','data',...}；
        调用/解析失败返回 {'_err': <code 或标签>, '_msg': ...}（标签与旧 call_once 一致：
        empty_response / bad_response）。脚本路径不存在时抛 ImaError。
        是否重试、预算、退避由调用方决定（写路径必须经 write_gateway）。
        """
        api = Path(self._api)
        if not api.exists():
            raise ImaError(f"IMA_API_CJS does not exist: {api}")
        opts = opts_json if opts_json is not None else self._opts()
        try:
            out = self._run(
                [self._node, str(api), method, json.dumps(body, ensure_ascii=False), opts],
                capture_output=True, text=True, encoding="utf-8",
                timeout=timeout if timeout is not None else 120)
        except Exception as e:  # 子进程超时/启动失败按调用失败返回，由调用方决定是否重试
            return {"_err": "bad_response", "_msg": f"subprocess_error: {e!r}"}
        text = (getattr(out, "stdout", "") or "").strip()
        if text:
            try:
                d = json.loads(text[text.find("{"):text.rfind("}") + 1])
                if isinstance(d, dict):
                    return d
            except ValueError:
                pass
        code, msg = self._parse_err(out)
        if code is not None:
            return {"_err": code, "_msg": msg}
        if (getattr(out, "returncode", 0) or 0) == 0 and not text:
            return {"_err": "empty_response", "_msg": f"{method} 返回空 body 且 rc=0"}
        return {"_err": "bad_response",
                "_msg": ((getattr(out, "stderr", "") or text or "")[-200:]).strip()}

    def call(self, method: str, body: Dict[str, Any], *,
             retries: Optional[int] = None) -> Dict[str, Any]:
        """带限流重试的通用调用：成功返回 data 字典，失败抛 ImaError。

        只对限流码 200001/220021 与传输类失败（bad_response）退避重试；
        empty_response、其他业务码、重试耗尽都直接抛 ImaError（带 code）。
        """
        n = self._retries if retries is None else int(retries)
        last_code: Any = None
        last_msg = ""
        for attempt in range(max(0, n) + 1):
            d = self.raw_call(method, body)
            if "_err" in d:
                err, msg = d.get("_err"), str(d.get("_msg") or "")
                if err == "empty_response":
                    self._emit(method, "empty_response", attempt, msg)
                    raise ImaError(f"{method} 返回空 body 且 rc=0", code=err)
                rate_err = str(err) in {str(c) for c in RATE_CODES}
                retryable = rate_err or err == "bad_response"
                if rate_err:
                    self._emit(method, err, attempt, msg)
                if retryable and attempt < n:
                    last_code, last_msg = err, msg
                    self._sleep(3 + attempt * 2)
                    continue
                if retryable:
                    self._emit(method, "retry_exhausted", n, msg)
                raise ImaError(f"{method} 失败: {err} {msg}".strip(), code=err)
            code = d.get("code")
            msg = str(d.get("msg") or "")
            if code == 0:
                data = d.get("data")
                return data if isinstance(data, dict) else {}
            last_code, last_msg = code, msg
            if code in RATE_CODES:
                self._emit(method, code, attempt, msg)
                if attempt < n:
                    self._sleep(3 + attempt * 2)
                    continue
                self._emit(method, "retry_exhausted", n, msg)
            raise ImaError(f"{method} 失败 code={code} msg={msg}".strip(), code=code)
        raise ImaError(f"{method} 重试耗尽 code={last_code} msg={last_msg}".strip(),
                       code=last_code)

    def search_knowledge(self, kb: str, query: str, cursor: str = "", *,
                         retries: Optional[int] = None) -> Dict[str, Any]:
        """搜一个库（kb 为 OpenAPI 编号 ima_kb_*），返回 data 字典（info_list 等）。"""
        return self.call(SEARCH_KNOWLEDGE, {
            "query": query, "cursor": cursor, "knowledge_base_id": kb,
        }, retries=retries)

    def get_media_info(self, media_id: str) -> MediaInfo:
        """单条在线态查询。code==0 在线；220030 已删除；200001/220021 退避重试。"""
        last: Dict[str, Any] = {}
        for attempt in range(self._retries + 1):
            d = self._invoke(GET_MEDIA_INFO, {"media_id": media_id})
            last = d
            code = d.get("code")
            if code == 0:
                return MediaInfo(media_id, 0, str(d.get("msg") or ""), d.get("data") or {})
            if code in RATE_CODES and attempt < self._retries:
                self._sleep(3 + attempt * 2)
                continue
            if code is None and attempt < self._retries:
                self._sleep(2)
                continue
            return MediaInfo(media_id, code if isinstance(code, int) else None,
                             str(d.get("msg") or ""), {})
        return MediaInfo(media_id, last.get("code") if isinstance(last.get("code"), int) else None,
                         str(last.get("msg") or "retry_exhausted"), {})
