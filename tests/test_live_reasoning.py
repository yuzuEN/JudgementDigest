# -*- coding: utf-8 -*-
"""
判決導讀的當場標註（backend/live_reasoning.py）：打開導讀 → POST 開始 → 背景標註 → GET 拿到結果。
用假的 Claude client，不呼叫 API、不花錢。
"""

import json
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from annotation.prompts_v6 import PROMPT_VERSION  # noqa: E402
from backend import live_reasoning  # noqa: E402
from backend.main import client_key, create_app  # noqa: E402
from backend.settings import Settings  # noqa: E402
from retrieval import build as retrieval_build  # noqa: E402
from tests.test_backend import build_artifacts  # noqa: E402

TARGET = re.compile(r"<待標段落>(.*?)</待標段落>", re.S)


class FakeClaude:
    """假的 anthropic.Anthropic()：每個論點單位都回傳一個 CONCL，引文取單位開頭 20 字（逐字，一定對得上）。
    fail_times：前幾次呼叫丟出例外（模擬網路錯誤）。"""

    def __init__(self, fail_times: int = 0):
        self.calls, self.fail_times = 0, fail_times
        self._lock = threading.Lock()
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kwargs):
        with self._lock:
            self.calls += 1
            n = self.calls
        if n <= self.fail_times:
            raise ConnectionError("模擬的網路錯誤")
        target = TARGET.search(kwargs["messages"][0]["content"]).group(1)
        quote = target.strip()[:20]
        body = {"analysis": "測試", "reasoning_present": True,
                "labels": [{"code": "CONCL", "quote": quote, "polarity": "有理由", "basis": None, "confidence": "high"}]}
        usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_creation_input_tokens=0,
                                cache_read_input_tokens=10000)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(body, ensure_ascii=False))],
                               usage=usage)


def reasoning_briefs(app, ids):
    """列表摘要用的 briefs：直接讀當場標註的快取（和 civil_service._attach_reasoning 同一個來源）。"""
    from backend import reasoning
    live = app.state.live
    with closing(sqlite3.connect(live.cases_db)) as con:
        court = dict(con.execute("SELECT id, court FROM sections"))
    return reasoning.briefs(live.guide_db, ids, lambda i: court.get(i, ""))


def live_settings(base: Path, **kw) -> Settings:
    return Settings(artifacts_dir=base, live_reasoning=True, live_dir=base / "live", **kw)


class LiveTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        build_artifacts(cls.base)
        with closing(sqlite3.connect(retrieval_build.artifact_dir(cls.base) / "cases.sqlite")) as con:
            cls.ids = [r[0] for r in con.execute(
                "SELECT s.id FROM sections s WHERE length(s.court) > 20 ORDER BY s.id LIMIT 3")]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def app(self, fake=None, name="live", **kw):
        """每個測試用自己的 live 資料夾，互不影響。"""
        settings = Settings(artifacts_dir=self.base, live_reasoning=True, live_dir=self.base / name, **kw)
        app = create_app(settings, live_client=fake or FakeClaude())
        return TestClient(app), app

    @staticmethod
    def live(app):
        return app.state.live


class TestLiveFlow(LiveTestCase):
    def test_guide_then_start_then_done(self):
        fake = FakeClaude()
        client, app = self.app(fake, name="flow", live_runs=3)
        cid = self.ids[0]
        g = client.get(f"/api/judgments/civil/{cid}/guide").json()
        self.assertEqual((g["reasoning"], g["reasoning_status"]), (None, "none"))

        r = client.post(f"/api/judgments/civil/{cid}/reasoning", headers={"X-Device-Id": "phone-aaaa-0001"}).json()
        self.assertEqual(r["status"], "pending")
        self.live(app).drain()

        r = client.get(f"/api/judgments/civil/{cid}/reasoning").json()
        self.assertEqual(r["status"], "done")
        self.assertEqual(r["reasoning"]["labeler"], f"llm-{PROMPT_VERSION}")
        self.assertTrue(all(i["label"] == "CONCL" for i in r["reasoning"]["items"]))
        g = client.get(f"/api/judgments/civil/{cid}/guide").json()
        self.assertEqual(g["reasoning_status"], "done")
        self.assertEqual(g["reasoning"], r["reasoning"])
        for it in g["reasoning"]["items"]:      # 引文對得回導讀段落（跨段時 parts 列出每一段的範圍）
            text = "".join(g["paragraphs"][x["paragraph"]]["text"][x["start"]:x["end"]] for x in it["parts"])
            self.assertEqual(text, it["quote"])

        # 每個論點單位 × 3 輪
        with closing(sqlite3.connect(self.base / "flow" / "annotation.sqlite")) as con:
            units = con.execute("SELECT COUNT(*) FROM paragraphs WHERE case_id = ?", (cid,)).fetchone()[0]
            cost = con.execute("SELECT cost FROM jobs WHERE case_id = ?", (cid,)).fetchone()[0]
        self.assertEqual(fake.calls, units * 3)
        self.assertGreater(cost, 0)

        # 已經標好的：再 POST 不會再呼叫 API
        calls = fake.calls
        self.assertEqual(client.post(f"/api/judgments/civil/{cid}/reasoning").json()["status"], "done")
        self.live(app).drain()
        self.assertEqual(fake.calls, calls)
        # 相似判決列表的摘要也帶上當場標註過的判決
        app.state.live and self.assertIn(cid, reasoning_briefs(app, [cid]))
        summary = client.get("/api/admin/live").json()
        self.assertEqual((summary["enabled"], summary["jobs"], summary["runs"]), (True, {"done": 1}, 3))

    def test_disabled_is_unavailable(self):
        client = TestClient(create_app(Settings(artifacts_dir=self.base)))
        cid = self.ids[0]
        self.assertEqual(client.get(f"/api/judgments/civil/{cid}/guide").json()["reasoning_status"], "unavailable")
        self.assertEqual(client.post(f"/api/judgments/civil/{cid}/reasoning").json()["status"], "unavailable")

    def test_no_api_key_is_unavailable(self):
        """開了 JD_LIVE_REASONING 但沒有 key：不啟用，也不會出錯。"""
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}):
            client = TestClient(create_app(live_settings(self.base)))
        self.assertEqual(client.post(f"/api/judgments/civil/{self.ids[0]}/reasoning").json()["status"], "unavailable")

    def test_unknown_case_is_404(self):
        client, _ = self.app(name="missing")
        self.assertEqual(client.post("/api/judgments/civil/99999999/reasoning").status_code, 404)


