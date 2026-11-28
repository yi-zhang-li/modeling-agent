"""Loopback-only web application for the modeling workbench."""
import argparse
import json
import mimetypes
import os
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit, parse_qs, unquote

from . import data_tools as dt, exports, providers, workflow as wf
from .store import Conflict, Store, now
from . import assistant, runner, intake, connections, quality, knowledge, backup, paper, questions, question_results, __version__
from . import output_versions, result_audit
from .jobs import Jobs

WEB = Path(__file__).with_name("web")
SOURCE_TYPES = {".txt", ".md", ".pdf", ".csv", ".tsv", ".xlsx", ".docx"}
RESULT_TYPES = question_results.FILE_TYPES
MAX_REQUEST = 18 * 1024 * 1024


def as_text(data, key):
    return str(data.get(key) or "").strip()


def link(p, path):
    return f"/api/projects/{p['id']}/files/{path}"


def public(p):
    safe = dict(p)
    safe.pop("question_results", None)
    safe["sources"] = [{**s, "pages": [{"page": a["page"], "has_text": bool(a["text"])} for a in s["pages"]],
                        "url": link(p, s["id"])} for s in p["sources"]]
    safe["evidence"] = [{**ev, "usable": wf.evidence_usable(p, ev), "question": wf.evidence_question(p, ev),
                         "files": [{**f, "url": link(p, f["id"])} for f in ev["files"]]}
                        for ev in p["evidence"]]
    safe["delivery_coverage"] = quality.delivery_coverage(p)
    state = questions.current(p)
    ledger = question_results.ledger(p, state)
    snapshots = output_versions.snapshots(p, state, ledger)
    safe["question_drafts"] = paper.question_sections(p, state, snapshots)
    safe["has_paper"] = bool(paper.export_rows(p, safe["question_drafts"]))
    safe["question_work"] = state
    def attach(result):
        file = result["file"]
        return {**result, "file": {**file, "url": link(p, file["id"])}}
    for q, item in safe["question_work"].items():
        rows, history = ledger[q]["rows"], ledger[q]["history"]
        item["results"] = [{**row, "evidence": attach(row["evidence"]) if row["evidence"] else None} for row in rows]
        item["result_history"] = [attach(entry) for entry in history]
        item["output_fingerprint"] = snapshots.get(q, {}).get("fingerprint", "")
        item["upstream_results"] = ledger[q]["upstream"]
    return safe


def validate_stage(body):
    stage = body.get("stage")
    if stage not in wf.STAGES:
        raise ValueError("未知的流程环节。")
    return stage


def current_tasks(p):
    task = wf.active(p, "experiments")
    if not task or not p["selection"]:
        raise ValueError("请先确认主方案并生成实验任务。")
    if p["mode"] == "contest" and not task["approved"]:
        raise ValueError("参赛模式下，请先核验当前实验任务。")
    return task


def model_stage(store, p, stage, cfg):
    log_count = len(p["logs"])
    try:
        wf.generate(p, stage, cfg)
    except (ValueError, providers.ProviderError):
        if len(p["logs"]) > log_count:
            store.save(p)
        raise
    store.save(p)


def require_task_id(tasks, task_id):
    if not any(row["id"] == task_id and row["question"] for row in tasks["data"]["tasks"]):
        raise ValueError("请选择当前方案中已关联题问的实验任务。")
    return task_id


def save_result(store, p, summary, location, attachments, metrics=None, provenance=None, task_id=""):
    task = current_tasks(p)
    if task_id:
        require_task_id(task, task_id)
    files = []
    for name, ext, content in attachments:
        item = dt.metadata(name, ext, content, "F")
        store.write_blob(p["id"], item["id"], content)
        files.append(item)
    ev = {"id": dt.identifier("E"), "summary": summary[:3000], "location": location[:1000],
          "plan_version": p["selection"]["version"], "task_artifact_id": task["id"],
          "verified": False, "at": now(), "files": files}
    if task_id:
        ev["task_id"] = task_id
    if metrics is not None:
        ev["metrics"] = metrics
    if provenance is not None:
        ev["provenance"] = provenance
    p["evidence"].append(ev)
    wf.stale(p, ("writing", "draft", "review"), "实验结果已更新。")
    return ev


