"""Regression tests for drafting directly from a per-question handoff."""
import io
import time
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from docx import Document

from modeling_agent import backup, exports, paper, quality, question_results, questions, server
from modeling_agent.jobs import Jobs
from modeling_agent.store import Store
from test_v08 import make_packet, sample_project
from test_v010 import COMPARISON, PREDICTIONS, SUMMARY


class HandoffPaper(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name)
        self.p = sample_project(self.store)

    def result(self, q, spec, content, cells="", location="", name="summary.csv"):
        packet = questions.current(self.p)[q]["packet"]
        entry = question_results.upload(self.store, self.p, q, q + "-" + spec, packet["id"], name, content)
        server.action(self.store, self.p, "question-result-review", {
            "id": entry["id"], "verified": True, "owner": "测试组", "note": "同一留出样本。",
            "cells": cells, "location": location,
        })
        return entry

    def draft(self, q, section):
        return paper.save_section(self.p, *paper.compose(self.p, {}, q, section))

    def word(self):
        return "\n".join(p.text for p in Document(io.BytesIO(exports.paper_docx(self.p, self.store))).paragraphs)

    def test_local_job_uses_verified_result_without_legacy_stages(self):
        entry = self.result("Q1", "V1", SUMMARY.replace(b"2.50", b"2.25"), cells="C2")
        self.assertIsNone(self.p["selection"])
        self.assertNotIn("experiments", self.p["artifacts"])
        job_manager = Jobs(self.store)
        submitted = job_manager.start(self.p["id"], {
            "kind": "paper", "question": "Q1", "section": "results", "rev": self.p["rev"],
        })
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = next(item for item in job_manager.list(self.p["id"]) if item["id"] == submitted["id"])
            if job["status"] in ("completed", "failed"):
                break
            time.sleep(0.01)
        self.assertEqual(job["status"], "completed", job)
        self.p = self.store.get(self.p["id"])
        [row] = paper.question_sections(self.p)
        self.assertEqual(row["evidence_ids"], [entry["id"]])
        self.assertTrue(server.public(self.p)["has_paper"])
        for text in (exports.paper_text(self.p), self.word()):
            self.assertIn("数据!C2（mae） = 2.25", text)
            self.assertIn(entry["file"]["sha256"], text)
            self.assertIn(server.public(self.p)["question_work"]["Q1"]["output_fingerprint"], text)

    def test_replacement_hides_stale_values_but_preserves_independent_sections(self):
        self.result("Q1", "V1", SUMMARY.replace(b"2.50", b"2.25"), cells="C2")
        self.result("Q2", "V1", SUMMARY.replace(b"2.50", b"4.75"), cells="C2")
        model = self.draft("Q1", "model")
        original = self.draft("Q1", "results")
        other = self.draft("Q2", "results")

        self.result("Q1", "V1", SUMMARY.replace(b"2.50", b"1.75"), cells="C2")
        by_id = {row["id"]: row for row in paper.question_sections(self.p)}
        self.assertTrue(by_id[original["id"]]["stale"])
        self.assertIn("= 2.25", by_id[original["id"]]["body"])
        self.assertFalse(by_id[model["id"]]["stale"])
        self.assertFalse(by_id[other["id"]]["stale"])
        self.assertTrue(any(item["title"] == "论文小节待更新" for item in quality.checks(self.p)["items"]))
        bundle = exports.project_zip(self.p, self.store)
        with ZipFile(io.BytesIO(bundle)) as archive:
            bundle_paper = archive.read("paper-draft.md").decode()
        for text in (exports.paper_text(self.p), self.word(), bundle_paper):
            self.assertIn("【待更新】", text)
            self.assertNotIn("= 2.25", text)
            self.assertIn("= 4.75", text)
            self.assertIn("Q1-EQ1", text)
        updated = self.draft("Q1", "results")
        self.assertIn("= 1.75", updated["body"])
        self.assertIn("= 1.75", self.word())

    def test_discrepancy_prevents_using_both_result_tables(self):
        detail = self.result("Q1", "R1", PREDICTIONS, cells="D2", name="detail.csv")
        self.result("Q1", "V1", SUMMARY, cells="C2")
        self.draft("Q1", "results")
        server.action(self.store, self.p, "question-result-audit", {"id": detail["id"], **COMPARISON})
        self.assertTrue(paper.question_sections(self.p)[0]["stale"])
        draft = self.draft("Q1", "results")
        self.assertEqual(draft["evidence_ids"], [])
        self.assertEqual(len(draft["missing"]), 2)
        self.assertTrue(all("验收待处理" in item for item in draft["missing"]))
        self.assertNotIn("2.50", self.word())

    def test_report_location_remains_a_source_pointer_until_values_are_recorded(self):
        entry = self.result("Q1", "R1", b"Unstructured artifact", location="第 1 节", name="report.txt")
        draft = self.draft("Q1", "results")
        self.assertEqual(draft["evidence_ids"], [entry["id"]])
        self.assertIn("「第 1 节」", draft["body"])
        self.assertTrue(any("提取需要引用的实际值" in item for item in draft["missing"]))

    def test_recreated_handoff_marks_plan_sections_stale_and_backup_restores_state(self):
        self.draft("Q1", "analysis")
        self.draft("Q2", "analysis")
        make_packet(self.p, "Q1")
        bundle = exports.project_zip(self.p, self.store)
        restored = backup.restore(self.store, bundle)
        q1, q2 = paper.question_sections(restored)
        self.assertTrue(q1["stale"])
        self.assertFalse(q2["stale"])
        self.assertEqual(exports.paper_text(restored).splitlines()[4:], exports.paper_text(self.p).splitlines()[4:])
