"""Regression tests for explicit per-question choice and exportable role handoffs."""
import copy
import io
import json
from tempfile import TemporaryDirectory
import time
import unittest
from zipfile import ZipFile
from unittest.mock import patch

from modeling_agent import backup, exports, providers, quality, questions, server, workflow as wf
from modeling_agent.jobs import Jobs
from modeling_agent.store import Store
from test_v06 import BRIEF, NOTES, PROVIDER


def choices():
    first = {
        "name": "单斜率回归", "kind": "baseline", "idea": "以负载的边际效应给出可复算的参考误差。",
        "algorithms": ["普通最小二乘，适用于稳定误差方差。", "Huber 回归，降低孤立异常值影响。"],
        "needs": "训练段的负载和能耗", "cost": "单次拟合和留出评价",
        "innovation": "参考误差用于检验阈值结构的贡献。",
        "trial": "固定时间留出，检查高负载系统性残差。", "fallback": "时间覆盖不足时报告无法外推。",
    }
    return {"comparison": "同一时间留出和 MAE 口径", "limits": "合成样本不足以支持更多机制的可靠比较。",
            "routes": [first, {**first, "name": "分段负载回归", "kind": "recommended",
                               "idea": "用阈值分离高、低负载区间的能耗斜率。"}]}


def model_design(covers):
    return {
        "steps": ["核对负载与能耗的同一时段配对。", "固定留出划分，训练段选择阈值并拟合斜率。"],
        "variables": ["L_i 是第 i 时段负载，kW。", "E_i 是同一时段的能耗，kWh。"],
        "inputs": ["energy.csv 的 period、load 和 energy。period 为时间键。"],
        "formulas": [{"equation": "E_i = a + b L_i + c max(0, L_i - k)",
                      "meaning": "阈值右侧斜率为 b+c，用于计算预测能耗。", "covers": covers}],
        "solver": "在训练段遍历可行阈值并做最小二乘，留出段只预测。",
        "check": "手算阈值左右的预测，确认阈值处连续且能耗单位为 kWh。",
        "innovation": {"change": "允许负载越过阈值后斜率改变。", "baseline": "固定时间切分下的单斜率回归。",
                       "ablation": "将 c 固定为零并重估其余参数。", "metric": "留出 MAE，单位 kWh。",
                       "falsify": "若留出误差未改善，则仅报告拟合差异。"},
        "missing": [],
    }


def programming(covers, kind="scatter", reused=None):
    figure = {"type": kind, "result_id": "R1", "fields": ["predicted"],
              "purpose": "检查留出预测的系统性偏差。" if kind == "scatter" else "定位噪声增大时的误差转折。",
              "axes": "横轴为留出情景，纵轴为 predicted，单位 kWh。",
              "filter": "仅使用同一留出段样本。", "export": "figures/prediction.pdf，宽 130 mm。"}
    results = [
        {"id": "R1", "covers": covers, "file": "output/predictions.csv", "grain": "每时段每情景一行，period、scenario 为键。",
         "fields": ["period", "scenario", "actual", "predicted"], "units": "actual、predicted 使用 kWh。",
         "acceptance": "核对记录数、主键唯一、时间留出和预测可复算。"},
        {"id": "V1", "covers": [], "file": "output/validation.csv", "grain": "每场景及方法一行。",
         "fields": ["scenario", "method", "mae"], "units": "mae 使用 kWh。",
         "acceptance": "使用同一留出集从逐时段误差复算 MAE。"},
    ]
    return {"results": results, "figures": [] if reused else [figure], "figure_refs": reused or [],
            "reproduce": "python solve.py --input energy.csv --output output。保存配置、划分、依赖和日志。"}


def writing(q, covers, figures=None):
    return {"writing": [
        {"section": name, "point": "将负载结构与留出条件落实到本问。",
         "covers": covers if name == "结果与检验" else [],
         "result_ids": ["R1", "V1"] if name == "结果与检验" else [],
         "figure_ids": (figures or [q + "-F1"]) if name == "结果与检验" else [],
         "approach": "先写题目要求，再说明阈值如何进入预测，引用留出结果与检验。",
         "caution": "待填验证表的 mae 和工况。勿把训练误差写成样本外表现。"}
        for name in questions.WRITING_SECTIONS
    ]}