def run_baseline(store, p, data, reuse=False):
    task = current_tasks(p)
    item = next((s for s in p["sources"] if s["id"] == data.get("id")), None)
    if not item:
        raise ValueError("请选择已导入的数据表。")
    settings = [as_text(data, field) for field in ("sheet", "feature", "target", "split")]
    if reuse and any(ev["task_artifact_id"] == task["id"] and
                     ev.get("provenance", {}).get("source_id") == item["id"] and
                     [ev["provenance"].get(k) for k in ("sheet", "feature", "target", "split")] == settings
                     for ev in p["evidence"]):
        return False
    metrics, prediction = dt.linear_baseline(store.blob(p["id"], item["id"]).read_bytes(), item["ext"], *settings)
    baseline, main = metrics["metrics"]
    prov = {"source_id": item["id"], "sha256": item["sha256"], "task": "single_feature_ols_v1", "executed": True, **metrics}
    replay = """from pathlib import Path
import json
import hashlib
import data_tools as dt
root = Path(__file__).resolve().parents[3]
cfg = json.loads(Path(__file__).with_name('input.json').read_text(encoding='utf-8'))
content = (root / 'sources' / cfg['source_file']).read_bytes()
assert hashlib.sha256(content).hexdigest() == cfg['sha256'], 'Source hash mismatch'
metrics, predictions = dt.linear_baseline(content, cfg['ext'], cfg['sheet'], cfg['feature'], cfg['target'], cfg['split'])
print(json.dumps(metrics, ensure_ascii=False, indent=2))
Path('reproduced-predictions.csv').write_bytes(dt.prediction_csv(predictions))
"""
    replay_cfg = {"source_file": item["id"] + "_" + item["name"], "sha256": item["sha256"], "ext": item["ext"],
                  **dict(zip(("sheet", "feature", "target", "split"), settings))}
    save_result(store, p,
                f"留出 {metrics['test']} 行。训练均值 MAE {baseline['MAE']:.6g}，单变量回归 MAE {main['MAE']:.6g}。",
                "metrics.json 的 metrics；predictions.csv 按 source_row 追溯。",
                [("metrics.json", ".json", json.dumps(prov, ensure_ascii=False, indent=2).encode()),
                 ("predictions.csv", ".csv", dt.prediction_csv(prediction)),
                 ("observed-vs-predicted.svg", ".svg", dt.prediction_svg(prediction)),
                 ("source/data_tools.py", ".py", Path(dt.__file__).read_bytes()),
                 ("source/reproduce.py", ".py", replay.encode()),
                 ("source/input.json", ".json", json.dumps(replay_cfg, ensure_ascii=False).encode())],
                metrics["metrics"], prov)
    return True


