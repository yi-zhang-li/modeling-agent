"""Regression coverage for truncated DeepSeek replies and the new home workflow."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import MagicMock, patch

from modeling_agent import providers, workflow
from modeling_agent.jobs import Jobs
from modeling_agent.server import action
from modeling_agent.store import Store


EXAMPLE = {
    "brief": {"questions": [{"id": "Q1", "ask": "按时间顺序预测设备能耗"}]},
    "routes": {"routes": [{
        "id": "R1", "name": "分段负载回归", "questions": ["Q1"],
        "idea": "拟合低负载与高负载下的能耗变化", "formulation": "E = a + bL + c max(L-k,0)",
        "algorithms": ["最小二乘网格搜索", "Huber 损失拟合"], "baseline": "单段线性回归",
        "innovation": "检验阈值变化机制", "pilot": "固定留出集比较两模型 MAE",
        "stop_if": "阈值不稳定或留出误差无改善",
    }]},
    "model": {"models": [{
        "id": "M1", "question": "Q1", "name": "分段负载回归",
        "variables": ["L 为负载", "E 为能耗"], "equations": ["E = a + bL + c max(L-k,0)"],
        "solver": "训练集内搜索 k，最小二乘估计系数",
    }]},
    "experiments": {"tasks": [{
        "id": "T1", "question": "Q1", "goal": "比较留出误差",
        "procedure": ["按时序切分", "只用训练数据估计参数"],
        "outputs": ["predictions.csv", "metrics.json"], "figure": "按时间绘制真实值和预测值",
        "acceptance": "统一留出集，复算 MAE",
    }]},
    "writing": {"sections": [{
        "id": "W1", "question": "Q1", "heading": "能耗预测方法与验证",
        "claim": "检验分段模型是否改善留出误差",
        "outline": ["先说明单一斜率的局限，再写阈值估计和同样本对照"],
        "missing": ["实际留出误差"],
    }]},
}


class ReplyRecovery(unittest.TestCase):
    def test_deepseek_length_retry_preserves_budget(self):
        cfg = providers.settings({"preset": "deepseek", "model": "deepseek-flash",
                                  "key": "test-only", "max_tokens": 1024})
        responses = [
            {"choices": [{"finish_reason": "length", "message": {"content": '{"answer":'}}]},
            {"choices": [{"finish_reason": "stop", "message": {"content": '{"answer":"完整回复"}'}}]},
        ]
        opened = []
        def open_request(request, **_kwargs):
            opened.append(json.loads(request.data))
            result = MagicMock()
            result.__enter__.return_value.read.return_value = json.dumps(responses.pop(0)).encode()
            return result

        with patch.object(providers, "build_opener") as factory:
            factory.return_value.open.side_effect = open_request
            value = workflow.ask_json(cfg, "仅输出 JSON", "生成简短答复", reasoning=True)
        self.assertEqual(value["answer"], "完整回复")
        self.assertEqual([r["thinking"]["type"] for r in opened], ["enabled", "disabled"])
        self.assertEqual([r["max_tokens"] for r in opened], [1024, 1024])
        self.assertTrue(all(r["response_format"] == {"type": "json_object"} for r in opened))

    def test_blank_and_invalid_are_bounded_and_auth_is_not_retried(self):
        cfg = {"preset": "deepseek"}
        with patch.object(providers, "generate", side_effect=[
            providers.IncompleteReply("空正文"), '{"routes":'
        ]) as generate:
            with self.assertRaisesRegex(ValueError, "自动重试后"):
                workflow.ask_json(cfg, "", "")
            self.assertEqual(generate.call_count, 2)
        with patch.object(providers, "generate", side_effect=providers.ProviderError("HTTP 401")) as generate:
            with self.assertRaisesRegex(providers.ProviderError, "401"):
                workflow.ask_json(cfg, "", "")
            self.assertEqual(generate.call_count, 1)

    def test_home_routes_selection_handoff_and_resume(self):
        with TemporaryDirectory() as temp:
            store = Store(Path(temp))
            project = store.create("合成测试", "training")
            action(store, project, "notes", {"notes": "问题1：按时间顺序预测设备能耗。"})
            jobs = Jobs(store)
            calls = []

            def model_response(_cfg, _system, prompt):
                stage = next(stage for stage, (title, *_rest) in workflow.STAGES.items()
                             if "当前环节：" + title in prompt)
                calls.append(stage)
                if stage == "routes" and calls.count(stage) == 1:
                    return '{"routes": ['
                return json.dumps(EXAMPLE[stage], ensure_ascii=False)

            def run(phase):
                current = store.get(project["id"])
                job = jobs.start(project["id"], {"kind": "quick", "phase": phase, "rev": current["rev"],
                                 "provider": {"preset": "deepseek", "model": "deepseek-flash", "key": "test-only"}})
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    current = next(item for item in jobs.list(project["id"]) if item["id"] == job["id"])
                    if current["status"] in ("completed", "failed"):
                        self.assertEqual(current["status"], "completed", current)
                        return current
                    time.sleep(.02)
                self.fail("后台任务没有结束")

            with patch.object(providers, "generate", side_effect=model_response):
                completed = run("routes")
                self.assertTrue(any("重试一次" in event["message"] for event in completed["events"]))
                current = store.get(project["id"])
                self.assertEqual(set(current["artifacts"]), {"brief", "routes"})
                self.assertIsNone(current["selection"])
                action(store, current, "choose", {"id": "R1", "owner": "团队", "note": "满足题目约束"})
                run("handoff")
                run("handoff")
            self.assertEqual(calls, ["brief", "routes", "routes", "model", "experiments", "writing"])
            result = store.get(project["id"])
            self.assertEqual(result["plan_version"], 1)
            self.assertEqual(result["evidence"], [])
            self.assertIn("实际留出误差", result["artifacts"]["writing"]["data"]["sections"][0]["missing"])
