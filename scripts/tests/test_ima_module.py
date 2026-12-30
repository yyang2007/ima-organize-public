#!/usr/bin/env python3
"""ima module interface tests（离线：假 adapter、假 post、假 runner；不联网、不读凭据）。

Run: python -m unittest scripts.tests.test_ima_module -v
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import ima  # noqa: E402
from ima import Ima, ImaError  # noqa: E402


# 拼接构造假 openapi id：避免被 check_hardcoded_kb 当成真实 kb_id 硬编码
FAKE_OPENAPI_ID = "ima_kb_" + "fake0001"


def _resp(stdout="", stderr="", rc=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=rc)


class FakeReader:
    def __init__(self, kbs=None, pages=None):
        self.kbs = kbs or []
        self.pages = pages or {}
        self.calls = []

    def list_kbs(self):
        return self.kbs

    def list_page(self, kb, folder_id, cursor="", limit=50):
        self.calls.append((kb, folder_id, cursor, limit))
        return self.pages[(folder_id, cursor)]


class FakeWriter:
    def __init__(self, respond):
        self.respond = respond
        self.batches = []

    def del_batch(self, kb, media_ids):
        self.batches.append(list(media_ids))
        return self.respond(kb, list(media_ids))


def _all_zero(kb, ids):
    return 200, {"code": 0, "msg": "ok",
                 "results": {m: {"media_id": m, "ret_code": 0} for m in ids}}


class KnowledgeBasesTest(unittest.TestCase):
    def test_maps_internal_and_openapi_by_name(self):
        kb_name = "④ 后端架构与基础设施"
        reader = FakeReader(kbs=[
            {"id": "7513095580709218", "basic_info": {"name": kb_name}},
            {"id": "", "basic_info": {"name": "坏条目"}},
        ])
        client = Ima(reader=reader, openapi_ids={kb_name: FAKE_OPENAPI_ID})
        out = client.knowledge_bases()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].internal_id, "7513095580709218")
        self.assertEqual(out[0].openapi_id, FAKE_OPENAPI_ID)

    def test_missing_reader_raises(self):
        with self.assertRaises(ImaError):
            Ima().knowledge_bases()


class ListFolderTest(unittest.TestCase):
    def setUp(self):
        self.pages = {
            ("f1", ""): {"knowledge_list": [
                {"media_id": "m1", "title": "T1", "media_type": 14, "parent_folder_id": "f1"}],
                "total_size": "3", "is_end": False, "next_cursor": "c1"},
            ("f1", "c1"): {"knowledge_list": [
                {"media_id": "folder_9", "title": "子夹", "media_type": 99,
                 "folder_info": {"folder_id": "folder_9", "file_number": "7"}},
                {"media_id": "m2", "title": "T2", "media_type": "14"}],
                "total_size": "3", "is_end": True},
        }
        self.reader = FakeReader(pages=self.pages)

    def test_paginates_until_is_end_and_normalizes(self):
        listing = Ima(reader=self.reader).list_folder("7513095580709218", "f1")
        self.assertEqual(listing.pages, 2)
        self.assertEqual(listing.total, 3)
        self.assertEqual([i.media_id for i in listing.items], ["m1", "folder_9", "m2"])
        self.assertEqual(listing.items[0].parent_folder_id, "f1")
        self.assertEqual(listing.items[0].media_type, 14)
        self.assertTrue(listing.items[1].is_folder)
        self.assertEqual(listing.items[1].folder_id, "folder_9")
        self.assertEqual(listing.items[1].file_number, 7)
        self.assertFalse(listing.items[2].is_folder)
        self.assertEqual([c[2] for c in self.reader.calls], ["", "c1"])

    def test_stops_when_next_cursor_empty(self):
        self.pages[("f1", "")]["next_cursor"] = ""
        listing = Ima(reader=self.reader).list_folder("kb", "f1")
        self.assertEqual(listing.pages, 1)
        self.assertEqual(len(self.reader.calls), 1)

    def test_entry_without_media_id_raises(self):
        self.pages[("f1", "")] = {"knowledge_list": [{"title": "无 id"}], "is_end": True}
        with self.assertRaises(ImaError):
            Ima(reader=self.reader).list_folder("kb", "f1")


class DeleteTest(unittest.TestCase):
    def test_empty_ids_ok_and_no_calls(self):
        w = FakeWriter(_all_zero)
        rep = Ima(writer=w).delete("kb", [])
        self.assertTrue(rep.ok)
        self.assertEqual(w.batches, [])

    def test_chunks_at_19(self):
        ids = ["id%02d" % i for i in range(40)]
        w = FakeWriter(_all_zero)
        rep = Ima(writer=w).delete("kb", ids)
        self.assertEqual([len(b) for b in w.batches], [19, 19, 2])
        self.assertTrue(rep.ok)
        self.assertEqual(list(rep.succeeded), ids)
        self.assertEqual(rep.failed, ())
        self.assertEqual(rep.errors, ())

    def test_already_gone_is_not_ok(self):
        def respond(kb, batch):
            res = {}
            for m in batch:
                rc = 500010 if m == "gone" else 0
                res[m] = {"media_id": m, "ret_code": rc}
            return 200, {"code": 0, "results": res}
        rep = Ima(writer=FakeWriter(respond)).delete("kb", ["a", "gone", "b"])
        self.assertFalse(rep.ok)
        self.assertEqual(list(rep.absent), ["gone"])
        self.assertEqual(list(rep.succeeded), ["a", "b"])
        self.assertEqual(list(rep.failed), [])

    def test_batch_error_stops_following_chunks(self):
        def respond(kb, batch):
            return 500, {"code": 500, "msg": "boom"}
        w = FakeWriter(respond)
        ids = ["id%02d" % i for i in range(45)]
        rep = Ima(writer=w).delete("kb", ids)
        self.assertFalse(rep.ok)
        self.assertEqual(len(w.batches), 1)
        self.assertEqual(len(rep.errors), 1)
        self.assertEqual(rep.errors[0]["http"], 500)
        self.assertEqual(len(rep.missing), 45)

    def test_missing_result_marks_batch_error(self):
        def respond(kb, batch):
            res = {}
            for m in batch:
                if m != "b2":
                    res[m] = {"media_id": m, "ret_code": 0}
            return 200, {"code": 0, "results": res}
        rep = Ima(writer=FakeWriter(respond)).delete("kb", ["b1", "b2", "b3"])
        self.assertFalse(rep.ok)
        self.assertEqual(list(rep.missing), ["b2"])
        self.assertEqual(rep.errors[0]["covered"], 2)

    def test_transport_error_captured(self):
        def respond(kb, batch):
            raise ImaError("network down")
        rep = Ima(writer=FakeWriter(respond)).delete("kb", ["b1"])
        self.assertFalse(rep.ok)
        self.assertIn("network down", rep.errors[0]["error"])
        self.assertEqual(list(rep.missing), ["b1"])

    def test_rejects_bad_input(self):
        w = FakeWriter(_all_zero)
        with self.assertRaises(ValueError):
            Ima(writer=w).delete("kb", ["a", "a"])
        with self.assertRaises(ValueError):
            Ima(writer=w).delete("kb", ["a"], chunk_size=20)
        with self.assertRaises(ValueError):
            Ima(writer=w).delete("kb", ["a"], workers=0)

    def test_workers_parallel_keeps_request_order(self):
        ids = ["id%02d" % i for i in range(40)]
        w = FakeWriter(_all_zero)
        rep = Ima(writer=w).delete("kb", ids, workers=4)
        self.assertTrue(rep.ok)
        self.assertEqual(list(rep.outcomes), ids)
        self.assertEqual(sorted(len(b) for b in w.batches), [2, 19, 19])


class OpenApiTest(unittest.TestCase):
    def _openapi(self, outputs):
        calls = []
        sleep = []

        def run(args, **kw):
            calls.append(args)
            return outputs[min(len(calls) - 1, len(outputs) - 1)]

        oa = ima.OpenApi(client_id="cid", api_key="ak", retries=3,
                         sleep=sleep.append, run=run)
        return oa, calls, sleep

    def test_retries_rate_code_then_ok(self):
        oa, calls, sleep = self._openapi([
            _resp(json.dumps({"code": 200001, "msg": "rate"})),
            _resp(json.dumps({"code": 0, "msg": "ok", "data": {"media_id": "m1"}})),
        ])
        info = oa.get_media_info("m1")
        self.assertTrue(info.ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleep, [3])
        self.assertIn("get_media_info", calls[0][2])

    def test_paths_default_to_home_relative(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("IMA_API_CJS", "IMA_NODE", "IMA_CLIENT_ID", "IMA_API_KEY",
                            "IMA_CLIENT_ID_PATH", "IMA_API_KEY_PATH")}
        with mock.patch.dict(os.environ, env, clear=True):
            oa = ima.OpenApi(client_id="cid", api_key="ak")
            self.assertEqual(Path(oa._api),
                             Path.home() / ".workbuddy" / "skills" / "ima-skills" / "ima_api.cjs")
            self.assertEqual(oa._node, "node")

    def test_env_overrides_script_node_and_credentials(self):
        fake_api = str(Path(tempfile.gettempdir()) / "x" / "ima_api.cjs")
        env = {"IMA_API_CJS": fake_api, "IMA_NODE": "/usr/bin/node",
               "IMA_CLIENT_ID": "env-cid", "IMA_API_KEY": "env-ak"}
        with mock.patch.dict(os.environ, env, clear=False):
            oa = ima.OpenApi()
            self.assertEqual(oa._api, fake_api)
            self.assertEqual(oa._node, "/usr/bin/node")
            self.assertEqual(json.loads(oa._opts()), {"clientId": "env-cid", "apiKey": "env-ak"})

    def test_deleted_not_retried(self):
        oa, calls, _ = self._openapi([_resp(json.dumps({"code": 220030, "msg": "gone"}))])
        info = oa.get_media_info("m1")
        self.assertFalse(info.ok)
        self.assertEqual(info.code, 220030)
        self.assertEqual(len(calls), 1)


class InternalReaderTest(unittest.TestCase):
    def test_retries_then_parses(self):
        seen, sleeps = [], []
        seq = [
            (200, {"code": 500, "msg": "err"}),
            (200, {"code": 0, "knowledge_list": [{"media_id": "a", "media_type": 1}],
                   "total_size": "1", "is_end": True}),
        ]

        def post(headers, path, body, timeout):
            seen.append(body)
            return seq[min(len(seen) - 1, len(seq) - 1)]

        r = ima.InternalReader({"x-ima-cookie": "IMA-TOKEN=1"}, retries=2, backoff=0.5,
                               sleep=sleeps.append, post=post)
        page = r.list_page("7513095580709218", "folder_1")
        self.assertEqual(page["code"], 0)
        self.assertEqual(sleeps, [0.5])
        self.assertEqual(seen[0]["knowledge_base_id"], "7513095580709218")
        self.assertEqual(seen[0]["folder_id"], "folder_1")

    def test_raises_after_exhausted(self):
        def post(headers, path, body, timeout):
            return 200, {"code": 1, "msg": "no"}

        r = ima.InternalReader({"x-ima-cookie": "IMA-TOKEN=1"}, retries=1,
                               sleep=lambda s: None, post=post)
        with self.assertRaises(ImaError):
            r.list_page("kb", "")

    def test_list_kbs_flattens_groups(self):
        def post(headers, path, body, timeout):
            return 200, {"code": 0, "results": [
                {"is_end": True, "next_cursor": "",
                 "knowledge_base_list": [{"id": "1", "basic_info": {"name": "A"}},
                                        {"id": "2", "basic_info": {"name": "B"}}]}]}

        r = ima.InternalReader({"x-ima-cookie": "IMA-TOKEN=1"}, sleep=lambda s: None, post=post)
        kbs = r.list_kbs()
        self.assertEqual([k["id"] for k in kbs], ["1", "2"])


class AuthTest(unittest.TestCase):
    def test_load_filters_and_dedupes_then_select(self):
        lines = [
            {"headers": {"X-IMA-Cookie": "other=1"}},
            {"headers": {"x-ima-cookie": "IMA-TOKEN=aa", "x-ima-bkn": "b"}},
            {"headers": {"x-ima-cookie": "IMA-TOKEN=aa", "x-ima-bkn": "b"}},
            {"headers": {"X-IMA-Cookie": "IMA-TOKEN=bb"}},
        ]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "requests.log"
            p.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
            cands = ima.load_captured_headers(p)
        self.assertEqual([c.get("x-ima-cookie") for c in cands],
                         ["IMA-TOKEN=aa", "IMA-TOKEN=bb"])
        picked = ima.select_headers(cands, lambda h: h.get("x-ima-cookie") == "IMA-TOKEN=bb")
        self.assertEqual(picked["x-ima-cookie"], "IMA-TOKEN=bb")
        with self.assertRaises(ImaError):
            ima.select_headers(cands, lambda h: False)


class OpenApiRawCallTest(unittest.TestCase):
    """通用 OpenAPI 单次调用：规范化返回、脚本缺失、错误体与空响应标签。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.api = Path(self.tmp.name) / "ima_api.cjs"
        self.api.write_text("// stub\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _oa(self, outs, **kw):
        calls = []

        def run(args, **kwargs):
            calls.append((args, kwargs))
            return outs[min(len(calls) - 1, len(outs) - 1)]

        oa = ima.OpenApi(api_cjs=str(self.api), client_id="cid", api_key="ak", run=run, **kw)
        return oa, calls

    def test_raw_call_returns_parsed_response_and_passes_args(self):
        payload = {"code": 0, "msg": "ok", "data": {"results": {"u": {"ret_code": 0}}}}
        oa, calls = self._oa([_resp(json.dumps(payload))], node="/usr/bin/node")
        out = oa.raw_call("openapi/wiki/v1/import_urls", {"urls": ["u"]})
        self.assertEqual(out, payload)
        args, kw = calls[0]
        self.assertEqual(args[0], "/usr/bin/node")
        self.assertEqual(args[2], "openapi/wiki/v1/import_urls")
        self.assertEqual(json.loads(args[3]), {"urls": ["u"]})
        self.assertEqual(json.loads(args[4]), {"clientId": "cid", "apiKey": "ak"})
        self.assertEqual(kw["timeout"], 120)

    def test_business_error_is_returned_not_raised(self):
        oa, calls = self._oa([_resp(json.dumps({"code": 50002, "msg": "denied"}))])
        out = oa.raw_call("openapi/wiki/v1/move_knowledge", {"infos": []})
        self.assertEqual(out["code"], 50002)
        self.assertEqual(len(calls), 1)

    def test_raw_call_honours_opts_json_and_timeout(self):
        oa, calls = self._oa([_resp(json.dumps({"code": 0, "data": {}}))])
        oa.raw_call("m", {}, opts_json="{}", timeout=7)
        self.assertEqual(calls[0][0][4], "{}")
        self.assertEqual(calls[0][1]["timeout"], 7)

    def test_missing_script_raises(self):
        oa = ima.OpenApi(api_cjs=str(Path(self.tmp.name) / "nope.cjs"),
                         client_id="cid", api_key="ak")
        with self.assertRaises(ImaError):
            oa.raw_call("m", {})

    def test_stderr_error_code_becomes_err(self):
        oa, _ = self._oa([_resp("", json.dumps({"code": 220021, "msg": "rate"}), rc=1)])
        self.assertEqual(oa.raw_call("m", {}), {"_err": 220021, "_msg": "rate"})

    def test_empty_body_rc0_is_empty_response(self):
        oa, _ = self._oa([_resp("", "", rc=0)])
        out = oa.raw_call("m", {})
        self.assertEqual(out["_err"], "empty_response")

    def test_bad_output_is_bad_response(self):
        oa, _ = self._oa([_resp("not json", "boom", rc=1)])
        out = oa.raw_call("m", {})
        self.assertEqual(out["_err"], "bad_response")
        self.assertIn("boom", out["_msg"])

    def test_subprocess_exception_is_bad_response(self):
        def run(*a, **kw):
            raise OSError("node missing")

        oa = ima.OpenApi(api_cjs=str(self.api), client_id="cid", api_key="ak", run=run)
        out = oa.raw_call("m", {})
        self.assertEqual(out["_err"], "bad_response")
        self.assertIn("node missing", out["_msg"])


class OpenApiCallTest(unittest.TestCase):
    """带限流重试的通用 OpenAPI 调用：成功返回 data，失败抛 ImaError。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.api = Path(self.tmp.name) / "ima_api.cjs"
        self.api.write_text("// stub\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _oa(self, outs, retries=3):
        calls, sleeps = [], []

        def run(args, **kwargs):
            calls.append(args)
            return outs[min(len(calls) - 1, len(outs) - 1)]

        oa = ima.OpenApi(api_cjs=str(self.api), client_id="cid", api_key="ak",
                         retries=retries, sleep=sleeps.append, run=run)
        return oa, calls, sleeps

    def test_retries_rate_code_then_returns_data(self):
        oa, calls, sleeps = self._oa([
            _resp(json.dumps({"code": 200001, "msg": "rate"})),
            _resp(json.dumps({"code": 0, "msg": "ok", "data": {"info_list": [{"media_id": "m1"}]}})),
        ])
        data = oa.call("openapi/wiki/v1/search_knowledge", {"query": "q"})
        self.assertEqual(data, {"info_list": [{"media_id": "m1"}]})
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [3])

    def test_retry_exhausted_raises_with_code(self):
        oa, calls, sleeps = self._oa(
            [_resp(json.dumps({"code": 220021, "msg": "rate"}))], retries=1)
        with self.assertRaises(ImaError) as cm:
            oa.call("m", {})
        self.assertEqual(cm.exception.code, 220021)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [3])

    def test_non_rate_business_code_not_retried(self):
        oa, calls, sleeps = self._oa([_resp(json.dumps({"code": 220030, "msg": "gone"}))])
        with self.assertRaises(ImaError) as cm:
            oa.call("m", {})
        self.assertEqual(cm.exception.code, 220030)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

    def test_bad_response_retried_then_ok(self):
        oa, calls, sleeps = self._oa([
            _resp("junk", "boom", rc=1),
            _resp(json.dumps({"code": 0, "data": {"k": "v"}})),
        ], retries=1)
        self.assertEqual(oa.call("m", {}), {"k": "v"})
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [3])

    def test_empty_response_not_retried(self):
        oa, calls, sleeps = self._oa([_resp("", "", rc=0)])
        with self.assertRaises(ImaError) as cm:
            oa.call("m", {})
        self.assertEqual(cm.exception.code, "empty_response")
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

    def test_search_knowledge_builds_expected_body(self):
        oa, calls, _ = self._oa([_resp(json.dumps({"code": 0, "data": {"info_list": []}}))])
        self.assertEqual(oa.search_knowledge(FAKE_OPENAPI_ID, "标题", "c1"), {"info_list": []})
        self.assertEqual(json.loads(calls[0][3]), {
            "query": "标题", "cursor": "c1", "knowledge_base_id": FAKE_OPENAPI_ID})

    def test_telemetry_records_rate_retry_and_exhaustion(self):
        events, sleeps = [], []

        def run(args, **kwargs):
            return _resp(json.dumps({"code": 220021, "msg": "rate"}))

        oa = ima.OpenApi(api_cjs=str(self.api), client_id="cid", api_key="ak",
                         retries=1, sleep=sleeps.append, run=run, telemetry=events.append)
        with self.assertRaises(ImaError):
            oa.call("m", {})
        self.assertEqual([(e["code"], e["attempt"]) for e in events],
                         [(220021, 0), (220021, 1), ("retry_exhausted", 1)])
        self.assertEqual(events[0]["method"], "m")

    def test_telemetry_records_empty_response_and_ignores_bad_callback(self):
        events = []

        def run(args, **kwargs):
            return _resp("", "", rc=0)

        oa = ima.OpenApi(api_cjs=str(self.api), client_id="cid", api_key="ak",
                         retries=2, sleep=lambda s: None, run=run, telemetry=events.append)
        with self.assertRaises(ImaError):
            oa.call("m", {})
        self.assertEqual([e["code"] for e in events], ["empty_response"])

        oa2 = ima.OpenApi(api_cjs=str(self.api), client_id="cid", api_key="ak",
                          retries=0, sleep=lambda s: None,
                          run=lambda *a, **k: _resp(json.dumps({"code": 0, "data": {"k": 1}})),
                          telemetry=lambda rec: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertEqual(oa2.call("m", {}), {"k": 1})

    def test_opts_json_reuses_credentials(self):
        oa = ima.OpenApi(api_cjs=str(self.api), client_id="cid", api_key="ak")
        self.assertEqual(json.loads(oa.opts_json()), {"clientId": "cid", "apiKey": "ak"})


class FakeSearchOpenApi:
    def __init__(self, pages=None, error=None):
        self.pages = pages or {}
        self.error = error
        self.calls = []

    def search_knowledge(self, kb, query, cursor=""):
        self.calls.append((kb, query, cursor))
        if self.error is not None:
            raise self.error
        return self.pages[cursor]


class SearchTest(unittest.TestCase):
    """facade search：OpenAPI 编号换算、自动翻页、规范化与游标保护。"""

    def test_paginates_and_normalizes_hits(self):
        api = FakeSearchOpenApi({
            "": {"info_list": [
                {"media_id": "m1", "title": "甲", "media_type": 14,
                 "parent_folder_id": "folder_1", "highlight_content": "片段"},
                {"media_id": "folder_9", "title": "夹", "media_type": 99}],
                "total_size": "3", "is_end": False, "next_cursor": "c1"},
            "c1": {"info_list": [{"media_id": "m2", "title": "乙"}], "is_end": True},
        })
        kb = "7513095580709218"
        res = Ima(openapi=api, openapi_ids={kb: FAKE_OPENAPI_ID}).search(kb, "甲")
        self.assertEqual(res.pages, 2)
        self.assertEqual(res.total, 3)
        self.assertEqual([h.media_id for h in res.items], ["m1", "folder_9", "m2"])
        self.assertEqual(res.items[0].title, "甲")
        self.assertEqual(res.items[0].media_type, 14)
        self.assertEqual(res.items[0].parent_folder_id, "folder_1")
        self.assertEqual(res.items[0].highlight_content, "片段")
        self.assertEqual(res.items[0].raw["media_id"], "m1")
        self.assertFalse(res.items[0].is_folder)
        self.assertTrue(res.items[1].is_folder)
        self.assertEqual(api.calls, [
            (FAKE_OPENAPI_ID, "甲", ""), (FAKE_OPENAPI_ID, "甲", "c1")])

    def test_resolves_openapi_id_through_kb_names(self):
        kb_name = "④ 后端架构与基础设施"
        kb = "7513095580709218"
        reader = FakeReader(kbs=[{"id": kb, "basic_info": {"name": kb_name}}])
        api = FakeSearchOpenApi({"": {"info_list": [], "is_end": True}})
        Ima(reader=reader, openapi=api, openapi_ids={kb_name: FAKE_OPENAPI_ID}).search(kb, "q")
        self.assertEqual(api.calls[0][0], FAKE_OPENAPI_ID)

    def test_missing_openapi_mapping_raises(self):
        kb_name = "④ 后端架构与基础设施"
        reader = FakeReader(kbs=[{"id": "7513095580709218", "basic_info": {"name": kb_name}}])
        api = FakeSearchOpenApi({"": {"info_list": [], "is_end": True}})
        with self.assertRaises(ImaError) as cm:
            Ima(reader=reader, openapi=api).search("7513095580709218", "q")
        self.assertIn("缺 OpenAPI 编号映射", str(cm.exception))

    def test_empty_query_rejected(self):
        api = FakeSearchOpenApi({"": {"info_list": [], "is_end": True}})
        client = Ima(openapi=api, openapi_ids={"kb": FAKE_OPENAPI_ID})
        with self.assertRaises(ValueError):
            client.search("kb", "  ")
        self.assertEqual(api.calls, [])

    def test_missing_openapi_adapter_raises(self):
        with self.assertRaises(ImaError):
            Ima().search("kb", "q")

    def test_repeated_cursor_raises(self):
        api = FakeSearchOpenApi({
            "": {"info_list": [], "is_end": False, "next_cursor": "c1"},
            "c1": {"info_list": [], "is_end": False, "next_cursor": "c1"},
        })
        with self.assertRaises(ImaError) as cm:
            Ima(openapi=api, openapi_ids={"kb": FAKE_OPENAPI_ID}).search("kb", "q")
        self.assertIn("游标重复", str(cm.exception))

    def test_page_limit_raises(self):
        api = FakeSearchOpenApi({
            "": {"info_list": [], "is_end": False, "next_cursor": "c1"},
            "c1": {"info_list": [], "is_end": True},
        })
        with self.assertRaises(ImaError):
            Ima(openapi=api, openapi_ids={"kb": FAKE_OPENAPI_ID}).search("kb", "q", max_pages=1)

    def test_hit_without_media_id_raises(self):
        api = FakeSearchOpenApi({"": {"info_list": [{"title": "无 id"}], "is_end": True}})
        with self.assertRaises(ImaError):
            Ima(openapi=api, openapi_ids={"kb": FAKE_OPENAPI_ID}).search("kb", "q")

    def test_adapter_error_propagates(self):
        api = FakeSearchOpenApi(error=ImaError("search down", code=500))
        with self.assertRaises(ImaError) as cm:
            Ima(openapi=api, openapi_ids={"kb": FAKE_OPENAPI_ID}).search("kb", "q")
        self.assertEqual(cm.exception.code, 500)


class FakeRawOpenApi:
    def __init__(self, out=None):
        self.out = out if out is not None else {"code": 0, "msg": "ok", "data": {}}
        self.calls = []

    def raw_call(self, method, body, *, opts_json=None, timeout=None):
        self.calls.append((method, body, opts_json, timeout))
        return self.out


class OpenapiCallFacadeTest(unittest.TestCase):
    """facade openapi_call：通用透传（含写方法），不改写响应、不重试。"""

    def test_delegates_raw_method_and_body(self):
        api = FakeRawOpenApi({"code": 0, "data": {"move_results": {}}})
        out = Ima(openapi=api).openapi_call(
            "openapi/wiki/v1/move_knowledge", {"infos": [{"media_id": "m1"}]},
            opts_json="{}", timeout=30)
        self.assertEqual(out["data"], {"move_results": {}})
        self.assertEqual(api.calls, [(
            "openapi/wiki/v1/move_knowledge", {"infos": [{"media_id": "m1"}]}, "{}", 30)])

    def test_business_error_passthrough(self):
        api = FakeRawOpenApi({"code": 220021, "msg": "rate"})
        out = Ima(openapi=api).openapi_call("openapi/wiki/v1/import_urls", {"urls": []})
        self.assertEqual(out["code"], 220021)

    def test_missing_adapter_and_bad_input(self):
        with self.assertRaises(ImaError):
            Ima().openapi_call("m", {})
        with self.assertRaises(ValueError):
            Ima(openapi=FakeRawOpenApi()).openapi_call("", {})
        with self.assertRaises(ValueError):
            Ima(openapi=FakeRawOpenApi()).openapi_call("m", [])


if __name__ == "__main__":
    unittest.main()
