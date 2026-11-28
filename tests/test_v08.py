"""Regression checks for returned results, citations and version checks."""
from copy import deepcopy
import csv
import io
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from modeling_agent import backup, exports, quality, questions, question_results as results, server
from modeling_agent import workflow as wf
from modeling_agent.store import Store
from test_v06 import BRIEF, NOTES
from test_v07 import model_design, programming, writing


def sample_results():
    """Calculate MAE on four synthetic observations with two prediction columns."""
    observations = [10, 15, 20, 25]
    predictions = {"基准": [12, 12, 22, 23], "主方案": [11, 14, 19, 26]}
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(["scenario", "method", "mae"])
    for label, predicted in predictions.items():
        mae = mean(abs(actual - estimate) for actual, estimate in zip(observations, predicted))
        writer.writerow(["同一留出组", label, f"{mae:.2f}"])
    return text.getvalue().encode()


def make_packet(p, q, kind="scatter"):
    state = questions.current(p, exclude=q)
    covers = {row["id"] for row in wf.deliverables(p) if row["question"] == q}
    spec = programming(sorted(covers), kind)
    model = questions.validate_model(model_design(sorted(covers)), covers)
    delivery = questions.validate_programming(spec, q, covers, questions.figure_register(state))
    delivery["writing"] = questions.validate_writing(writing(q, sorted(covers)), q, covers, delivery)
    packet = questions.revision(
        p, question=q, decision_id=state[q]["decision"]["id"],
        upstream=questions.upstream_versions(state, state[q]["needs"], lambda ref: state[ref]["packet"]),
        figure_sources={}, reused_figures=[], model=model, delivery=delivery, logs=[],
    )
    questions.record(p, q, "packet", packet)
    return packet


def sample_project(store):
    p = store.create("两问实测回填 · 合成案例", "training")
    server.action(store, p, "notes", {"notes": NOTES})
    brief = deepcopy(BRIEF)
    brief["questions"][1]["dependencies"] = []
    brief["questions"][1]["ask"] = "独立统计另一台设备的稳健性"
    wf.commit(p, "brief", brief, "合成题面")
    for q, kind in (("Q1", "scatter"), ("Q2", "contour")):
        questions.decide(p, q, {"model": "分段负载回归", "algorithm": "最小二乘",
                                "owner": "合成测试组", "rationale": "同口径对照"})
        make_packet(p, q, kind)
    return store.save(p)


