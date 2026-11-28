"""Regression tests for model decisions and evidence across two questions."""
import io
import json
import tempfile
import time
import unittest
import zipfile
from unittest.mock import patch

from modeling_agent import assistant, exports, providers, quality, workflow as wf
from modeling_agent.jobs import Jobs
from modeling_agent.server import action, save_result
from modeling_agent.store import Store
from test_v04 import EXAMPLE


class WorkflowContinuity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.project = self.store.create("两问合成练习", "training")
        action(self.store, self.project, "notes", {"notes": "问题1：预测；问题2：验证稳健性。"})

    def plan(self, questions):
        p = self.project
        wf.commit(p, "brief", {"questions": questions}, "测试")
        route = {**EXAMPLE["routes"]["routes"][0], "questions": [q["id"] for q in questions]}
        wf.commit(p, "routes", {"routes": [route]}, "测试")
        wf.choose(p, "R1", "建模手", "固定训练划分与基线")
        model = EXAMPLE["model"]["models"][0]
        task = EXAMPLE["experiments"]["tasks"][0]
        wf.commit(p, "model", {"models": [
            {**model, "id": "M" + str(i), "question": q["id"]} for i, q in enumerate(questions, 1)
        ]}, "测试")
        wf.commit(p, "experiments", {"tasks": [
            {**task, "id": "T" + str(i), "question": q["id"]} for i, q in enumerate(questions, 1)
        ]}, "测试")
        self.store.save(p)

    def test_two_questions_cannot_share_a_mismatched_evidence_id(self):
        p = self.project
        self.plan([{"id": "Q1", "ask": "预测"}, {"id": "Q2", "ask": "稳健性"}])
        files = [("metrics.csv", ".csv", b"mae\n0.25\n")]
        old = save_result(self.store, p, "旧版未关联结果", "metrics.csv 第 2 行", files)
        with self.assertRaisesRegex(ValueError, "对应的题问"):
            action(self.store, p, "verify", {"id": old["id"], "verified": True, "owner": "编程手", "note": "复算"})
        with self.assertRaisesRegex(ValueError, "实验任务"):
            save_result(self.store, p, "错误任务", "第 2 行", files, task_id="T9")
        ev = save_result(self.store, p, "预测 MAE 0.25", "metrics.csv 第 2 行", files, task_id="T1")
        action(self.store, p, "verify", {"id": ev["id"], "verified": True, "owner": "编程手", "note": "复算 MAE"})
        rows = [{"id": "W1", "question": "Q1", "heading": "预测", "evidence_ids": [ev["id"]]},
                {"id": "W2", "question": "Q2", "heading": "稳健性", "evidence_ids": [ev["id"]]}]
        normalized = wf.normalize(p, "writing", {"sections": rows})["sections"]
        self.assertEqual(normalized[0]["evidence_ids"], [ev["id"]])
        self.assertEqual(normalized[1]["evidence_ids"], [])
        self.assertTrue(any(item["title"] == "题问缺少已核验结果" and "Q2" in item["detail"]
                            for item in quality.checks(p)["items"]))
        self.assertEqual([row["question"] for row in wf.evidence_context(p)], ["Q1"])

        fingerprint = quality.team_baseline(p)["fingerprint"]
        with zipfile.ZipFile(io.BytesIO(exports.project_zip(p, self.store))) as archive:
            baseline = json.loads(archive.read("team-baseline.json"))
            handoff = archive.read("handoff.md").decode()
            self.assertEqual(baseline["fingerprint"], fingerprint)
            self.assertIn("E = a + bL + c max(L-k,0)", handoff)
            self.assertIn(f"evidence/{ev['id']}/metrics.csv", handoff)
        wf.choose(p, "R1", "建模手", "变更版本")
        self.assertNotEqual(quality.team_baseline(p)["fingerprint"], fingerprint)
        self.assertEqual(wf.evidence_context(p), [])

    def test_long_earlier_notes_keep_later_model_and_task_context(self):
        p = self.project
        questions = [{"id": f"Q{i}", "ask": "题问内容" * 1000,
                      "constraints": ["固定时序划分" * 300] * 4} for i in range(1, 9)]
        self.plan(questions)
        context = json.loads(assistant.context(p, before="writing"))
        self.assertEqual(len(context["workflow"]["model"]), 8)
        self.assertEqual(context["workflow"]["experiments"][-1]["question"], "Q8")
        self.assertIn("固定训练划分与基线", context["selection"]["rationale"])
        prompt = wf.prompt(p, "writing")
        self.assertIn('"id": "T8"', prompt)

    def test_route_refresh_preserves_current_plan_on_failure(self):
        p = self.project
        self.plan([{"id": "Q1", "ask": "预测"}])
        current_route = p["artifacts"]["routes"]["id"]
        manager = Jobs(self.store)
        payload = {"kind": "quick", "phase": "routes", "refresh_routes": True,
                   "provider": {"preset": "deepseek", "model": "deepseek-flash", "key": "test-only"}}

        def run():
            current = self.store.get(p["id"])
            job = manager.start(p["id"], {**payload, "rev": current["rev"]})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                latest = next(item for item in manager.list(p["id"]) if item["id"] == job["id"])
                if latest["status"] in ("failed", "completed"):
                    return latest["status"]
                time.sleep(.02)
            self.fail("后台任务未完成")

        with patch.object(providers, "generate", return_value='{"routes":'):
            self.assertEqual(run(), "failed")
        current = self.store.get(p["id"])
        self.assertEqual(current["artifacts"]["routes"]["id"], current_route)
        self.assertEqual(current["selection"]["route_id"], "R1")
        with patch.object(providers, "generate", return_value=json.dumps(EXAMPLE["routes"])):
            self.assertEqual(run(), "completed")
        current = self.store.get(p["id"])
        self.assertNotEqual(current["artifacts"]["routes"]["id"], current_route)
        self.assertIsNone(current["selection"])
        self.assertTrue(current["artifacts"]["experiments"]["stale"])
