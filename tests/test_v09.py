"""Test shared output versions, upstream data changes and mismatched role files."""
import copy
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from modeling_agent import backup, exports, quality, question_results, questions, server, verify_outputs
from modeling_agent import workflow as wf
from modeling_agent.store import Store
from test_v06 import BRIEF, NOTES
from test_v07 import programming, writing
from test_v08 import make_packet, sample_project, sample_results

PREDICTIONS = b"period,scenario,actual,predicted\n1,holdout,10,11\n2,holdout,15,14\n"
REPLACEMENT = b"period,scenario,actual,predicted\n1,holdout,10,12\n2,holdout,15,13\n"


def linked_project(store):
    p = store.create("两问前序数据对照", "training")
    server.action(store, p, "notes", {"notes": NOTES})
    brief = copy.deepcopy(BRIEF)
    brief["questions"][1]["depends_on"] = ["Q1"]
    wf.commit(p, "brief", brief, "合成题面")
    for q, kind in (("Q1", "scatter"), ("Q2", "contour")):
        questions.decide(p, q, {"model": "分段负载回归", "algorithm": "最小二乘",
                                "owner": "测试组", "rationale": "同口径对照"})
        make_packet(p, q, kind)
    return store.save(p)


def upload(store, p, q, ref, content):
    packet = questions.current(p)[q]["packet"]
    entry = question_results.upload(store, p, q, q + "-" + ref, packet["id"], ref + ".csv", content)
    store.save(p)
    return entry


def verify_result(store, p, entry, cells):
    server.action(store, p, "question-result-review", {
        "id": entry["id"], "owner": "测试组", "note": "复核原表、实际输入与留出条件", "verified": True, "cells": cells,
    })


def documents(p, q):
    return questions.documents(p, q, questions.current(p)[q])