class ReturnedResults(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.p = sample_project(self.store)

    def upload(self, q="Q1", ref="V1", file="validation.csv", content=None):
        packet = questions.current(self.p)[q]["packet"]
        return results.upload(self.store, self.p, q, f"{q}-{ref}", packet["id"],
                              file, sample_results() if content is None else content)

    def review(self, result, cells="", **fields):
        server.action(self.store, self.p, "question-result-review",
                      {"id": result["id"], "verified": True, "owner": "论文组核验",
                       "note": "同一留出组，MAE 单位 kWh。", "cells": cells, **fields})

    def text(self, q="Q1"):
        return questions.documents(self.p, q, questions.current(self.p)[q])["writing"]

    def test_verified_file_backfills_exact_cells_and_missing_specs(self):
        self.assertIn("Q1-V1 · 待上传", self.text())
        result = self.upload()
        self.assertIn("Q1-V1 · 待核验", self.text())
        self.assertNotIn("= 2.25", self.text())
        with self.assertRaisesRegex(ValueError, "越界"):
            self.review(result, "C99")
        self.assertEqual(result["reviews"], [])
        self.review(result, "C2、C3")
        self.assertIn("数据!C2（mae） = 2.25", self.text())
        self.assertIn("数据!C3（mae） = 1.00", self.text())
        self.assertIn("Q1-R1 · 待上传", self.text())
        self.assertNotIn(result["id"], self.text("Q2"))
        self.assertIn("Q1-R1 · 待上传", {item["title"] for item in quality.checks(self.p)["items"]})
        rows = {r["id"]: r for r in server.public(self.p)["question_work"]["Q1"]["results"]}
        self.assertEqual(rows["Q1-V1"]["status"], "verified")

    def test_versioned_replacement_and_revocation_preserve_history(self):
        first = self.upload()
        self.review(first, "C2")
        self.assertEqual(first["id"], self.upload()["id"])
        second = self.upload(content=b"scenario,method,mae\nnew,baseline,3.25\n")
        self.assertNotEqual(first["id"], second["id"])
        self.assertIn("Q1-V1 · 待核验", self.text())
        self.assertNotIn("2.25", self.text())
        with self.assertRaisesRegex(ValueError, "最新上传"):
            self.review(first, "C2")
        self.review(second, "C2")
        self.assertIn("= 3.25", self.text())
        self.review(second, verified=False)
        self.assertIn("Q1-V1 · 待核验", self.text())
        self.assertNotIn("3.25", self.text())
        self.assertEqual(len(second["reviews"]), 2)
        self.assertEqual(server.public(self.p)["question_work"]["Q1"]["result_history"][0]["status"], "replaced")

    def test_new_handoff_drops_old_citation_from_current_docs_and_retains_original(self):
        q1 = self.upload()
        q2 = self.upload("Q2")
        self.review(q1, "C2")
        self.review(q2, "C3")
        old_packet = q1["packet_id"]
        make_packet(self.p, "Q1")
        self.assertIn("Q1-V1 · 旧交接待核对", self.text())
        self.assertNotIn(q1["id"], self.text())
        self.assertIn(q2["id"], self.text("Q2"))
        with self.assertRaisesRegex(ValueError, "交接版本已更新"):
            results.upload(self.store, self.p, "Q1", "Q1-V1", old_packet, "validation.csv", sample_results())
        with self.assertRaisesRegex(ValueError, "结果或验证编号"):
            results.upload(self.store, self.p, "Q2", "Q1-V1", q2["packet_id"], "validation.csv", sample_results())
        raw = exports.project_zip(self.p, self.store)
        with ZipFile(io.BytesIO(raw)) as archive:
            self.assertEqual(archive.read(results.archive_path(q1)), sample_results())
            self.assertNotIn(q1["id"], archive.read("questions/Q1/writing.md").decode())
            self.assertIn(q2["id"], archive.read("questions/Q2/writing.md").decode())
        restored = backup.restore(self.store, raw)
        restored_entry = results.lookup(restored, q1["id"])
        self.assertEqual(restored_entry, q1)
        self.assertEqual(results.original(self.store, restored, q1["file"]), sample_results())

    def test_excel_sheet_and_text_location(self):
        from openpyxl import Workbook
        book = Workbook()
        book.active.append(["metric", "value"])
        book.active.append(["MAE", 9.75])
        actual = book.create_sheet("留出结果")
        actual.append(["scenario", "method", "mae"])
        actual.append(["留出组", "主方案", 1.25])
        content = io.BytesIO()
        book.save(content)
        result = self.upload(file="validation.xlsx", content=content.getvalue())
        self.assertIn("表格验收未通过", self.text())
        with self.assertRaisesRegex(ValueError, "工作表不存在"):
            self.review(result, "B2", sheet="拼错的表名")
        self.review(result, "C2", sheet="留出结果")
        self.assertIn("留出结果!C2（mae） = 1.25", self.text())
        self.assertNotIn("9.75", self.text())
        text_result = self.upload(ref="R1", file="result.txt", content="推导在第二段。".encode())
        self.review(text_result, location="第 1 页第 2 段")
        self.assertIn("文件内定位　第 1 页第 2 段", self.text())

    def test_original_file_hash_guard_and_repair_by_upload(self):
        first = self.upload()
        path = self.store.blob(self.p["id"], first["file"]["id"])
        Path(path).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "校验不一致"):
            self.review(first, "C2")
        new = self.upload()
        self.assertEqual(new["id"], first["id"])
        self.review(new, "C2")
        self.assertIn("= 2.25", self.text())
