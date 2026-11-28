"""Local smoke/regression checks. No real model credentials or Docker required."""
import base64
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from modeling_agent import assistant, exports, providers, workflow as wf
from modeling_agent.jobs import Jobs
from modeling_agent.server import action, run_baseline
from modeling_agent.store import Store


class CoreChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.p = self.store.create("Synthetic smoke check", "training")
        action(self.store, self.p, "notes", {"notes": "问题1：按时间顺序预测 energy，给出留出误差。\n约束：严禁测试集信息进入训练。"})
        csv = "load,energy\n" + "\n".join(f"{i},{3*i+2}" for i in range(1, 31))
        action(self.store, self.p, "upload", {"name": "synthetic.csv", "data": base64.b64encode(csv.encode()).decode()})

    def plan(self):
        for stage in ("brief", "routes"):
            wf.generate(self.p, stage, providers.settings({"preset": "rules"}))
        wf.choose(self.p, "R1", "test", "synthetic check")
        for stage in ("model", "experiments"):
            wf.generate(self.p, stage, providers.settings({"preset": "rules"}))
        self.store.save(self.p)

    def baseline(self):
        return {"id": self.p["sources"][0]["id"], "sheet": "数据", "feature": "load", "target": "energy", "split": "ordered"}

    def wait_job(self, manager, job):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            current = next(j for j in manager.list(self.p["id"]) if j["id"] == job["id"])
            if current["status"] not in ("running", "queued"):
                return current
            time.sleep(.02)
        self.fail("job timeout")

    def test_auto_pipeline_and_real_baseline_export(self):
        manager = Jobs(self.store)
        job = manager.start(self.p["id"], {"kind": "auto", "compute": "baseline", "baseline": self.baseline(),
            "provider": {"preset": "rules", "key": "never-persist-this"}, "rev": self.p["rev"]})
        done = self.wait_job(manager, job)
        self.assertEqual(done["status"], "completed", done)
        p = self.store.get(self.p["id"])
        self.assertEqual(set(p["artifacts"]), set(wf.STAGES))
        self.assertEqual(len(p["evidence"]), 1)
        evidence = p["evidence"][0]
        self.assertAlmostEqual(evidence["metrics"][1]["MAE"], 0)
        self.assertFalse(evidence["verified"])
        self.assertTrue(wf.evidence_available(p, evidence))
        self.assertFalse(wf.evidence_usable(p, evidence))
        exported = exports.project_zip(p, self.store)
        with zipfile.ZipFile(io.BytesIO(exported)) as z:
            self.assertIn("paper-draft.md", z.namelist())
            self.assertTrue(any(n.endswith("source/reproduce.py") for n in z.namelist()))
            self.assertNotIn("never-persist-this", z.read("project.json").decode())
        self.assertNotIn("never-persist-this", json.dumps(manager.list(p["id"])))
        # Continue preserves completed artifacts, results, and plan version.
        again = manager.start(p["id"], {"kind": "auto", "compute": "baseline", "baseline": self.baseline(), "rev": p["rev"]})
        self.assertEqual(self.wait_job(manager, again)["status"], "completed")
        current = self.store.get(p["id"])
        self.assertEqual(len(current["evidence"]), 1)
        self.assertEqual(current["plan_version"], p["plan_version"])

    def test_stale_evidence_cannot_enter_new_plan(self):
        self.plan()
        run_baseline(self.store, self.p, self.baseline())
        e = self.p["evidence"][0]
        e["verified"] = True
        self.assertTrue(wf.evidence_usable(self.p, e))
        wf.choose(self.p, "R2", "test", "change model")
        self.assertIsNone(wf.active(self.p, "model"))
        self.assertFalse(wf.evidence_available(self.p, e))
        self.assertFalse(wf.evidence_usable(self.p, e))

    def test_contest_requires_human_review(self):
        self.p["mode"] = "contest"
        wf.generate(self.p, "brief", providers.settings({}))
        with self.assertRaises(ValueError):
            wf.generate(self.p, "routes", providers.settings({}))
        wf.approve(self.p, "brief", "team", "checked source")
        wf.generate(self.p, "routes", providers.settings({}))
        self.store.save(self.p)
        with self.assertRaises(ValueError):
            Jobs(self.store).start(self.p["id"], {"kind": "auto", "rev": self.p["rev"]})

    def test_program_syntax_and_version_binding(self):
        self.plan()
        with self.assertRaises(ValueError):
            assistant.save_program(self.p, "def invalid syntax !", "broken")
        program = assistant.save_program(self.p, "print('ready')\n", "program")
        self.assertTrue(assistant.program_current(self.p, program))
        wf.generate(self.p, "experiments", providers.settings({}))
        self.assertFalse(assistant.program_current(self.p, program))

    def test_no_model_is_not_a_fake_intelligent_chat(self):
        with self.assertRaises(ValueError):
            assistant.chat(self.p, providers.settings({}), "help", "modeler")

    def test_failed_jobs_save_diagnostics(self):
        manager = Jobs(self.store)
        job = manager.start(self.p["id"], {"kind": "stage", "stage": "review", "rev": self.p["rev"]})
        done = self.wait_job(manager, job)
        self.assertEqual(done["status"], "failed")
        self.assertIn("请先完成", done["message"])

    def test_cancel_and_edit_lock(self):
        manager = Jobs(self.store)
        started, release = threading.Event(), threading.Event()
        def slow(p, stage, cfg):
            started.set()
            release.wait(3)
            return wf.commit(p, stage, wf.rules(p, stage), "synthetic delay")
        with patch.object(wf, "generate", slow):
            job = manager.start(self.p["id"], {"kind": "auto", "rev": self.p["rev"]})
            self.assertTrue(started.wait(2))
            with self.assertRaises(ValueError):
                with manager.editing(self.p["id"]):
                    pass
            manager.cancel(self.p["id"], job["id"])
            release.set()
            done = self.wait_job(manager, job)
            self.assertEqual(done["status"], "cancelled")

    def test_restart_marks_inflight_interrupted(self):
        manager = Jobs(self.store)
        manager.save({"id": "test-interrupted", "pid": self.p["id"], "status": "running", "events": [], "message": "busy"})
        restarted = Jobs(self.store)
        self.assertEqual(restarted.list(self.p["id"])[0]["status"], "interrupted")

    def test_five_protocol_request_and_response_contracts(self):
        fixtures = {
            "chat": {"choices": [{"message": {"content": "OK"}}]},
            "responses": {"output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}]},
            "anthropic": {"content": [{"type": "text", "text": "OK"}]},
            "gemini": {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]},
            "ollama": {"message": {"content": "OK"}}
        }
        for protocol, response in fixtures.items():
            with self.subTest(protocol=protocol):
                cfg = providers.settings({"preset": "custom", "protocol": protocol, "url": "http://127.0.0.1:1234", "model": "fixture", "key": "test-key"})
                url, headers, body = providers.request_spec(cfg, "system", "user")
                self.assertTrue(url.startswith("http://127.0.0.1:1234/"))
                self.assertNotIn("test-key", json.dumps(body))
                self.assertEqual(providers.extract_text(protocol, response), "OK")


if __name__ == "__main__":
    unittest.main()
