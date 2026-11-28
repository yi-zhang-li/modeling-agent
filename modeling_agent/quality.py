"""Deterministic, explainable coverage and data-contract checks; not an award score."""
from collections import Counter
from hashlib import sha256
import json
from . import data_tools as dt, output_versions, paper, questions, question_results, result_audit, workflow as wf

ROLES={'feature','target','key','group','time','ignore'}


def contract(p,body):
    sid=str(body.get('source_id',''));sheet=str(body.get('sheet',''))
    source=next((s for s in p['sources'] if s['id']==sid),None)
    table=next((t for t in source['tables'] if t['sheet']==sheet),None) if source else None
    if not table: raise ValueError('请选择有效的数据文件与工作表。')
    rows=body.get('fields',[])
    if not isinstance(rows,list) or len(rows)>80: raise ValueError('字段约定最多 80 列。')
    names={c['name'] for c in table['columns']};seen=set();clean=[]
    for item in rows:
        name=str(item.get('name',''));role=item.get('role','feature')
        if name not in names or name in seen or role not in ROLES: raise ValueError('字段重复、不存在或角色无效。')
        clean.append({'name':name,'role':role,'unit':str(item.get('unit',''))[:80],'note':str(item.get('note',''))[:800]});seen.add(name)
    p['contracts']=[c for c in p.get('contracts',[]) if (c['source_id'],c['sheet'])!=(sid,sheet)]
    p['contracts'].append({'source_id':sid,'sheet':sheet,'fields':clean})
    wf.inputs_changed(p,'字段用途、单位或数据约定已更新。')


def join_audit(store,p,body):
    def counts(side):
        sid=body.get(side+'_source');sheet=body.get(side+'_sheet');key=body.get(side+'_key')
        s=next((s for s in p['sources'] if s['id']==sid),None)
        if not s or not s['tables']: raise ValueError('请选择两个数据表。')
        it=dt.table_rows(store.blob(p['id'],sid).read_bytes(),s['ext'],sheet)
        try:
            title,rows=next(it);headers=[dt.cell_text(v) for v in next(rows,())]
            if headers.count(key)!=1: raise ValueError('配对键必须存在且列名不重复。')
            pos=headers.index(key);result=Counter();missing=0;count=0
            for row in rows:
                if count>=100000: raise ValueError('配对检查每表最多 100,000 行；请先拆分。')
                if not any(dt.cell_text(v) for v in row): continue
                count+=1;value=dt.cell_text(row[pos]) if pos<len(row) else ''
                if value: result[value]+=1
                else: missing+=1
            return result,{'source_id':sid,'sheet':title,'key':key,'rows':count,'missing':missing,
                           'duplicate_keys':sum(v>1 for v in result.values()),'duplicate_examples':[k for k,v in result.items() if v>1][:8]}
        finally: it.close()
    left,l=counts('left');right,r=counts('right');common=left.keys() & right.keys()
    return {'left':l,'right':r,'matched_keys':len(common),'inner_join_rows':sum(left[k]*right[k] for k in common),
            'left_only':len(left.keys()-right.keys()),'right_only':len(right.keys()-left.keys()),
            'one_to_one':not(l['missing'] or r['missing'] or l['duplicate_keys'] or r['duplicate_keys']),
            'note':'精确字符串匹配；不自动改键、不合并、不填补。重复键会产生笛卡尔扩展，请先判断真实观测单位。'}


def delivery_coverage(p, include_question_work=True):
    rows = {row["id"]: {**row, "tasks": [], "sections": []} for row in wf.deliverables(p)}
    for stage, key in (("experiments", "tasks"), ("writing", "sections")):
        item = wf.active(p, stage)
        if not item:
            continue
        for entry in item["data"][key]:
            for ref in entry.get("deliverable_ids", []):
                row = rows.get(ref)
                if row and entry["question"] == row["question"] and entry["id"] not in row[key]:
                    row[key].append(entry["id"])
    if include_question_work:
        for q, item in questions.current(p).items():
            packet = item["packet"]
            if not packet:
                continue
            for result in packet["delivery"]["results"]:
                if result["id"].startswith(q + "-R"):
                    for ref in result["covers"]:
                        rows[ref]["tasks"].append(result["id"])
            for index, section in enumerate(packet["delivery"]["writing"], 1):
                for ref in section["covers"]:
                    rows[ref]["sections"].append(f"{q}-W{index}")
    return list(rows.values())


