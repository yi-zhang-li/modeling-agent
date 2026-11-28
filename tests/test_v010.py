"""Regression checks for table acceptance and reproducible error metrics."""
import io
import json
from math import sqrt
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from modeling_agent import backup, exports, quality, question_results, questions, result_audit, server
from modeling_agent.store import Store
from test_v08 import sample_project


PREDICTIONS = b"period,scenario,actual,predicted\n1,holdout,10,12\n2,holdout,15,12\n3,holdout,20,22\n4,holdout,25,23\n"
SUMMARY = b"scenario,method,mae\nholdout,selected,2.50\n"
COMPARISON = {"keys": "period,scenario", "actual": "actual", "predicted": "predicted",
              "comparison_result": "Q1-V1", "comparison_metric": "mae", "comparison_cell": "C2",
              "tolerance": "0.005"}


class TableAcceptance(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.project = sample_project(self.store)

    def upload(self, ref, data, filename=None):
        q = ref.split("-")[0]
        packet = questions.current(self.project)[q]["packet"]
        return question_results.upload(self.store, self.project, q, ref, packet["id"],
                                       filename or ref + ".csv", data)

    def review(self, entry, cells):
        server.action(self.store, self.project, "question-result-review", {
            "id": entry["id"], "verified": True, "owner": "测试组", "note": "同一留出样本，单位 kWh。",
            "cells": cells,
        })

    def audit(self, entry, **config):
        server.action(self.store, self.project, "question-result-audit", {"id": entry["id"], **config})

    def public(self, p=None):
        return server.public(p or self.project)["question_work"]["Q1"]

    def row(self, ref):
        return next(row for row in self.public()["results"] if row["id"] == ref)

    def test_upload_holds_citation_when_required_column_is_missing(self):
        entry = self.upload("Q1-R1", b"period,scenario,actual\n1,holdout,10\n1,holdout,15\n")
        self.assertEqual(self.row("Q1-R1")["audit"]["issues"][0]["message"], "缺少列 predicted")
        self.review(entry, "C2")
        self.assertEqual(self.row("Q1-R1")["status"], "audit_review")
        docs = questions.documents(self.project, "Q1", questions.current(self.project)["Q1"])
        for doc in docs.values():
            self.assertNotIn("数据!C2（actual） = 10", doc)
            self.assertIn("缺少列 predicted", doc)
        self.assertTrue(any(item["level"] == "block" and "predicted" in item["detail"]
                            for item in quality.checks(self.project)["items"]))

    def test_compound_key_flags_empty_and_repeated_rows(self):
        data = b"period\tscenario\tactual\tpredicted\n1\ta\t10\t11\n1\tb\t20\t21\n1\ta\t30\t31\n\tb\t40\t41\n"
        entry = self.upload("Q1-R1", data, "predictions.tsv")
        self.assertEqual(entry["audit"]["status"], "pass")
        self.audit(entry, keys="period，scenario", actual="actual", predicted="predicted")
        report = self.row("Q1-R1")["audit"]
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["rows"], 4)
        self.assertFalse(report["metrics"])
        issues = {issue["kind"]: issue for issue in report["issues"]}
        self.assertEqual(issues["duplicate_key"]["examples"], ["第 4 行与第 2 行重复"])
        self.assertEqual(issues["empty_key"]["examples"], ["第 5 行"])

    def test_summary_mismatch_and_correction_update_all_outputs(self):
        prediction = self.upload("Q1-R1", PREDICTIONS)
        summary = self.upload("Q1-V1", SUMMARY)
        self.review(prediction, "D2")
        self.review(summary, "C2")
        old_fingerprint = self.public()["output_fingerprint"]
        self.audit(prediction, **COMPARISON)
        report = self.row("Q1-R1")["audit"]
        self.assertAlmostEqual(report["metrics"]["mae"], 2.25)
        self.assertAlmostEqual(report["metrics"]["rmse"], sqrt(21 / 4))
        self.assertEqual(report["comparison"]["delta"], 0.25)
        self.assertIs(report["comparison"]["ok"], False)
        self.assertEqual(self.row("Q1-R1")["status"], "audit_review")
        self.assertEqual(self.row("Q1-V1")["status"], "audit_review")
        self.assertNotEqual(self.public()["output_fingerprint"], old_fingerprint)

        corrected = self.upload("Q1-V1", SUMMARY.replace(b"2.50", b"2.25"))
        self.review(corrected, "C2")
        self.assertEqual(self.row("Q1-R1")["audit"]["status"], "stale")
        self.assertEqual(self.row("Q1-R1")["audit"]["metrics"], {})
        self.assertEqual(self.row("Q1-V1")["status"], "audit_review")
        self.audit(prediction, **COMPARISON)
        self.assertEqual(self.row("Q1-R1")["audit"]["status"], "pass")
        self.assertEqual(self.row("Q1-V1")["status"], "verified")
        self.assertEqual(self.row("Q1-R1")["audit"]["comparison"]["sha256"], corrected["file"]["sha256"])

        bundle = exports.project_zip(self.project, self.store)
        with ZipFile(io.BytesIO(bundle)) as archive:
            checks = json.loads(archive.read("checks.json"))
            fingerprint = checks["output_fingerprints"]["Q1"]
            self.assertEqual(checks["result_audits"]["Q1-R1"], self.row("Q1-R1")["audit"])
            for role in ("modeling", "programming", "writing"):
                doc = archive.read(f"questions/Q1/{role}.md").decode()
                self.assertIn(fingerprint, doc)
                self.assertIn("数据!C2（mae） = 2.25", doc)
                self.assertIn("表格验收通过", doc)
                self.assertNotIn("数据!C2（mae） = 2.50", doc)
        restored = backup.restore(self.store, bundle)
        self.assertEqual(self.public(restored)["output_fingerprint"], fingerprint)

        replacement = self.upload("Q1-R1", PREDICTIONS.replace(b"20,22", b"20,24"))
        self.assertNotEqual(replacement["id"], prediction["id"])
        self.assertEqual(self.row("Q1-R1")["audit"]["status"], "stale")
        self.assertEqual(self.row("Q1-V1")["status"], "audit_review")
        with self.assertRaisesRegex(ValueError, "最近上传"):
            self.audit(prediction, **COMPARISON)

    def test_incomplete_or_nonnumeric_rows_do_not_yield_partial_metrics(self):
        entry = self.upload("Q1-R1", PREDICTIONS)
        with patch.object(result_audit, "MAX_DATA_ROWS", 2):
            self.audit(entry, actual="actual", predicted="predicted")
        report = self.row("Q1-R1")["audit"]
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["rows"], 2)
        self.assertFalse(report["metrics"])

        replacement = self.upload("Q1-R1", PREDICTIONS.replace(b"20,22", b"20,nan"))
        self.audit(replacement, actual="actual", predicted="predicted")
        report = self.row("Q1-R1")["audit"]
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["issues"][0]["examples"], ["第 4 行"])
        self.assertFalse(report["metrics"])

    def test_legacy_backup_loaded_then_checked_on_demand(self):
        entry = self.upload("Q1-R1", PREDICTIONS)
        self.review(entry, "D2")
        del entry["audit"]  # A v0.9 project has no table acceptance record.
        bundle = exports.project_zip(self.project, self.store)
        self.project = backup.restore(self.store, bundle)
        self.assertNotIn("audit", self.row("Q1-R1"))
        self.assertEqual(self.row("Q1-R1")["status"], "verified")
        self.audit(entry, keys="period,scenario", actual="actual", predicted="predicted")
        self.assertEqual(self.row("Q1-R1")["audit"]["status"], "pass")
        self.assertEqual(self.row("Q1-R1")["status"], "verified")

    def test_invalid_comparison_configuration_preserves_report(self):
        entry = self.upload("Q1-R1", PREDICTIONS)
        self.upload("Q2-V1", SUMMARY)
        original = self.row("Q1-R1")["audit"]
        with self.assertRaisesRegex(ValueError, "当前题问"):
            self.audit(entry, **{**COMPARISON, "comparison_result": "Q2-V1"})
        with self.assertRaisesRegex(ValueError, "真实值和预测值"):
            self.audit(entry, actual="actual", predicted="actual")
        self.assertEqual(self.row("Q1-R1")["audit"], original)