def action(store, p, op, data):
    if op == "notes":
        value = as_text(data, "notes")[:30000]
        if value != p["notes"]:
            p["notes"] = value
            wf.inputs_changed(p, "项目材料或约束已更新。")
    elif op == "upload":
        name, ext, contents = dt.read_upload(data, SOURCE_TYPES)
        item = dt.ingest(name, ext, contents)
        store.write_blob(p["id"], item["id"], contents)
        p["sources"].append(item)
        wf.inputs_changed(p, "源附件已更新。")
    elif op == "contract":
        quality.contract(p,data)
    elif op == "source-text":
        source=next((s for s in p["sources"] if s["id"]==data.get("id")),None)
        if not source: raise ValueError("找不到附件。")
        text=as_text(data,"text")
        if not text or len(text)>60000: raise ValueError("补充文字需为 1–60,000 字。")
        source.update(pages=[{"page":1,"text":text}],needs_ocr=False)
        source["warnings"]=["当前文字由团队手动校订；页码为补充文本的定位页。"]
        wf.inputs_changed(p,"附件识别文字已校订。")
    elif op == "reference":
        title,url=as_text(data,"title"),as_text(data,"url")
        if not title or urlsplit(url).scheme not in ("http","https") or not urlsplit(url).hostname:
            raise ValueError("填写题名及有效 HTTP(S) 原文或 DOI 链接。")
        if len(p.get("references",[]))>=100: raise ValueError("单项目最多登记 100 篇参考文献。")
        p.setdefault("references",[]).append({"id":dt.identifier("REF"),"title":title[:500],"url":url[:2000],
                                              "note":as_text(data,"note")[:3000],"verified":data.get("verified") is True})
        wf.stale(p,("writing","draft","review"),"参考文献登记已更新。")
    elif op == "remove-reference":
        p["references"]=[r for r in p.get("references",[]) if r["id"]!=data.get("id")]
        wf.stale(p,("writing","draft","review"),"参考文献已更新。")
    elif op == "detach":
        file_id = data.get("id")
        if not any(s["id"] == file_id for s in p["sources"]):
            raise ValueError("找不到此源附件。")
        p["sources"] = [s for s in p["sources"] if s["id"] != file_id]
        p["contracts"]=[c for c in p.get("contracts",[]) if c["source_id"]!=file_id]
        wf.inputs_changed(p, "已移除一份源附件。")
    elif op == "generate":
        stage = validate_stage(data)
        model_stage(store, p, stage, providers.settings(data.get("provider", {})))
        return p
    elif op == "auto":
        if p["mode"] != "training":
            raise ValueError("自动草案流程适用于训练模式。")
        cfg = providers.settings(data.get("provider", {}))
        for stage in wf.STAGES:
            if stage == "experiments" and not p["selection"]:
                routes = wf.active(p, "routes")["data"]["routes"]
                wf.choose(p, routes[0]["id"], "训练流程", "自动选首条候选，仅作可更换的草案。")
                store.save(p)
            if not wf.active(p, stage):
                model_stage(store, p, stage, cfg)
            baseline = data.get("baseline")
            if stage == "experiments" and isinstance(baseline, dict) and run_baseline(store, p, baseline, reuse=True):
                store.save(p)
        return p
    elif op == "edit":
        stage = validate_stage(data)
        wf.required(p, stage)
        old = wf.active(p, stage)
        log_id = old.get("log_id") if old else None
        wf.commit(p, stage, data.get("content"), "人工编辑", log_id)
        for row in p["logs"]:
            if row["id"] == log_id:
                row.update({"status": "人工修改，待核验", "review_note": ""})
    elif op == "choose":
        wf.choose(p, as_text(data, "id"), as_text(data, "owner"), as_text(data, "note"))
    elif op == "question-decision":
        questions.decide(p, as_text(data, "question"), data)
    elif op == "question-result-review":
        question_results.review(store, p, data)
    elif op == "question-result-audit":
        result_audit.audit(store, p, data)
    elif op == "approve":
        wf.approve(p, validate_stage(data), as_text(data, "owner"), as_text(data, "note"))
    elif op == "evidence":
        tasks = current_tasks(p)
        task_id = as_text(data, "task_id")
        if task_id:
            require_task_id(tasks, task_id)
        attachment = dt.read_upload(data, RESULT_TYPES)
        summary, location = as_text(data, "summary"), as_text(data, "location")
        if not summary or not location:
            raise ValueError("请填写证据摘要和文件内位置，例如表名、列与行。")
        save_result(store, p, summary, location, [attachment], task_id=task_id)
    elif op == "verify":
        tasks = current_tasks(p)
        ev = next((x for x in p["evidence"] if x["id"] == data.get("id")), None)
        if not ev or ev["plan_version"] != p["selection"]["version"] or ev["task_artifact_id"] != tasks["id"]:
            raise ValueError("只可核验属于当前方案和实验任务版本的证据。")
        owner, note = as_text(data, "owner"), as_text(data, "note")
        if not owner or not note:
            raise ValueError("请填写核验人和核验说明。")
        if not isinstance(data.get("verified"), bool):
            raise ValueError("缺少核验操作。")
        if data["verified"]:
            task_id = as_text(data, "task_id") or ev.get("task_id", "")
            if task_id:
                ev["task_id"] = require_task_id(tasks, task_id)
            elif not wf.evidence_question(p, ev):
                raise ValueError("请为这条结果选择对应的题问与实验任务。")
        ev.update({"verified": data["verified"], "reviewer": owner[:120], "review_note": note[:2000], "reviewed_at": now()})
        wf.stale(p, ("writing", "draft", "review"), "证据核验状态已更新。")
    elif op == "baseline":
        run_baseline(store, p, data)
    elif op == "save-program":
        assistant.save_program(p, data.get("code"), data.get("title"), "人工编辑或导入")
    elif op == "log":
        values = {k: as_text(data, k) for k in ("tool", "model", "stage", "prompt_excerpt", "status", "review_note")}
        if not all(values.values()):
            raise ValueError("请填写工具、型号、使用环节、提示方式、采纳状态和核验说明。")
        p["logs"].append({"id": dt.identifier("L"), "at": now(), **{k: v[:2400] for k, v in values.items()}})
    else:
        raise ValueError("未知操作。")
    return store.save(p)