def delivery_readiness(p, state, ledger, drafts):
    """Trace each requirement to its current approved files and the draft that cites them."""
    if not p.get("question_work"):
        return []
    result_drafts = {row["question"]: row for row in drafts if row["section"] == "results"}
    by_question = {
        q: {row["id"]: row for row in item["rows"]} for q, item in ledger.items()
    }
    checklist = []
    for requirement in wf.deliverables(p):
        q, ref = requirement["question"], requirement["id"]
        item = state[q]
        packet = item["packet"]
        expected = [spec for spec in packet["delivery"]["results"]
                    if spec["id"].startswith(q + "-R") and ref in spec["covers"]] if packet else []
        draft = result_drafts.get(q)
        cited = {(source["result_id"], source["id"], source["sha256"])
                 for source in draft.get("evidence_sources", [])} if draft and not draft["stale"] else set()
        files = []
        for spec in expected:
            result = by_question[q][spec["id"]]
            evidence = result["evidence"]
            status = result["status"]
            cited_in_draft = status == "verified" and (
                spec["id"], evidence["id"], evidence["file"]["sha256"]
            ) in cited
            files.append({
                "id": spec["id"],
                "file": evidence["file"]["name"] if evidence else spec["file"],
                "evidence_id": evidence["id"] if evidence else "",
                "status": status,
                "label": question_results.LABELS[status],
                "cited": cited_in_draft,
            })

        if not draft:
            draft_status, draft_label = "draft_missing", "未起草结果小节"
        elif draft["stale"]:
            draft_status, draft_label = "draft_stale", "结果小节待更新"
        elif not files or not all(file["cited"] for file in files):
            draft_status, draft_label = "draft_unlinked", "正文待引用该项结果"
        else:
            draft_status, draft_label = "linked", "已引用当前结果"

        next_page = "questions"
        if not item["decision"]:
            status, label = "decision_missing", "待团队定案"
        elif not packet:
            status, label = "handoff_missing", "待生成或更新交接"
        elif not files:
            status, label = "spec_missing", "待登记结果规格"
        elif any(file["status"] != "verified" for file in files):
            status, label = "results_pending", "待补齐或核验结果"
        else:
            status, label = draft_status, draft_label
            next_page = "paper" if status != "linked" else ""
        checklist.append({
            **requirement, "results": files, "draft_status": draft_status, "draft_label": draft_label,
            "status": status, "label": label, "next_page": next_page,
        })
    return checklist


