"""Draft one question and one section against the current shared plan."""
from decimal import Decimal, InvalidOperation
import json
import re
from unicodedata import normalize as unicode_normalize

from . import assistant, output_versions, question_results, questions, workflow as wf

SECTIONS = {
    "analysis": ("问题分析", "从赛题情景及必须交付的对象起笔。解释直接做法失效的条件，再交代难点如何转为可计算量。"),
    "model": ("模型与求解", "从本问的决策量或估计量出发，解释团队已定方程、约束和算法如何解决对应难点。"),
    "results": ("结果与图表", "先用已核验结果回答本问，再说明比较条件和图表支持的判断，逐项指出缺失的输出。"),
    "validation": ("检验与边界", "说明验证设计、实际检验结果、异常及结论适用范围。区分已实施检验和待实施检验。"),
}
RESULT_SECTIONS = {"results", "validation"}
HANDOFF_SECTIONS = dict(zip(SECTIONS, questions.WRITING_SECTIONS))
UPDATE_NOTE = "本问交接或结果已更新，请重新起草本节。"
EVIDENCE_ID = re.compile(r"(?<![A-Za-z0-9_])E-[A-Za-z0-9]+")
DELIVERABLE_ID = re.compile(r"(?<![A-Za-z0-9_])Q[0-9]+-[0-9]+")
NUMBER = re.compile(r"(?<![A-Za-z0-9_.])[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?")


def scope(p, question, section):
    if section not in SECTIONS:
        raise ValueError("请选择一个论文小节。")
    item = questions.current(p).get(question)
    if item and item["packet"]:
        return questions.scope(p, question), item
    if item and (item["decision"] or item["previous"]):
        raise ValueError("请先生成或更新本问的三角色交接。")
    wf.required(p, "draft" if p["mode"] == "contest" else "writing")
    brief = wf.active(p, "brief")
    row = next((row for row in brief["data"]["questions"] if row["id"] == question), None) if brief else None
    if not row:
        raise ValueError("请选择当前版本的题问。")
    return row, None


def compose_handoff(p, question_row, item, section):
    """Use team-approved material and the same result ledger as the role handoffs."""
    q = question_row["id"]
    packet, decision = item["packet"], item["decision"]
    design = packet["model"]
    plans = [row for row in packet["delivery"]["writing"] if row["section"] == HANDOFF_SECTIONS[section]]
    paragraph = {
        "id": f"{q}-{section}", "question": q, "section": section, "heading": f"{q} · {SECTIONS[section][0]}",
        "sources": question_row.get("sources", []), "handoff_id": packet["id"],
        "evidence_ids": [], "evidence_sources": [], "missing": [],
        "review_points": list(dict.fromkeys(row[key] for row in plans for key in ("approach", "caution"))),
    }
    method = f"本问采用{decision['model']}，使用{decision['algorithm']}求解。"
    if section == "analysis":
        text = [f"本问要求「{question_row['ask']}」。{question_row.get('analysis', '')}",
                method, f"团队采用该方法的依据为「{decision['rationale']}」。"]
        paragraph["missing"] = design["missing"]
    elif section == "model":
        variables = "、".join(design["variables"])
        text = [method, f"本问的变量与参数包括 {variables}。"]
        text.extend(f"{formula['id']}　{formula['equation']}\n{formula['meaning']}"
                    for formula in questions.formulas(packet))
        text.append(design["solver"])
        paragraph["missing"] = design["missing"]
    else:
        state = questions.current(p)
        ledger = question_results.ledger(p, state)
        paragraph["output_fingerprint"] = output_versions.snapshots(p, state, ledger)[q]["fingerprint"]
        prefix = q + ("-R" if section == "results" else "-V")
        expected = {spec["id"]: spec for spec in packet["delivery"]["results"]}
        relevant = {ref for plan in plans for ref in plan["result_ids"]}
        relevant.update(ref for ref in expected if ref.startswith(prefix))
        rows = [row for row in ledger[q]["rows"] if row["id"] in relevant]
        text = []
        for row in rows:
            ref = row["id"]
            if row["status"] != "verified":
                paragraph["missing"].append(
                    f"{ref} · {expected[ref]['file']} · {question_results.LABELS[row['status']]}"
                )
                continue
            entry, spec = row["evidence"], expected[ref]
            review = question_results.review_of(entry)
            file = entry["file"]
            locations = [f"{cell['sheet']}!{cell['cell']}" for cell in review["cells"]]
            if review["location"]:
                locations.append(review["location"])
            paragraph["evidence_ids"].append(entry["id"])
            paragraph["evidence_sources"].append({
                "id": entry["id"], "result_id": ref, "file": file["name"],
                "sha256": file["sha256"], "locations": locations,
            })
            if review["cells"]:
                values = "；".join(f"{cell['sheet']}!{cell['cell']}（{cell['field'] or '登记值'}） = {cell['value']}"
                                  for cell in review["cells"])
                text.append(f"{file['name']} 中已核验的记录为 {values}（{ref}，{entry['id']}）。"
                            f"该结果的单位与精度约定为「{spec['units']}」。")
            else:
                paragraph["missing"].append(f"{ref} · 从 {file['name']} 的 {review['location']} 提取需要引用的实际值。")
                text.append(f"{ref} 的原始结果见 {file['name']}，文件内定位为「{review['location']}」（{entry['id']}）。")
        if text:
            text.insert(0, method)
        else:
            text = ["【待补：核验下列结果后，填写本问的实际结果及结论。】"]
            if not rows:
                paragraph["missing"].append("在本问交接中登记本节所需输出及核验依据。")
        points = "、".join(dict.fromkeys(row["point"] for row in plans))
        paragraph["review_points"].insert(0, f"围绕「{question_row['ask']}」，用已核验结果回答「{points}」。")
        figures = list(dict.fromkeys(ref for row in plans for ref in row["figure_ids"]))
        if figures:
            paragraph["review_points"].append("合稿时核对实际图件、图号和源结果 " + "、".join(figures) + "。")
    paragraph["body"] = "\n\n".join(text)
    return paragraph, "逐问交接", None