class OutputConsistency(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.store = Store(self.directory / "data")

    def test_every_role_uses_same_formula_result_evidence_and_fingerprint(self):
        p = sample_project(self.store)
        entry = upload(self.store, p, "Q1", "R1", PREDICTIONS)
        verify_result(self.store, p, entry, "D2")
        view = server.public(p)["question_work"]["Q1"]
        fingerprint = view["output_fingerprint"]
        roles = documents(p, "Q1")
        blocks = []
        for content in roles.values():
            self.assertIn("本问输出指纹　" + fingerprint, content)
            self.assertIn("Q1-F1 · 数据结果 Q1-R1 · " + entry["id"], content)
            self.assertIn("数据!D2（predicted） = 11", content)
            blocks.append(content.split("## 核心公式\n", 1)[1].split("## 求解与独立验收", 1)[0])
        self.assertEqual(len(set(blocks)), 1)
        self.assertIn("Q1-EQ1", blocks[0])
        self.assertIn("E_i = a + b L_i + c max(0, L_i - k)", blocks[0])
        self.assertIn(fingerprint, quality.handoff(p))
        with ZipFile(io.BytesIO(exports.project_zip(p, self.store))) as archive:
            manifest = json.loads(archive.read(verify_outputs.MANIFEST_NAME))
            self.assertEqual(manifest["questions"]["Q1"], fingerprint)
            self.assertEqual(json.loads(archive.read("checks.json"))["output_fingerprints"]["Q1"], fingerprint)
            self.assertEqual(json.loads(archive.read("questions/figures.json"))[0]["source_evidence_id"], entry["id"])
            for role, document in roles.items():
                self.assertEqual(archive.read(f"questions/Q1/{role}.md").decode(), document)

    def test_team_bundle_accepts_current_files_and_detects_mixed_or_changed_files(self):
        p = sample_project(self.store)
        previous = server.public(p)["question_work"]
        old_writer = self.directory / "old-writing.md"
        old_writer.write_bytes(documents(p, "Q1")["writing"].encode())
        entry = upload(self.store, p, "Q1", "V1", sample_results())
        verify_result(self.store, p, entry, "C2,C3")
        current = server.public(p)["question_work"]
        self.assertEqual(current["Q1"]["packet"]["id"], previous["Q1"]["packet"]["id"])
        self.assertNotEqual(current["Q1"]["output_fingerprint"], previous["Q1"]["output_fingerprint"])
        self.assertEqual(current["Q2"]["output_fingerprint"], previous["Q2"]["output_fingerprint"])
        raw = exports.project_zip(p, self.store)
        bundle = self.directory / "team.zip"
        bundle.write_bytes(raw)
        new_program = self.directory / "programming.md"
        new_program.write_bytes(documents(p, "Q1")["programming"].encode())
        count, cohort, matched = verify_outputs.verify(bundle, [new_program])
        self.assertGreater(count, 3)
        self.assertEqual(cohort["Q1"], current["Q1"]["output_fingerprint"])
        self.assertEqual(matched[str(new_program)], "questions/Q1/programming.md")
        with self.assertRaisesRegex(ValueError, "交接文件不同"):
            verify_outputs.verify(bundle, [old_writer, new_program])
        restored = backup.restore(self.store, raw)
        self.assertEqual(server.public(restored)["question_work"]["Q1"]["output_fingerprint"], cohort["Q1"])
        modified = io.BytesIO()
        with ZipFile(io.BytesIO(raw)) as source, ZipFile(modified, "w") as output:
            for name in source.namelist():
                content = source.read(name)
                if name == "questions/Q1/programming.md":
                    content += b"\nmodified"
                output.writestr(name, content)
        modified.seek(0)
        with self.assertRaisesRegex(ValueError, "programming.md 与导出时"):
            verify_outputs.verify(modified)

    def test_replacing_upstream_file_flags_downstream_even_when_handoff_id_is_unchanged(self):
        p = linked_project(self.store)
        first = upload(self.store, p, "Q1", "R1", PREDICTIONS)
        verify_result(self.store, p, first, "D2")
        downstream = upload(self.store, p, "Q2", "V1", sample_results())
        verify_result(self.store, p, downstream, "C2,C3")
        start = server.public(p)["question_work"]["Q2"]
        self.assertIn(downstream["id"], documents(p, "Q2")["writing"])
        second = upload(self.store, p, "Q1", "R1", REPLACEMENT)
        self.assertIn("Q2-V1 · 前序结果变化待复核", documents(p, "Q2")["writing"])
        verify_result(self.store, p, second, "D2")
        after = server.public(p)["question_work"]["Q2"]
        self.assertEqual(after["packet"]["id"], start["packet"]["id"])
        self.assertNotEqual(after["output_fingerprint"], start["output_fingerprint"])
        self.assertNotIn(downstream["id"], documents(p, "Q2")["writing"])
        self.assertIn("Q2-V1 · 前序结果变化待复核", {row["title"] for row in quality.checks(p)["items"]})
        verify_result(self.store, p, downstream, "C2,C3")
        self.assertIn(downstream["id"], documents(p, "Q2")["writing"])
        self.assertEqual(downstream["reviews"][-1]["upstream_results"]["Q1-R1"]["evidence_id"], second["id"])

    def test_legacy_review_without_upstream_file_binding_can_be_rechecked(self):
        p = linked_project(self.store)
        first = upload(self.store, p, "Q1", "R1", PREDICTIONS)
        verify_result(self.store, p, first, "D2")
        downstream = upload(self.store, p, "Q2", "V1", sample_results())
        verify_result(self.store, p, downstream, "C2")
        downstream["reviews"][-1].pop("upstream_results")
        self.assertIn("Q2-V1 · 前序结果变化待复核", documents(p, "Q2")["writing"])
        verify_result(self.store, p, downstream, "C2")
        self.assertIn("数据!C2（mae） = 2.25", documents(p, "Q2")["writing"])

    def test_generated_paragraph_must_cite_figure_source_result(self):
        covers = ["Q1-1", "Q1-2"]
        spec = questions.validate_programming(programming(covers), "Q1", set(covers), [])
        proposed = writing("Q1", covers)
        proposed["writing"][0]["figure_ids"] = ["Q1-F1"]
        with self.assertRaisesRegex(ValueError, "同一结果规格.*Q1-R1"):
            questions.validate_writing(proposed, "Q1", set(covers), spec)
        proposed["writing"][0]["result_ids"] = ["R1"]
        self.assertEqual(questions.validate_writing(proposed, "Q1", set(covers), spec)[0]["result_ids"], ["Q1-R1"])