def checks(p):
    items=[]
    def add(level,title,detail,page):items.append({'level':level,'title':title,'detail':detail,'page':page})
    if not p['sources'] and not p['notes'].strip(): add('block','题面为空','上传题目或填写项目备注。','materials')
    for s in p['sources']:
        if not s['tables'] and not any(x.get('text','').strip() for x in s['pages']):
            add('block','附件尚无可读文字',s['name']+'：运行 OCR 或手动补充题面。','materials')
        for t in s['tables']:
            if t['duplicate_headers'] or t['empty_headers']: add('block','表头有歧义',s['name']+' / '+t['sheet']+'：修复重复或空列名。','materials')
            if t['truncated']: add('warn','数据画像被截断',s['name']+'：统计只覆盖前 30,000 行。','materials')
            if any(c['missing'] for c in t['columns']): add('warn','存在缺失值',s['name']+'：需要记录缺失机制与训练折内处理方法。','materials')
            if not any(c['source_id']==s['id'] and c['sheet']==t['sheet'] for c in p.get('contracts',[])):
                add('warn','缺少字段约定',s['name']+' / '+t['sheet']+'：标明主键、目标、特征、分组和单位。','materials')
    page_for={"brief":"modeling","routes":"modeling","model":"modeling","experiments":"experiments","writing":"paper","draft":"paper","review":"review"}
    question_work = questions.current(p)
    ledger = question_results.ledger(p, question_work)
    result_audits = {}
    legacy = not p.get("question_work") or any(wf.active(p, stage) for stage in ("routes", "model", "experiments"))
    for stage,(title,_,_) in wf.STAGES.items():
        if stage != "brief" and not legacy:
            continue
        obj=p['artifacts'].get(stage)
        if not obj: add('block',title+'尚未完成','生成并核验本阶段内容。',page_for[stage])
        elif obj['stale']:add('block',title+'已过期',obj.get('stale_reason','上游发生变化。'),page_for[stage])
        elif not obj['approved']:add('warn',title+'待人工核验','结构完整不代表数学推导或结论正确。',page_for[stage])
    if legacy and not p.get('selection'):add('block','未确认主方案','选择路线并记录选择依据。','modeling')
    tasks=wf.active(p,'experiments');brief=wf.active(p,'brief')
    if brief and tasks:
        covered={x['question'] for x in tasks['data']['tasks']}
        for q in brief['data']['questions']:
            if q['id'] not in covered:add('block','题问缺少实验任务',q['id']+' 尚无任务覆盖。','experiments')
    writing = wf.active(p, "writing")
    for row in delivery_coverage(p, include_question_work=False):
        detail = f"{row['id']} · {row['text']}"
        if tasks and not row["tasks"]:
            add("block", "交付项缺少编程任务", detail, "experiments")
        if writing and not row["sections"]:
            add("warn", "交付项缺少论文小节", detail, "paper")
    usable = [e for e in p['evidence'] if wf.evidence_usable(p, e) and wf.evidence_question(p, e)]
    if brief and tasks:
        covered = {wf.evidence_question(p, e) for e in usable}
        for question in brief['data']['questions']:
            if question['id'] not in covered:
                add('block', '题问缺少已核验结果', question['id'] + '：上传结果并关联本问任务。', 'experiments')
    if any(wf.evidence_available(p, e) and not wf.evidence_question(p, e) for e in p['evidence']):
        add('warn', '有结果尚未关联题问', '为自动运行或旧版结果选择对应的实验任务。', 'experiments')
    if legacy and not usable:add('block','缺少当前已核验的实验结果','执行实验或登记团队结果，再逐项核验。','experiments')
    if any(not wf.evidence_usable(p,e) for e in p['evidence']):add('warn','存在待核验或过期证据','请核对方案版本、任务版本和结果真实性。','experiments')
    draft=wf.active(p,'draft')
    if draft:
        for row in draft['data']['paragraphs']:
            if row['missing'] or '【待补' in row['body']:add('block','正文仍有待补内容',row['id']+'：'+row['heading'],'paper')
            if not row['evidence_ids'] and row.get("section") not in ("analysis", "model"):
                add('warn','正文段落没有结果证据',row['id']+'：若是结果段，必须补充可追溯证据。','paper')
    if not p.get('references'):add('warn','参考文献尚未登记','记录准确题名、URL/DOI、使用位置，并人工核查原文。','knowledge')
    for r in p.get('references',[]):
        if not r.get('verified'):add('warn','文献待核验',r['title'],'knowledge')
    if p.get("question_work"):
        for q, item in question_work.items():
            if not item["decision"]:
                add("warn", q + " 待团队定案", "选择或录入本问模型与算法，并记录采用依据。", "questions")
            elif not item["packet"]:
                detail = "定案已记录，请更新本问交接。" if item["previous"] else "定案已记录，待生成三角色交接。"
                add("warn", q + " 的逐问交接待完成", detail, "questions")
            if item["packet"]:
                for ref, versions in item["packet"]["upstream"].items():
                    if not versions["handoff"]:
                        add("warn", q + " 的前序交付待补", f"需要核对 {ref} 的交接及实际输出。", "questions")
                for row in ledger[q]["rows"]:
                    audit = row.get("audit")
                    if audit:
                        result_audits[row["id"]] = audit
                        if audit["status"] != "pass":
                            add("block", f"{row['id']} · {result_audit.LABELS[audit['status']]}",
                                " ".join(issue["message"] for issue in audit["issues"]), "questions")
                    if row.get("related_audits"):
                        add("block", f"{row['id']} · 关联验收待处理",
                            "在明细结果上重跑 " + "、".join(row["related_audits"]) + " 的验收。", "questions")
                    if row["status"] == "inputs_changed":
                        add("warn", f"{row['id']} · {question_results.LABELS[row['status']]}",
                            "核对修改后的前序文件与本问实际使用的输入。", "questions")
                    elif row["status"] != "verified" and not result_audit.needs_review(row):
                        add("warn", f"{row['id']} · {question_results.LABELS[row['status']]}",
                            f"在 {q} 的结果回填中上传文件并核验引用位置。", "questions")
    snapshots = output_versions.snapshots(p, question_work, ledger)
    drafts = paper.question_sections(p, question_work, snapshots)
    for row in drafts:
        if row["stale"]:
            add("block", "论文小节待更新", row["heading"] + " · " + paper.UPDATE_NOTE, "paper")
        elif row["missing"]:
            add("block", "论文小节有待补项", row["heading"] + " · " + " ".join(row["missing"]), "paper")
    checklist = delivery_readiness(p, question_work, ledger, drafts)
    for row in checklist:
        if row["status"] in ("draft_missing", "draft_unlinked"):
            add("block", "交付项尚未写入结果小节", f"{row['id']} · {row['text']} · {row['draft_label']}", "paper")
    return {'counts':{k:sum(i['level']==k for i in items) for k in ('block','warn')},'items':items,
            'result_audits': result_audits,
            'delivery_readiness': checklist,
            'output_fingerprints': {q: item["fingerprint"] for q, item in snapshots.items()},
            'note':'这是流程与证据完整性检查，不是数学正确性证明、赛事合规认证或获奖预测。'}