def numeric_values(text):
    text = EVIDENCE_ID.sub("", unicode_normalize("NFKC", text).replace("−", "-"))
    text = DELIVERABLE_ID.sub("", text)
    try:
        return {Decimal(token.replace(",", "")) for token in NUMBER.findall(text)}
    except InvalidOperation:
        raise ValueError("请按证据原文填写结果数值。") from None


def compose(p, cfg, question, section):
    question_row, item = scope(p, question, section)
    if item:
        return compose_handoff(p, question_row, item, section)
    title, instructions = SECTIONS[section]
    refs = [ref for ref in question_row.get("sources", []) if ref in wf.source_refs(p)]
    paragraph = {"question": question, "section": section, "heading": f"{question} · {title}", "sources": refs}
    workflow = wf.stage_context(p, before="draft", budget=16000, question=question)
    evidence = wf.evidence_context(p, budget=12000, question=question, verified_only=True)
    deliverables = [row for row in wf.deliverables(p) if row["question"] == question]
    if section in RESULT_SECTIONS and not evidence:
        tasks = workflow.get("experiments", [])
        covered = {ref for task in tasks for ref in task.get("deliverable_ids", [])}
        missing = [
            f"{task['id']} · {task['goal']}。请核验 " +
            ("、".join(task["outputs"]) if task["outputs"] else "实际输出") + "，并登记文件内位置。"
            for task in tasks
        ]
        missing.extend(f"{row['id']} · {row['text']}。请安排能交付该结果的实验任务。"
                       for row in deliverables if row["id"] not in covered)
        paragraph.update({
            "body": "【待补：登记并核验本问的实验结果后，填写比较条件、实际数值和对应图表。】",
            "missing": missing or ["为本问安排实验任务，登记核验结果及文件位置。"],
            "review_points": ["核对每项结果是否属于本问的当前任务，记录指标定义、单位和比较条件。"],
        })
        return paragraph, "待补提示", None

    allowed = {row["id"]: row for row in evidence}
    question_pages = [
        {"ref": ref, "name": source["name"], "text": page["text"][:3500]}
        for source in p["sources"] for page in source["pages"]
        if (ref := f"{source['id']}#p{page['page']}") in refs
    ][:6]
    context = {
        "question": question, "section": title, "selection": p["selection"], "workflow": workflow,
        "deliverables": deliverables,
        "notes": p["notes"], "question_pages": question_pages, "verified_evidence": evidence,
    }
    prompt = (
        f"只起草 {question} 的「{title}」。{instructions}"
        "每段围绕本问，说明题目要求、模型结构与证据如何衔接。保持团队选定的模型、字段、单位与实验设计。"
        "实验数字只能引用所给的人工已核验证据原值；不要自行计算新的结果数字。"
        "结果段和检验段的正文中，照录证据的文件内位置，并附对应 E 编号。"
        "缺证据的结论用【待补：具体信息】。避免虚构结果、文献、图号或显著性。"
        "按下面的 JSON 结构返回两到三段连贯正文、实际引用的 E 编号、具体缺口和两到三条本节核对建议。\n"
        '{"body":"正文","evidence_ids":[],"missing":[],"review_points":[]}\n'
        + json.dumps(context, ensure_ascii=False)
    )

    def validate(value):
        body = value.get("body")
        if not isinstance(body, str) or not body.strip() or len(body) > 12000:
            raise ValueError("正文需要为 1–12000 字的文本。")
        for field in ("evidence_ids", "missing", "review_points"):
            entries = value.get(field)
            if not isinstance(entries, list) or len(entries) > 24 or any(
                not isinstance(item, str) or not item.strip() for item in entries
            ):
                raise ValueError(f"请将 {field} 填写为最多 24 项的文本列表。")
        ids = set(value["evidence_ids"])
        inline_ids = set(EVIDENCE_ID.findall(body))
        if ids - allowed.keys() or inline_ids - ids:
            raise ValueError("仅可引用本问的已核验证据。")
        if not value["review_points"]:
            raise ValueError("请填写本节具体需要核对的内容。")
        if section in RESULT_SECTIONS:
            if not ids:
                if not value["missing"]:
                    raise ValueError("请引用本问结果，或填写具体的证据缺口。")
                value["body"] = "【待补：现有证据未覆盖本节要求。】"
                return {field: value[field] for field in ("body", "evidence_ids", "missing", "review_points")}
            if ids != inline_ids:
                raise ValueError("请在结果或检验正文中标明实际引用的已核验证据编号。")
            originals = json.dumps([{"summary": allowed[ref]["summary"], "metrics": allowed[ref]["metrics"]}
                                    for ref in ids], ensure_ascii=False)
            claims = body
            for ref in ids:
                if location := allowed[ref]["location"]:
                    claims = claims.replace(location, "")
            unlisted = numeric_values(claims) - numeric_values(originals)
            if unlisted:
                raise ValueError("正文包含证据中没有的数值。请保留已核验原值，缺失处标记待补。")
        return {field: value[field] for field in ("body", "evidence_ids", "missing", "review_points")}

    data, log_id = assistant.call(p, cfg, "按小节写作", wf.SYSTEM, prompt, validate, reasoning=False)
    paragraph.update(data)
    return paragraph, f"{cfg['label']} / {cfg['model']}", log_id


