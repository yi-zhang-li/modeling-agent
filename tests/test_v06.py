"""Regression tests for scoped analysis, handoff coverage and paper drafting."""
import copy
import json
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from modeling_agent import exports, providers, quality, server, workflow as wf
from modeling_agent.jobs import Jobs
from modeling_agent.store import Store
from test_v04 import EXAMPLE


PROVIDER = {"preset": "deepseek", "model": "deepseek-flash", "key": "test-only"}
NOTES = "问题1：预测设备能耗并报告留出误差。问题2：使用问题1的预测器检验输入噪声影响。"
BRIEF = {
    "overview": "先建立能耗预测器，再固定该预测器评估输入噪声的影响。",
    "questions": [
        {"id": "Q1", "ask": "预测设备能耗并报告留出误差", "sources": ["NOTE"],
         "analysis": "负载效应可能随区间改变，单一斜率可能低估高负载能耗。",
         "deliverables": ["留出样本的能耗预测值", "留出误差对照表"],
         "data_basis": ["需要负载、能耗及用于按时序留出的时间戳。"],
         "check": "预测表与留出集按时间一一对应，复算误差。"},
        {"id": "Q2", "ask": "检验输入噪声影响", "sources": ["NOTE"],
         "analysis": "输入偏差可能导致越过负载阈值，需要区分低、高负载区间的退化。",
         "deliverables": ["不同噪声情景的稳健性曲线"],
         "dependencies": ["固定 Q1 的预测器与留出集，按时间粒度比较能耗误差。"],
         "data_basis": ["需要明确传感器测量误差的范围。"],
         "check": "保持同一批留出样本及随机种子。"},
    ],
}


def planned(store, p):
    """Set up a two-question plan with a deliberately uncovered delivery."""
    stages = copy.deepcopy(EXAMPLE)
    stages["routes"]["routes"][0]["questions"] = ["Q1", "Q2"]
    for stage in ("model", "experiments", "writing"):
        rows = stages[stage][wf.STAGES[stage][1]]
        first = rows[0]
        second = {**first, "id": first["id"][0] + "2", "question": "Q2"}
        rows.append(second)
        if stage in ("experiments", "writing"):
            first["deliverable_ids"] = ["Q1-1", "Q2-1", "Q1-1", "Q1-99"]
            second["deliverable_ids"] = ["Q2-1"]
    stages["model"]["models"][1]["name"] = "仅用于第二问的噪声模型"
    stages["experiments"]["tasks"][1]["goal"] = "核对噪声稳健性"
    stages["experiments"]["tasks"][1]["outputs"] = ["noise.csv"]
    wf.commit(p, "brief", BRIEF, "合成分析")
    wf.commit(p, "routes", stages["routes"], "合成路线")
    wf.choose(p, "R1", "合成测试组", "固定训练和留出样本")
    for stage in ("model", "experiments", "writing"):
        wf.commit(p, stage, stages[stage], "合成草稿")
    store.save(p)


