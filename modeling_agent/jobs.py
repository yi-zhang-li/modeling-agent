"""Durable job status; provider secrets exist only in each worker's memory."""
from contextlib import contextmanager
import json
import threading
from uuid import uuid4

from . import assistant, paper, providers, questions, runner, workflow as wf
from .store import now


class Cancelled(Exception):
    pass


class Jobs:
    def __init__(self, store):
        self.store = store
        self.gate = threading.RLock()
        self.events = {}
        with store.connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, pid TEXT NOT NULL, state TEXT NOT NULL)")
            rows = conn.execute("SELECT id,state FROM jobs").fetchall()
            for jid, text in rows:
                state = json.loads(text)
                if state["status"] in ("queued", "running", "cancelling"):
                    state.update({"status": "interrupted", "message": "服务已重启。已完成的项目步骤保留；重新提供模型连接后可继续。", "updated": now()})
                    conn.execute("UPDATE jobs SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), jid))

    def save(self, job):
        job["updated"] = now()
        with self.store.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO jobs VALUES (?,?,?)", (job["id"], job["pid"], json.dumps(job, ensure_ascii=False)))

    def list(self, pid):
        with self.store.connect() as conn:
            rows = conn.execute("SELECT state FROM jobs WHERE pid=? ORDER BY rowid DESC LIMIT 30", (pid,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def active(self, pid):
        return next((j for j in self.list(pid) if j["status"] in ("queued", "running", "cancelling")), None)

    @contextmanager
    def editing(self, pid):
        with self.gate:
            if self.active(pid):
                raise ValueError("项目有正在运行的任务。请等待完成或取消任务后编辑。")
            yield

    def cancel(self, pid, jid):
        with self.gate:
            job = next((j for j in self.list(pid) if j["id"] == jid), None)
            if not job:
                raise ValueError("找不到任务。")
            event = self.events.get(jid)
            if event:
                event.set()
            return {"message": "已请求取消。模型请求完成当前调用后停止；隔离计算会尽快终止。"}

    def start(self, pid, data):
        kind = data.get("kind", "auto")
        if kind not in ("auto", "quick", "stage", "chat", "code", "run", "ocr", "paper",
                        "question-options", "question-handoff"):
            raise ValueError("未知任务类型。")
        with self.editing(pid):
            p = self.store.get(pid)
            if data.get("rev") != p["rev"]:
                raise ValueError("项目已更新，请刷新后重试。")
            if kind == "auto" and p["mode"] != "training":
                raise ValueError("自动研究流程仅用于训练模式。")
            if kind == "quick":
                phase = data.get("phase")
                if phase not in ("analyze", "routes", "handoff"):
                    raise ValueError("未知的首页任务。")
                if p["mode"] != "training" and phase != "analyze":
                    raise ValueError("参赛项目请在高级工作区逐项确认。")
                if phase == "handoff" and not p["selection"]:
                    raise ValueError("请先选定一条候选路线。")
            local_only = kind in ("run", "ocr")
            question_job = kind in ("question-options", "question-handoff")
            if question_job:
                question = data.get("question")
                if not isinstance(question, str):
                    raise ValueError("请选择当前题问。")
                questions.scope(p, question, handoff=kind == "question-handoff")
            if kind == "paper":
                question, section = data.get("question"), data.get("section")
                if not isinstance(question, str) or not isinstance(section, str):
                    raise ValueError("请选择当前题问与小节。")
                _, handoff = paper.scope(p, question, section)
                local_only = bool(handoff) or (section in paper.RESULT_SECTIONS and not any(
                    wf.evidence_usable(p, ev) and wf.evidence_question(p, ev) == question for ev in p["evidence"]
                ))
            cfg = {"protocol": "rules"} if local_only else providers.settings(data.get("provider", {}))
            role_cfg = {} if local_only else {
                role: providers.settings(value) for role, value in data.get("role_providers", {}).items()
                if role in ("modeler", "programmer", "writer", "reviewer") and isinstance(value, dict)
            }
            cfg["roles"] = role_cfg
            if question_job:
                roles = ("modeler", "programmer", "writer") if kind == "question-handoff" else ("modeler",)
                if any(role_cfg.get(role, cfg)["protocol"] == "rules" for role in roles):
                    raise ValueError("请先在模型连接页配置本问使用的云端或本地模型。")
            if kind == "quick":
                if not wf.problem_refs(p):
                    raise ValueError("请上传可读取的题目，或在首页粘贴题目文字。")
                roles = ("modeler", "programmer", "writer") if phase == "handoff" else ("modeler",)
                if any(role_cfg.get(role, cfg)["protocol"] == "rules" for role in roles):
                    raise ValueError("请先配置 DeepSeek 或其他 AI 模型。")
            if kind == "paper" and not local_only and role_cfg.get("writer", cfg)["protocol"] == "rules":
                raise ValueError("起草本节需要连接云端或本地大模型，请在模型连接页配置。")
            requested_role = data.get("role","modeler") if kind=="chat" else "programmer" if kind=="code" else "modeler"
            if kind in ("chat", "code") and role_cfg.get(requested_role,cfg)["protocol"] == "rules":
                raise ValueError("请先连接云端或本地大模型。")
            if kind == "stage" and data.get("stage") not in wf.STAGES:
                raise ValueError("未知生成环节。")
            compute = data.get("compute", "none")
            if compute not in ("none", "baseline", "python"):
                raise ValueError("未知计算模式。")
            if (kind == "auto" and compute == "python") or kind == "run":
                status = runner.readiness()
                if not status["ready"]:
                    raise ValueError(status["message"])
                if kind == "auto" and role_cfg.get("programmer",cfg)["protocol"] == "rules":
                    raise ValueError("自动生成实验程序需要连接大模型。")
            options = {k: data[k] for k in ("stage", "phase", "compute", "baseline", "message", "role", "timeout", "program_id", "repair", "source_id") if k in data}
            if kind == "paper":
                options.update(question=question, section=section)
            if question_job:
                options["question"] = question
            if kind == "quick" and options["phase"] == "routes" and data.get("refresh_routes") is True:
                options["refresh_routes"] = True
            displayed = role_cfg.get("writer", cfg) if kind == "paper" else cfg
            if question_job or kind == "quick" and phase == "analyze":
                displayed = role_cfg.get("modeler", cfg)
            job = {"id": uuid4().hex, "pid": pid, "kind": kind, "options": options,
                   "model": displayed.get("model", ""), "provider": displayed.get("label", "本机执行"),
                   "status": "queued", "message": "等待启动", "created": now(), "events": []}
            self.save(job)
            event = threading.Event()
            self.events[job["id"]] = event
            threading.Thread(target=self.worker, args=(job, cfg, event), daemon=True).start()
            return job

    def worker(self, job, cfg, event):
        from .server import model_stage, run_baseline, save_result
        p = self.store.get(job["pid"])
        options = job["options"]
        def config(role):
            return {**cfg.get("roles", {}).get(role, cfg), "on_retry": step}
        def stage_config(stage):
            return config("writer" if stage in ("writing","draft") else "reviewer" if stage=="review" else "programmer" if stage=="experiments" else "modeler")

        def check():
            if event.is_set():
                raise Cancelled()

        def step(text):
            check()
            job.update({"status": "running", "message": text})
            job["events"].append({"at": now(), "message": text})
            self.save(job)

        def save():
            self.store.save(p)

        def execute_program(program):
            step("在隔离环境中执行实验程序")
            result, files, provenance = runner.execute(self.store, p, program, options.get("timeout", 120), event.is_set)
            save_result(self.store, p, result["summary"], "result.json 及对应原始结果；源程序见 source/run.py",
                        files, result["metrics"], provenance)
            save()

        try:
            kind = job["kind"]
            if kind == "auto":
                for stage in wf.STAGES:
                    check()
                    if stage == "model" and not p["selection"]:
                        step("比较路线并给出训练用主方案")
                        assistant.choose_route(p, config("modeler"))
                        save()
                    if not wf.active(p, stage):
                        step("生成：" + wf.STAGES[stage][0])
                        model_stage(self.store, p, stage, stage_config(stage))
                    else:
                        step("沿用当前版本：" + wf.STAGES[stage][0])
                    if stage == "experiments":
                        if options.get("compute") == "baseline":
                            step("运行指定的回归基线")
                            run_baseline(self.store, p, options.get("baseline") or {}, reuse=True)
                            save()
                        elif options.get("compute") == "python":
                            program = next((c for c in reversed(p.get("programs", [])) if assistant.program_current(p, c)), None)
                            if not program:
                                step("依据实验计划生成 Python 程序")
                                program = assistant.generate_program(p, config("programmer"))
                                save()
                            if not any(e.get("provenance", {}).get("code_sha256") == program["sha256"]
                                       and wf.evidence_available(p, e) for e in p["evidence"]):
                                try:
                                    execute_program(program)
                                except runner.ExecutionError:
                                    save()
                                    check()
                                    if not options.get("repair"):
                                        raise
                                    step("依据运行日志修复程序（最多一次，保留模型与验证方法）")
                                    program = assistant.repair_program(p, config("programmer"), program)
                                    save()
                                    execute_program(program)
            elif kind == "quick":
                phase = options["phase"]
                stages = {"analyze": ("brief",), "routes": ("brief", "routes"),
                          "handoff": ("model", "experiments", "writing")}[phase]
                for stage in stages:
                    check()
                    refresh = phase == "analyze" or stage == "routes" and options.get("refresh_routes", False)
                    if refresh or not wf.active(p, stage):
                        step("生成：" + wf.STAGES[stage][0])
                        model_stage(self.store, p, stage, {**stage_config(stage), "quick": True,
                                                          "deep_analysis": phase == "analyze"})
                job["message"] = {
                    "analyze": "题目分析已完成，可以核对每问和交付项。",
                    "routes": "候选路线已生成，请选一条。",
                    "handoff": "数学模型、编程任务和论文写法已生成。",
                }[phase]
            elif kind == "paper":
                question, section = options["question"], options["section"]
                title = question + " · " + paper.SECTIONS[section][0]
                step("起草 " + title)
                paragraph, origin, log_id = paper.compose(p, config("writer"), question, section)
                check()
                paper.save_section(p, paragraph, origin, log_id)
                save()
                job["message"] = title + (" 已登记待补项。" if origin == "待补提示" else " 草稿已更新。")
            elif kind in ("question-options", "question-handoff"):
                q = options["question"]
                if kind == "question-options":
                    step(f"{q} · 比较模型和算法")
                    result = questions.generate_options(p, config("modeler"), q)
                    key, label = "options", "候选路线"
                else:
                    result = questions.generate_handoff(p, config, q, step)
                    key, label = "packet", "三角色交接"
                check()
                questions.record(p, q, key, result)
                save()
                job["message"] = f"{q} · {label}已生成。"
            elif kind == "stage":
                step("生成：" + wf.STAGES[options["stage"]][0])
                model_stage(self.store, p, options["stage"], stage_config(options["stage"]))
            elif kind == "chat":
                step("结合题目、当前方案和实验记录进行讨论")
                assistant.chat(p, config(options.get("role", "modeler")), str(options.get("message", "")), options.get("role", "modeler"))
                save()
            elif kind == "code":
                step("依据当前实验计划生成程序")
                assistant.generate_program(p, config("programmer"))
                save()
            elif kind == "ocr":
                from . import intake
                step("识别附件文字；识别后请核对公式、数字和题问")
                intake.ocr(self.store,p,options.get("source_id"))
            elif kind == "run":
                program = next((c for c in p.get("programs", []) if c["id"] == options.get("program_id")), None)
                if not program:
                    raise ValueError("找不到待运行的程序。")
                execute_program(program)
            check()
            job["status"] = "completed"
            if kind not in ("quick", "paper", "question-options", "question-handoff"):
                job["message"] = "任务已完成。生成内容及实验结果保留核验状态。"
        except Cancelled:
            job.update({"status": "cancelled", "message": "已停止；已完成步骤保留。"})
        except Exception as exc:
            # Persist partial logs, source revisions, and execution diagnostics.
            try:
                save()
            except Exception:
                pass
            message = str(exc) if isinstance(exc, (ValueError, providers.ProviderError)) else "任务异常，请重新加载项目查看已保存进度。"
            job.update({"status": "cancelled" if event.is_set() else "failed", "message": message[:2000]})
        finally:
            self.save(job)
            with self.gate:
                self.events.pop(job["id"], None)