class Handler(BaseHTTPRequestHandler):
    def reply(self, content, mime, code=200, attachment=None):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        if attachment:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(attachment, safe='')}")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, content, code=200):
        self.reply(json.dumps(content, ensure_ascii=False, allow_nan=False).encode(), "application/json; charset=utf-8", code)

    def read_json(self):
        if self.headers.get("X-Modeling-Client") != "local-app":
            raise ValueError("请求缺少本地客户端标记。")
        if self.headers.get_content_type() != "application/json":
            raise ValueError("请求类型应为 JSON。")
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= MAX_REQUEST:
            raise ValueError("请求过大或为空。")
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError("请求应为 JSON 对象。")
        return body

    def read_binary(self):
        if self.headers.get("X-Modeling-Client")!="local-app": raise ValueError("缺少客户端标记。")
        length=int(self.headers.get("Content-Length","0"))
        if not 0<length<=intake.MAX_FILE: raise ValueError("文件最大 40 MB，且不能为空。")
        raw=self.rfile.read(length)
        if len(raw)!=length: raise ValueError("文件上传不完整，请重新上传。")
        return raw

    def handle_request(self, method):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        preview = bool(getattr(self.server,"preview",False))
        if not preview and host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self.send_json({"error": "请使用本机启动地址访问。"}, 403)
            return
        origin = self.headers.get("Origin")
        if origin and (urlsplit(origin).netloc != host or urlsplit(origin).scheme not in ("http","https")):
            self.send_json({"error": "跨站请求被拦截。"}, 403)
            return
        path = urlsplit(self.path).path
        parts = path.strip("/").split("/")
        query=parse_qs(urlsplit(self.path).query)
        store = self.server.store
        pages=("/", "/workbench","/questions","/projects","/materials","/models","/modeling","/experiments","/paper","/knowledge","/review","/settings")
        if method == "GET" and path in pages + ("/style.css", "/app.js"):
            name = "index.html" if path in pages else parts[0]
            mime = {"index.html": "text/html", "style.css": "text/css", "app.js": "text/javascript"}[name]
            self.reply((WEB / name).read_bytes(), mime + "; charset=utf-8")
        elif method == "GET" and path == "/api/meta":
            self.send_json({"presets": [{"id": k, "label": v[0], "protocol": v[1], "url": v[2], "env": v[3]}
                                        for k, v in providers.PRESETS.items()],
                            "protocols": list(providers.PROTOCOLS),
                            "stages": {k: {"title": v[0], "key": v[1], "schema": v[2]} for k, v in wf.STAGES.items()},
                            "fields": exports.FIELDS, "paper_sections": paper.SECTIONS,
                            "question_roles": questions.ROLES, "result_statuses": question_results.LABELS,
                            "result_audit_statuses": result_audit.LABELS,
                            "result_extensions": sorted(RESULT_TYPES), "version": __version__})
        elif method == "GET" and path == "/api/discover":
            self.send_json(connections.discover())
        elif method == "GET" and path == "/api/knowledge":
            self.send_json(knowledge.cards())
        elif method == "POST" and path == "/api/restore":
            self.send_json(public(backup.restore(store,self.read_binary())),201)
        elif method == "GET" and path == "/api/tools":
            import shutil,importlib.util
            self.send_json({"ocr":bool(shutil.which("tesseract")),"pdf_ocr":bool(importlib.util.find_spec("fitz")),
                            "runner":runner.readiness(),"upload_mb":40,"knowledge":"本地段落检索与方法卡"})
        elif method == "GET" and path == "/api/runner":
            self.send_json(runner.readiness())
        elif method == "POST" and path == "/api/models":
            self.send_json({"models": providers.list_models(providers.settings(self.read_json(), require_model=False))})
        elif method == "POST" and path == "/api/connect":
            cfg = providers.settings(self.read_json())
            if cfg["protocol"] != "rules":
                cfg["max_tokens"] = min(cfg["max_tokens"], 512)
                def verify_reply(value):
                    if value.get("connected") is not True:
                        raise ValueError("模型未按连接测试要求返回确认。")
                    return value
                wf.ask_json(cfg, "这是连接测试。", '返回 JSON {"connected":true}', verify_reply)
            self.send_json({"message": "收到模型回复。" if cfg["protocol"] != "rules" else "规则辅助可用，无需联网。"})
        elif path == "/api/projects":
            if method == "GET":
                self.send_json(store.list())
            else:
                data = self.read_json()
                name, mode = as_text(data, "name"), data.get("mode")
                if not name or mode not in ("training", "contest"):
                    raise ValueError("请填写项目名称并选择训练或参赛模式。")
                self.send_json(public(store.create(name[:120], mode)), 201)
        elif len(parts) >= 3 and parts[:2] == ["api", "projects"]:
            p = store.get(parts[2])
            if method == "GET" and len(parts) == 3:
                self.send_json(public(p))
            elif method == "POST" and parts[3:]==["upload-file"]:
                raw=self.read_binary()
                with self.server.jobs.editing(p["id"]):
                    p = store.get(p["id"])
                    if self.headers.get("X-Project-Rev")!=str(p["rev"]): raise Conflict("项目已更新，请刷新后重试。")
                    result=intake.upload(store,p,unquote(self.headers.get("X-File-Name","")),raw,self.headers.get("X-File-Kind","problem"))
                    self.send_json({"project":public(p),**result})
            elif method == "GET" and len(parts)==5 and parts[3]=="preview":
                self.send_json(intake.preview(store,p,parts[4],query.get("sheet",[None])[0]))
            elif method == "POST" and len(parts) == 6 and parts[3] == "question-result-file":
                raw = self.read_binary()
                with self.server.jobs.editing(p["id"]):
                    p = store.get(p["id"])
                    if self.headers.get("X-Project-Rev") != str(p["rev"]):
                        raise Conflict("项目已更新，请刷新后重试。")
                    question_results.upload(store, p, parts[4], parts[5], self.headers.get("X-Question-Packet"),
                                            unquote(self.headers.get("X-File-Name", "")), raw)
                    self.send_json(public(store.save(p)))
            elif method == "GET" and len(parts) == 5 and parts[3] == "question-result-preview":
                self.send_json(question_results.preview(store, p, parts[4], query.get("sheet", [None])[0]))
            elif method == "GET" and parts[3:]==["checks"]:
                self.send_json(quality.checks(p))
            elif method == "GET" and parts[3:]==["handoff"]:
                self.reply(quality.handoff(p).encode(),"text/markdown; charset=utf-8",attachment="team-handoff.md")
            elif method == "GET" and len(parts) == 6 and parts[3] == "question-doc":
                q, role = parts[4], parts[5]
                state = questions.current(p)
                item = state.get(q)
                if not item or not item["packet"] or role not in questions.ROLES:
                    raise ValueError("当前题问没有可导出的有效交接。")
                ledger = question_results.ledger(p, state)
                snapshot = output_versions.snapshots(p, state, ledger)[q]
                if "version" in query and query["version"] != [snapshot["fingerprint"]]:
                    raise Conflict("本问输出已更新，请刷新后打开最新版。")
                document = questions.documents(p, q, item, ledger, snapshot)[role]
                if query.get("preview") == ["1"]:
                    self.send_json({"text": document, "fingerprint": snapshot["fingerprint"]})
                else:
                    self.reply(document.encode(), "text/markdown; charset=utf-8", attachment=f"{q}-{role}.md")
            elif method == "GET" and parts[3:]==["search"]:
                self.send_json(knowledge.search(p,query.get("q",[""])[0]))
            elif method == "POST" and parts[3:]==["join-audit"]:
                self.send_json(quality.join_audit(store,p,self.read_json()))
            elif method == "GET" and parts[3:] == ["jobs"]:
                self.send_json(self.server.jobs.list(p["id"]))
            elif method == "POST" and parts[3:] == ["jobs"]:
                self.send_json(self.server.jobs.start(p["id"], self.read_json()), 202)
            elif method == "POST" and parts[3:] == ["cancel-job"]:
                self.send_json(self.server.jobs.cancel(p["id"], self.read_json().get("id")))
            elif method == "GET" and len(parts) == 5 and parts[3] == "programs":
                program = next((c for c in p.get("programs", []) if c["id"] == parts[4]), None)
                if not program:
                    raise ValueError("找不到该程序。")
                self.reply(program["code"].encode(), "text/x-python; charset=utf-8", attachment="experiment.py")
            elif method == "GET" and parts[3:] == ["paper.docx"]:
                self.reply(exports.paper_docx(p,store),"application/vnd.openxmlformats-officedocument.wordprocessingml.document",attachment="paper-draft.docx")
            elif method == "GET" and parts[3:] == ["paper"]:
                self.reply(exports.paper_text(p).encode(), "text/markdown; charset=utf-8", attachment="paper-draft.md")
            elif method == "GET" and parts[3:] == ["export"]:
                self.reply(exports.project_zip(p, store), "application/zip", attachment="modeling-project-" + p["id"][:8] + ".zip")
            elif method == "GET" and len(parts) == 5 and parts[3] == "files":
                file = next((f for f in p["sources"] + [f for ev in p["evidence"] for f in ev["files"]]
                             if f["id"] == parts[4]), None)
                question_file = next((entry["file"] for entry in p.get("question_results", [])
                                      if entry["file"]["id"] == parts[4]), None)
                file = file or question_file
                if not file:
                    raise ValueError("文件不存在。")
                payload = question_results.original(store, p, question_file) if question_file else store.blob(p["id"], file["id"]).read_bytes()
                self.reply(payload,
                           mimetypes.guess_type(file["name"])[0] or "application/octet-stream",
                           attachment=None if query.get("inline")==["1"] and file["ext"] in (".png",".jpg",".jpeg",".webp") else file["name"])
            elif method == "POST" and len(parts) == 4:
                data = self.read_json()
                if parts[3] in ("auto", "generate"):
                    raise ValueError("请通过后台任务接口生成内容。")
                with self.server.jobs.editing(p["id"]):
                    p = store.get(p["id"])
                    if data.get("rev") != p["rev"]:
                        raise Conflict("项目版本已更新。请重新加载再继续。")
                    result = public(action(store, p, parts[3], data))
                self.send_json(result)
            else:
                self.send_json({"error": "找不到页面或操作。"}, 404)
        else:
            self.send_json({"error": "找不到页面或操作。"}, 404)

    def dispatch(self, method):
        try:
            self.handle_request(method)
        except Conflict as exc:
            self.send_json({"error": str(exc)}, 409)
        except providers.ProviderError as exc:
            self.send_json({"error": str(exc)}, 502)
        except (ValueError, TypeError) as exc:
            self.send_json({"error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.log_error("unexpected application error")
            self.send_json({"error": "处理失败。请检查附件格式、运行依赖及数据目录。"}, 500)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")


def main():
    parser = argparse.ArgumentParser(description="启动本机数学建模工作台")
    parser.add_argument("--open", action="store_true", help="启动后打开浏览器")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data", default=os.environ.get("MODELING_AGENT_DATA", str(Path.cwd() / "data")))
    parser.add_argument("--host",choices=["127.0.0.1","localhost"],default="127.0.0.1")
    parser.add_argument("--strictPort",action="store_true")
    parser.add_argument("--preview",action="store_true",help="仅用于隔离的预览环境，勿用于公开部署")
    args = parser.parse_args()
    connections.load_env(Path(__file__).resolve().parents[1]/".env")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.preview = args.preview
    server.store = Store(args.data)
    server.jobs = Jobs(server.store)
    print(f"数学建模工作台  http://127.0.0.1:{server.server_port}", flush=True)
    if args.open:
        webbrowser.open(f"http://127.0.0.1:{server.server_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