class ScopedWorkflow(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.p = self.store.create("两问能耗合成案例", "training")
        server.action(self.store, self.p, "notes", {"notes": NOTES})
        self.jobs = Jobs(self.store)

    def run_job(self, **options):
        pid = self.p["id"]
        job = self.jobs.start(pid, {"rev": self.store.get(pid)["rev"], **options})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = next(item for item in self.jobs.list(pid) if item["id"] == job["id"])
            if result["status"] in ("completed", "failed"):
                self.p = self.store.get(pid)
                return result
            time.sleep(0.02)
        self.fail("未在测试时限内获得任务结果")

    def test_analysis_retries_and_leaves_routes_for_the_team(self):
        first = copy.deepcopy(BRIEF)
        first["questions"][0]["sources"] = ["S-不存在#p1"]
        with patch.object(providers, "generate", side_effect=[
            json.dumps(first, ensure_ascii=False), json.dumps(BRIEF, ensure_ascii=False)
        ]) as generate:
            job = self.run_job(kind="quick", phase="analyze", provider=PROVIDER)
        self.assertEqual(job["status"], "completed", job["message"])
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(set(self.p["artifacts"]), {"brief"})
        self.assertFalse(self.p["selection"])
        self.assertEqual(self.p["artifacts"]["brief"]["data"]["overview"], BRIEF["overview"])
        self.assertEqual([row["id"] for row in wf.deliverables(self.p)], ["Q1-1", "Q1-2", "Q2-1"])

    def test_reanalysis_failure_and_identical_reply_preserve_current_plan(self):
        planned(self.store, self.p)
        selection = copy.deepcopy(self.p["selection"])
        baseline = quality.team_baseline(self.p)["fingerprint"]
        with patch.object(providers, "generate", return_value='{"questions": ['):
            failed = self.run_job(kind="quick", phase="analyze", provider=PROVIDER)
        self.assertEqual(failed["status"], "failed")
        with patch.object(providers, "generate", return_value=json.dumps(BRIEF, ensure_ascii=False)):
            complete = self.run_job(kind="quick", phase="analyze", provider=PROVIDER)
        self.assertEqual(complete["status"], "completed", complete["message"])
        self.assertEqual(self.p["selection"], selection)
        self.assertEqual(quality.team_baseline(self.p)["fingerprint"], baseline)

    def test_coverage_catches_a_second_delivery_within_a_covered_question(self):
        planned(self.store, self.p)
        coverage = {row["id"]: row for row in server.public(self.p)["delivery_coverage"]}
        self.assertEqual(coverage["Q1-1"]["tasks"], ["T1"])
        self.assertEqual(coverage["Q2-1"]["tasks"], ["T2"])
        self.assertEqual(coverage["Q2-1"]["sections"], ["W2"])
        self.assertEqual(coverage["Q1-2"]["tasks"], [])
        issues = quality.checks(self.p)["items"]
        self.assertTrue(any(item["title"] == "交付项缺少编程任务" and "Q1-2" in item["detail"] for item in issues))
        self.assertIn("| Q1-2 | 留出误差对照表 | 待关联 | 待关联 |", quality.handoff(self.p))

    def evidence(self, task, summary, verified):
        result = server.save_result(self.store, self.p, summary, "metrics.csv 第2行", [],
                                    provenance={"executed": True}, task_id=task)
        result["verified"] = verified
        self.store.save(self.p)
        return result["id"]

    def test_no_verified_evidence_for_current_question_returns_task_specific_gaps(self):
        planned(self.store, self.p)
        self.evidence("T1", "留出误差 0.35 kWh", False)
        self.evidence("T2", "噪声情景误差 0.86 kWh", True)
        with patch.object(providers, "generate") as generate:
            job = self.run_job(kind="paper", question="Q1", section="results", provider={"preset": "custom"})
        self.assertEqual(job["status"], "completed", job["message"])
        generate.assert_not_called()
        draft = self.p["artifacts"]["draft"]["data"]["paragraphs"][0]
        self.assertEqual(draft["evidence_ids"], [])
        self.assertIn("【待补", draft["body"])
        self.assertIn("predictions.csv", draft["missing"][0])
        self.assertTrue(any("Q1-2" in item for item in draft["missing"]))
        self.assertNotIn("0.86", exports.paper_text(self.p))

    def test_rewriting_one_section_keeps_the_other_section(self):
        planned(self.store, self.p)
        def reply(_cfg, _system, prompt):
            self.assertNotIn("仅用于第二问的噪声模型", prompt)
            value = {"body": "分段斜率对应高负载能耗变化。", "evidence_ids": [], "missing": [],
                     "review_points": ["核对阈值估计是否限定在训练集内。"]}
            return json.dumps(value, ensure_ascii=False)
        with patch.object(providers, "generate", side_effect=reply):
            for section in ("analysis", "model"):
                job = self.run_job(kind="paper", question="Q1", section=section, provider=PROVIDER)
                self.assertEqual(job["status"], "completed", job["message"])
        before = copy.deepcopy(self.p["artifacts"]["draft"]["data"]["paragraphs"])
        with patch.object(providers, "generate", return_value=json.dumps({
            "body": "在高负载下，固定斜率模型可能系统性低估能耗。", "evidence_ids": [], "missing": [],
            "review_points": ["说明能耗低估会怎样影响本问的预测用途。"],
        }, ensure_ascii=False)):
            job = self.run_job(kind="paper", question="Q1", section="analysis", provider=PROVIDER)
        self.assertEqual(job["status"], "completed", job["message"])
        after = self.p["artifacts"]["draft"]["data"]["paragraphs"]
        self.assertEqual(after[1], before[1])
        self.assertEqual(after[0]["id"], before[0]["id"])
        self.assertNotEqual(after[0]["body"], before[0]["body"])
        self.assertEqual(after[0]["sources"], ["NOTE"])

    def test_wrong_evidence_and_unsupported_number_are_rejected_before_commit(self):
        planned(self.store, self.p)
        own = self.evidence("T1", "留出 MAE 为 0.35 kWh", True)
        other = self.evidence("T2", "噪声情景 MAE 为 0.86 kWh", True)
        def reply(ref, error):
            return json.dumps({"body": f"在统一留出集上，MAE 为 {error} kWh。见{ref}，metrics.csv 第2行。",
                               "evidence_ids": [ref], "missing": ["待补基线误差"],
                               "review_points": ["确认训练与留出切分按时间排序。"]}, ensure_ascii=False)
        with patch.object(providers, "generate", side_effect=[reply(other, 0.86), reply(own, 0.99)]):
            job = self.run_job(kind="paper", question="Q1", section="results", provider=PROVIDER)
        self.assertEqual(job["status"], "failed")
        self.assertIn("证据中没有的数值", job["message"])
        self.assertNotIn("draft", self.p["artifacts"])
        with patch.object(providers, "generate", return_value=reply(own, 0.35)):
            job = self.run_job(kind="paper", question="Q1", section="results", provider=PROVIDER)
        self.assertEqual(job["status"], "completed", job["message"])
        self.assertIn(own, exports.paper_text(self.p))
        self.assertNotIn(other, exports.paper_text(self.p))


if __name__ == "__main__":
    unittest.main()