class TestLimits(LiveTestCase):
    def test_per_device_limit(self):
        """同一支手機每小時上限 1 件；換一支手機照樣可以（同一個 Wi-Fi 也不互相擋）。"""
        client, app = self.app(name="device", live_runs=1, live_per_user_hour=1)
        a, b = {"X-Device-Id": "phone-aaaa-0001"}, {"X-Device-Id": "phone-bbbb-0002"}
        self.assertEqual(client.post(f"/api/judgments/civil/{self.ids[0]}/reasoning", headers=a).json()["status"], "pending")
        self.assertEqual(client.post(f"/api/judgments/civil/{self.ids[1]}/reasoning", headers=a).json()["status"], "limited")
        self.assertEqual(client.post(f"/api/judgments/civil/{self.ids[1]}/reasoning", headers=b).json()["status"], "pending")
        self.live(app).drain()

    def test_daily_budget(self):
        """今天的估算花費到上限 → 不再開始新的；已經標好的照樣看得到。"""
        client, app = self.app(name="budget", live_runs=1, live_usd_per_day=0.000001)
        self.assertEqual(client.post(f"/api/judgments/civil/{self.ids[0]}/reasoning").json()["status"], "pending")
        self.live(app).drain()
        self.assertEqual(client.post(f"/api/judgments/civil/{self.ids[1]}/reasoning").json()["status"], "budget")
        self.assertEqual(client.get(f"/api/judgments/civil/{self.ids[0]}/reasoning").json()["status"], "done")

    def test_client_key(self):
        req = lambda h: SimpleNamespace(headers=h, client=SimpleNamespace(host="10.0.0.1"))   # noqa: E731
        self.assertEqual(client_key(req({"x-device-id": "phone-aaaa-0001"})), "device:phone-aaaa-0001")
        # 不合格式的裝置代號 → 用 Cloudflare 轉來的真實 IP，再來才是 X-Real-IP
        self.assertEqual(client_key(req({"x-device-id": "x", "cf-connecting-ip": "1.2.3.4", "x-real-ip": "5.6.7.8"})), "1.2.3.4")
        self.assertEqual(client_key(req({"x-real-ip": "5.6.7.8"})), "5.6.7.8")


class TestFailures(LiveTestCase):
    def test_failed_calls_then_retry_fills_missing(self):
        """呼叫一直失敗 → failed；再 POST 一次只補標沒標到的，成功後 done。"""
        fake = FakeClaude(fail_times=10 ** 6)
        client, app = self.app(fake, name="fail", live_runs=1)
        cid = self.ids[0]
        with mock.patch.object(live_reasoning.time, "sleep"):          # 不要真的等重試
            client.post(f"/api/judgments/civil/{cid}/reasoning")
            self.live(app).drain()
            self.assertEqual(client.get(f"/api/judgments/civil/{cid}/reasoning").json()["status"], "failed")
            self.assertEqual(client.get(f"/api/judgments/civil/{cid}/guide").json()["reasoning_status"], "failed")
            fake.fail_times = 0
            self.assertEqual(client.post(f"/api/judgments/civil/{cid}/reasoning").json()["status"], "pending")
            self.live(app).drain()
        self.assertEqual(client.get(f"/api/judgments/civil/{cid}/reasoning").json()["status"], "done")

    def test_restart_marks_pending_as_failed(self):
        """程序在標註途中結束：重新啟動時把 pending 改成 failed，使用者再打開就會補標。"""
        live_dir = self.base / "restart"
        first = live_reasoning.LiveReasoning(live_dir, retrieval_build.artifact_dir(self.base) / "cases.sqlite",
                                             client=FakeClaude())
        with closing(sqlite3.connect(first.ann_db)) as con:
            con.execute("INSERT INTO jobs (case_id, status, cost, day) VALUES (1, 'pending', 0, '2026-12-08')")
            con.commit()
        second = live_reasoning.LiveReasoning(live_dir, retrieval_build.artifact_dir(self.base) / "cases.sqlite",
                                              client=FakeClaude())
        self.assertEqual(second.status(1), "failed")


if __name__ == "__main__":
    unittest.main()
