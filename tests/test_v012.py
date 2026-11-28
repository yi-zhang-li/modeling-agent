"""Verify that planned deliverables, actual files, and drafted citations agree."""
import io
import json
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from modeling_agent import backup, exports, paper, quality, question_results, questions, server
from modeling_agent.store import Store
from test_v07 import programming, writing
from test_v08 import sample_project
from test_v010 import PREDICTIONS, SUMMARY


def upload_verified(store, p, q, ref, content, cell, filename=None):
    packet = questions.current(p)[q]["packet"]
    entry = question_results.upload(store, p, q, ref, packet["id"], filename or ref + ".csv", content)
    server.action(store, p, "question-result-review", {
        "id": entry["id"], "verified": True, "owner": "合成测试组", "note": "核对保留样本。",
        "cells": cell,
    })
    return entry


def ready_files_model_only(store, p):
    for q in ("Q1", "Q2"):
        upload_verified(store, p, q, q + "-R1", PREDICTIONS, "D2")
        upload_verified(store, p, q, q + "-V1", SUMMARY.replace(b"2.50", b"2.25"), "C2")
        paper.save_section(p, *paper.compose(p, {}, q, "model"))
    return store.save(p)


class DeliverableReadiness(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name)
        self.p = sample_project(self.store)

    def checks(self):
        return {row["id"]: row for row in quality.checks(self.p)["delivery_readiness"]}

    def draft(self, q):
        paper.save_section(self.p, *paper.compose(self.p, {}, q, "results"))

    def test_verified_files_missing_paper_appear_as_three_gaps(self):
        ready_files_model_only(self.store, self.p)
        report = quality.checks(self.p)
        self.assertEqual(report["counts"]["block"], 3)
        for row in report["delivery_readiness"]:
            self.assertEqual(row["status"], "draft_missing")
            self.assertEqual(row["next_page"], "paper")
            self.assertTrue(all(file["status"] == "verified" for file in row["results"]))
        self.draft("Q1")
        self.assertEqual({key: row["status"] for key, row in self.checks().items()},
                         {"Q1-1": "linked", "Q1-2": "linked", "Q2-1": "draft_missing"})
        self.draft("Q2")
        self.assertEqual(quality.checks(self.p)["counts"]["block"], 0)

    def test_a_second_file_remains_pending_even_if_another_result_is_cited(self):
        state = questions.current(self.p)
        packet = state["Q1"]["packet"]
        requirements = {"Q1-1", "Q1-2"}
        spec = programming(["Q1-1"])
        spec["results"].append({**spec["results"][1], "id": "R2", "file": "output/mae.csv", "covers": ["Q1-2"]})
        delivery = questions.validate_programming(spec, "Q1", requirements, [])
        guide = writing("Q1", sorted(requirements))
        next(row for row in guide["writing"] if row["section"] == "结果与检验")["result_ids"].append("R2")
        delivery["writing"] = questions.validate_writing(guide, "Q1", requirements, delivery)
        questions.record(self.p, "Q1", "packet", {**packet, "delivery": delivery})
        upload_verified(self.store, self.p, "Q1", "Q1-R1", PREDICTIONS, "D2")
        upload_verified(self.store, self.p, "Q1", "Q1-V1", SUMMARY.replace(b"2.50", b"2.25"), "C2")
        self.draft("Q1")
        rows = self.checks()
        self.assertEqual(rows["Q1-1"]["status"], "linked")
        self.assertEqual(rows["Q1-2"]["status"], "results_pending")
        self.assertEqual(rows["Q1-2"]["results"][0]["id"], "Q1-R2")
        self.assertEqual(rows["Q1-2"]["results"][0]["status"], "missing")

    def test_replacement_marks_saved_draft_stale_in_report_and_exports(self):
        ready_files_model_only(self.store, self.p)
        for q in ("Q1", "Q2"):
            self.draft(q)
        replacement = upload_verified(self.store, self.p, "Q1", "Q1-R1",
                                      PREDICTIONS.replace(b"10,12", b"10,11"), "D2", "new-predictions.csv")
        rows = self.checks()
        self.assertEqual(rows["Q1-1"]["status"], "draft_stale")
        self.assertEqual(rows["Q1-1"]["results"][0]["evidence_id"], replacement["id"])
        self.assertFalse(rows["Q1-1"]["results"][0]["cited"])
        self.assertEqual(rows["Q2-1"]["status"], "linked")
        bundle = exports.project_zip(self.p, self.store)
        with ZipFile(io.BytesIO(bundle)) as archive:
            self.assertEqual(json.loads(archive.read("checks.json"))["delivery_readiness"], list(rows.values()))
            line = next(line for line in archive.read("handoff.md").decode().splitlines()
                        if line.startswith("| Q1-1 |"))
            self.assertIn("new-predictions.csv · 已核验", line)
            self.assertIn("结果小节待更新", line)
        restored = backup.restore(self.store, bundle)
        self.assertEqual(quality.checks(restored)["delivery_readiness"], list(rows.values()))
        self.draft("Q1")
        self.assertEqual(self.checks()["Q1-1"]["status"], "linked")

    def test_current_draft_needs_exact_result_and_file_identity(self):
        ready_files_model_only(self.store, self.p)
        self.draft("Q1")
        row = self.p["question_drafts"]["Q1"]["results"]
        row["evidence_sources"][0]["sha256"] = "0" * 64
        self.assertEqual(self.checks()["Q1-1"]["status"], "draft_unlinked")