def team_baseline(p):
    """Identify shared inputs and the exact active plan used for handoff."""
    stages = {}
    for stage in ("brief", "routes", "model", "experiments"):
        item = wf.active(p, stage)
        if item:
            stages[stage] = {"id": item["id"], "data": item["data"]}
    sources = [{
        "id": source["id"], "name": source["name"], "sha256": source["sha256"],
        "text_sha256": sha256(json.dumps(source["pages"], ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
    } for source in p["sources"]]
    baseline = {
        "schema": 1, "project_id": p["id"], "plan_version": p["plan_version"],
        "mode": p["mode"], "selection": p["selection"], "notes": p["notes"],
        "sources": sources, "contracts": p.get("contracts", []), "stages": stages,
    }
    if p.get("question_work"):
        state = questions.current(p)
        snapshots = output_versions.snapshots(p, state, question_results.ledger(p, state))
        baseline["question_work"] = {
            q: {"decision_id": item["decision"]["id"], "decision": item["decision"],
                "packet_id": (item["packet"] or {}).get("id", ""),
                "output_fingerprint": snapshots.get(q, {}).get("fingerprint", "")}
            for q, item in state.items() if item["decision"]
        }
    encoded = json.dumps(baseline, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return {**baseline, "fingerprint": sha256(encoded).hexdigest()}


def handoff(p, report=None):
    from .exports import FIELDS

    report = checks(p) if report is None else report
    baseline = team_baseline(p)
    lines = ["# 团队交接清单", f"项目：{p['name']}",
             f"共同基线指纹：`{baseline['fingerprint']}`", ""]
    selection = p["selection"]
    if selection:
        lines.extend([f"主方案 V{selection['version']} · {selection['route_id']} {selection['name']}",
                      f"确认人：{selection['owner']}", f"选用依据：{selection['rationale']}", ""])
    else:
        lines.extend(["整题训练方案待确认。" if not p.get("question_work") else "逐问定案见下方。", ""])
    lines.extend(["## 团队约束与输入", "", p["notes"] or "团队备注未填写。", ""])
    for source in baseline["sources"]:
        lines.append(f"- {source['id']} · {source['name']} · SHA-256 `{source['sha256']}`")
    for contract in p.get("contracts", []):
        lines.extend(["", f"### 字段约定 · {contract['source_id']} / {contract['sheet']}"])
        for field in contract["fields"]:
            lines.append(f"- {field['name']} · {field['role']} · {field['unit'] or '单位待确认'} · {field['note']}")
    headings = (
        ("brief", "题问与交付"), ("routes", "主方案依据"),
        ("model", "建模手"), ("experiments", "编程手"), ("writing", "论文手"),
    )
    for stage, title in headings:
        lines.extend(["", f"## {title}", ""])
        item = wf.active(p, stage)
        if not item or (stage == "routes" and not selection):
            lines.append("当前版本待完成。")
            continue
        lines.extend([f"阶段版本：`{item['id']}` · " + ("已核验" if item["approved"] else "待核验"), ""])
        if stage == "brief" and item["data"].get("overview"):
            lines.extend([item["data"]["overview"], ""])
        rows = item["data"][wf.STAGES[stage][1]]
        for row in rows:
            if stage == "routes" and row["id"] != selection["route_id"]:
                continue
            lines.extend([f"### {row['id']}", ""])
            for key, value in row.items():
                if key == "id" or not value:
                    continue
                lines.append(f"- **{FIELDS.get(key, key)}** " + ("；".join(value) if isinstance(value, list) else value))
            lines.append("")
    coverage = delivery_coverage(p)
    if coverage:
        readiness = {row["id"]: row for row in report["delivery_readiness"]}
        headers = ["编号", "交付物", "任务或结果规格", "论文小节"]
        if readiness:
            headers.extend(["当前结果文件与核验状态", "正文引用", "下一步"])
        lines.extend(["## 交付项与分工", "", "| " + " | ".join(headers) + " |",
                      "|" + "---|" * len(headers)])
        for row in coverage:
            tasks = "、".join(row["tasks"]) or "待关联"
            sections = "、".join(row["sections"]) or "待关联"
            values = [row["id"], row["text"], tasks, sections]
            if readiness:
                entry = readiness[row["id"]]
                results = [f"{file['id']} · {file['file']} · {file['label']}" for file in entry["results"]]
                values.extend(["、".join(results) or "待登记", entry["draft_label"],
                               entry["label"] if entry["next_page"] else "—"])
            lines.append("| " + " | ".join(" ".join(value.split()).replace("|", r"\|") for value in values) + " |")
        lines.append("")
    state = questions.current(p)
    ledger = question_results.ledger(p, state)
    if any(item["decision"] for item in state.values()):
        lines.extend(["## 逐问定案与交接", ""])
        for q, item in state.items():
            decision = item["decision"]
            if not decision:
                continue
            lines.append(f"- {q} · {decision['model']} · {decision['algorithm']} · {decision['owner']}")
            lines.append(f"  - 定案 `{decision['id']}` · {decision['rationale']}")
            if item["packet"]:
                lines.append(f"  - 交接 `{item['packet']['id']}` · `questions/{q}/`")
                lines.append(f"  - 本问输出指纹 `{baseline['question_work'][q]['output_fingerprint']}`")
            else:
                lines.append("  - 交接待生成或更新。")
        lines.append("")
    if any(item["packet"] for item in state.values()):
        lines.extend(["## 逐问结果回填", ""])
        for item in ledger.values():
            for row in item["rows"]:
                lines.extend(question_results.citation_lines(row))
                if row["status"] == "verified":
                    lines.append(f"  - 原文件 `{question_results.archive_path(row['evidence'])}`")
        lines.append("")
    lines.extend(["## 结果出处", ""])
    for ev in p["evidence"]:
        if not wf.evidence_available(p, ev):
            continue
        question = wf.evidence_question(p, ev)
        status = "已人工核验" if ev["verified"] else "自动运行待核验"
        lines.append(f"- {ev['id']} · {question or '待关联题问'} · {ev.get('task_id') or '未指定任务'} · {status}")
        lines.append(f"  - {ev['summary']} · 文件内定位：{ev['location']}")
        for file in ev["files"]:
            lines.append(f"  - `evidence/{ev['id']}/{file['name']}` · SHA-256 `{file['sha256']}`")
    lines.extend(["", "## 提交前检查", ""])
    for item in report["items"]:
        lines.append(f"- [{item['level']}] {item['title']}：{item['detail']}")
    return "\n".join(lines)