def save_section(p, paragraph, origin, log_id):
    if paragraph.get("handoff_id"):
        drafts = p.setdefault("question_drafts", {})
        drafts.setdefault(paragraph["question"], {})[paragraph["section"]] = paragraph
        wf.stale(p, ("review",), "逐问论文草稿已更新。")
        return paragraph
    current = wf.active(p, "draft")
    rows = current["data"]["paragraphs"] if current else []
    key = (paragraph["question"], paragraph["section"])
    old = next((row for row in rows if (row["question"], row.get("section")) == key), None)
    if old:
        paragraph["id"] = old["id"]
        rows = [paragraph if row is old else row for row in rows]
    else:
        used = {row["id"] for row in rows}
        if len(rows) >= wf.DRAFT_LIMIT:
            raise ValueError("当前正文已达小节数量上限。请在正文草稿中整理已有段落。")
        paragraph["id"] = next(f"P{i}" for i in range(1, wf.DRAFT_LIMIT + 1) if f"P{i}" not in used)
        rows = [*rows, paragraph]
    order = {row["id"]: i for i, row in enumerate(wf.active(p, "brief")["data"]["questions"])}
    sections = list(SECTIONS)
    legacy = [row for row in rows if row.get("section") not in SECTIONS]
    scoped = [row for row in rows if row.get("section") in SECTIONS]
    scoped.sort(key=lambda row: (order.get(row["question"], len(order)), sections.index(row["section"])))
    return wf.commit(p, "draft", {"paragraphs": legacy + scoped}, origin, log_id)


def question_sections(p, state=None, snapshots=None):
    saved = p.get("question_drafts", {})
    if not saved:
        return []
    if state is None:
        state = questions.current(p)
    if snapshots is None:
        snapshots = output_versions.snapshots(p, state, question_results.ledger(p, state))
    rows = []
    for q in dict.fromkeys([*state, *saved]):
        packet = state.get(q, {}).get("packet")
        for section in SECTIONS:
            row = saved.get(q, {}).get(section)
            if not row:
                continue
            current = packet and packet["id"] == row["handoff_id"]
            if "output_fingerprint" in row:
                current = current and snapshots[q]["fingerprint"] == row["output_fingerprint"]
            rows.append({**row, "stale": not current})
    return rows


def export_rows(p, scoped=None):
    """Keep prior drafts accessible, export placeholders for sections whose evidence changed."""
    scoped = question_sections(p) if scoped is None else scoped
    draft = wf.active(p, "draft")
    legacy = draft["data"]["paragraphs"] if draft else []
    if not scoped:
        return legacy
    questions_in_scope = {row["question"] for row in scoped}
    rows = [row for row in legacy if row["question"] not in questions_in_scope]
    for row in scoped:
        if row["stale"]:
            rows.append({"id": row["id"], "question": row["question"], "section": row["section"], "heading": row["heading"],
                         "body": "【待更新】" + UPDATE_NOTE, "evidence_ids": [], "missing": []})
        else:
            rows.append(row)
    order = {row["id"]: i for i, row in enumerate(questions.brief_rows(p))}
    return sorted(rows, key=lambda row: order.get(row["question"], len(order)))