class PerQuestionChecks(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.p = self.store.create("逐问协作合成测试", "training")
        server.action(self.store, self.p, "notes", {"notes": NOTES})
        brief = copy.deepcopy(BRIEF)
        brief["questions"].append({
            **brief["questions"][0], "id": "Q3", "ask": "单独描述设备间差异",
            "deliverables": ["设备间差异表"],
        })
        wf.commit(self.p, "brief", brief, "合成题面")
        self.store.save(self.p)
        self.jobs = Jobs(self.store)

    def run_job(self, **options):
        pid = self.p["id"]
        job = self.jobs.start(pid, {"rev": self.p["rev"], **options})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = next(row for row in self.jobs.list(pid) if row["id"] == job["id"])
            if state["status"] in ("completed", "failed"):
                self.p = self.store.get(pid)
                return state
            time.sleep(0.02)
        self.fail("后台任务未完成")

    def decide(self, q, **extra):
        server.action(self.store, self.p, "question-decision", {
            "question": q, "model": "分段负载回归", "algorithm": "训练段阈值搜索与最小二乘",
            "bounds": "保留同一留出集。禁止使用留出段调参。", "owner": "队员甲",
            "rationale": "用可验证的斜率差解释能耗变化。", **extra,
        })

    def generate_packet(self, q, kind="scatter", reused=None, side_effect=None):
        covers = [row["id"] for row in wf.deliverables(self.p) if row["question"] == q]
        payloads = side_effect or [model_design(covers), programming(covers, kind, reused),
                                   writing(q, covers, reused)]
        with patch.object(providers, "generate", side_effect=[json.dumps(item, ensure_ascii=False) for item in payloads]) as call:
            job = self.run_job(kind="question-handoff", question=q, provider=PROVIDER)
        return job, call

    def test_options_require_an_explicit_decision_and_keep_other_questions_unselected(self):
        with self.assertRaisesRegex(ValueError, "团队确认"):
            self.run_job(kind="question-handoff", question="Q1", provider=PROVIDER)
        with patch.object(providers, "generate", return_value=json.dumps(choices(), ensure_ascii=False)) as call:
            job = self.run_job(kind="question-options", question="Q1", provider=PROVIDER)
        self.assertEqual(job["status"], "completed", job["message"])
        self.assertEqual(call.call_count, 1)
        item = questions.current(self.p)["Q1"]
        self.assertEqual(item["options"]["routes"][1]["id"], "Q1-M2")
        self.assertIsNone(item["decision"])
        self.assertIsNone(questions.current(self.p)["Q2"]["options"])
        with self.assertRaisesRegex(ValueError, "候选路线"):
            self.decide("Q1", route_id="Q2-M2")
        self.decide("Q1", route_id="Q1-M2")
        self.assertIsNone(questions.current(self.p)["Q1"]["packet"])
        self.assertIsNone(self.p["selection"])
        self.assertIsNone(questions.current(self.p)["Q2"]["decision"])

    def test_three_role_exports_use_the_same_plan_and_contain_full_specs(self):
        self.decide("Q1")
        job, call = self.generate_packet("Q1")
        self.assertEqual(job["status"], "completed", job["message"])
        self.assertEqual(call.call_count, 3)
        self.assertFalse(self.p.get("programs"))
        self.assertFalse(self.p["evidence"])
        self.assertEqual(set(self.p["artifacts"]), {"brief"})
        item = questions.current(self.p)["Q1"]
        documents = questions.documents(self.p, "Q1", item)
        for content in documents.values():
            self.assertIn(item["decision"]["id"], content)
            self.assertIn(item["packet"]["id"], content)
        prompt = documents["programming"]
        for token in ("max(0, L_i - k)", "output/predictions.csv", "predicted", "kWh", "Q1-F1",
                      "figures/prediction.pdf", "python solve.py", "禁止使用留出段调参"):
            self.assertIn(token, prompt)
        self.assertIn("Q1-V1", documents["writing"])
        coverage = quality.delivery_coverage(self.p)
        self.assertEqual(coverage[0]["tasks"], ["Q1-R1"])
        self.assertEqual(coverage[0]["sections"], ["Q1-W3"])
        raw = exports.project_zip(self.p, self.store)
        with ZipFile(io.BytesIO(raw)) as archive:
            self.assertEqual(archive.read("questions/Q1/programming.md").decode(), prompt)
            self.assertEqual(json.loads(archive.read("questions/figures.json"))[0]["id"], "Q1-F1")
        restored = backup.restore(self.store, raw)
        self.assertEqual(questions.current(restored)["Q1"]["packet"]["id"], item["packet"]["id"])

    def test_same_type_is_rejected_then_existing_figure_can_be_reused(self):
        self.decide("Q1")
        self.assertEqual(self.generate_packet("Q1")[0]["status"], "completed")
        self.decide("Q2")
        covers = ["Q2-1"]
        conflict = programming(covers)
        fixed = programming(covers, reused=["Q1-F1"])
        job, call = self.generate_packet("Q2", side_effect=[
            model_design(covers), conflict, fixed, writing("Q2", covers, ["Q1-F1"])
        ])
        self.assertEqual(job["status"], "completed", job["message"])
        self.assertEqual(call.call_count, 4)
        self.assertIn("图型 散点与拟合诊断 已由 Q1-F1 使用", call.call_args_list[2].args[2])
        state = questions.current(self.p)
        self.assertEqual(state["Q2"]["packet"]["figure_sources"], {"Q1": state["Q1"]["packet"]["id"]})
        self.assertEqual(len(questions.figure_register(state)), 1)

    def test_redecision_invalidates_dependent_work_but_not_an_independent_question(self):
        for q, kind in (("Q1", "scatter"), ("Q2", "contour"), ("Q3", "bar")):
            self.decide(q)
            covers = [row["id"] for row in wf.deliverables(self.p) if row["question"] == q]
            spec = programming(covers, kind)
            if q == "Q3":
                spec["figures"][0]["purpose"] = "比较不同设备的误差分布。"
            job, _ = self.generate_packet(q, side_effect=[model_design(covers), spec, writing(q, covers)])
            self.assertEqual(job["status"], "completed", job["message"])
        before = questions.current(self.p)
        self.decide("Q1", algorithm="固定阈值后采用稳健回归")
        after = questions.current(self.p)
        self.assertIsNone(after["Q1"]["packet"])
        self.assertIsNone(after["Q2"]["packet"])
        self.assertEqual(after["Q2"]["decision"], before["Q2"]["decision"])
        self.assertEqual(after["Q3"]["packet"], before["Q3"]["packet"])

    def test_invalid_replacement_does_not_erase_the_last_valid_packet(self):
        self.decide("Q1")
        self.assertEqual(self.generate_packet("Q1")[0]["status"], "completed")
        current = questions.current(self.p)["Q1"]["packet"]["id"]
        covers = ["Q1-1", "Q1-2"]
        invalid = writing("Q1", ["Q1-1"])
        job, _ = self.generate_packet("Q1", side_effect=[model_design(covers), programming(covers), invalid, invalid])
        self.assertEqual(job["status"], "failed")
        self.assertIn("各交付项", job["message"])
        self.assertEqual(questions.current(self.p)["Q1"]["packet"]["id"], current)
