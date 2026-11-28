"""Portable project exports, with a human-reviewable AI usage record."""
import io
import json
import zipfile
from xml.sax.saxutils import escape

from . import paper
from .workflow import STAGES, active, evidence_usable
from .verify_outputs import MANIFEST_NAME, checksum

FIELDS = {
    "variables": "变量与单位", "equations": "数学关系", "parameters": "参数来源", "solver": "求解方式",
    "checks": "数学审查", "limitations": "适用边界", "body": "正文草稿",
    "ask": "题问", "sources": "题面来源", "deliverables": "交付物", "constraints": "约束",
    "analysis": "问题分析", "data_basis": "数据依据与缺口", "dependencies": "上下游交接",
    "depends_on": "前序题问",
    "deliverable_ids": "交付编号", "section": "小节类别", "review_points": "写作核对要点",
    "assumptions": "假设", "risks": "风险", "check": "检查方法", "name": "路线",
    "questions": "覆盖题问", "idea": "建模思路", "formulation": "数学表达",
    "algorithms": "求解算法", "data_needs": "数据需求", "baseline": "基线", "innovation": "创新主张",
    "pilot": "验证实验", "stop_if": "切换条件", "cost": "资源开销", "question": "题问",
    "goal": "实验目标", "inputs": "输入", "procedure": "步骤", "comparison": "公平对照",
    "metrics": "指标", "outputs": "输出", "figure": "图表", "acceptance": "验收",
    "heading": "论文小节", "claim": "待论证主张", "outline": "展开方式", "evidence_ids": "可引用证据",
    "missing": "证据缺口", "risk": "表达风险", "severity": "严重性", "issue": "问题", "fix": "修正措施",
}


def stage_text(item):
    stage = item["stage"]
    title, key, _ = STAGES[stage]
    status = "已过期" if item["stale"] else ("人工已核验" if item["approved"] else "辅助稿 · 待人工审阅")
    lines = [f"# {title}", "", f"版本 {item['id']} · {status} · {item['origin']}", ""]
    if stage == "brief" and item["data"].get("overview"):
        lines.extend([item["data"]["overview"], ""])
    for row in item["data"][key]:
        lines.extend([f"## {row['id']}", ""])
        for k, v in row.items():
            if k == "id" or not v:
                continue
            if isinstance(v, list):
                v = "；".join(v)
            lines.extend([f"- **{FIELDS.get(k, k)}** {v}", ""])
    return "\n".join(lines)


def usage_lines(p):
    lines = ["AI 工具使用详情（项目记录草稿）", f"项目：{p['name']}",
             "提交前请核验记录，并补录工作台之外的 AI 使用。"]
    if not p["logs"]:
        lines.append("当前项目未记录模型接口调用。")
    for row in p["logs"]:
        stage = STAGES[row["stage"]][0] if row["stage"] in STAGES else row["stage"]
        lines.extend(["", f"{row['at']} · {stage}", f"工具及型号：{row['tool']} / {row['model']}",
                      f"主要提示方式：{row['prompt_excerpt']}",
                      f"采纳与核验：{row['status']}。{row['review_note']}"])
    return lines


def usage_pdf(lines):
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError:
        return None
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    style = ParagraphStyle("Chinese", fontName="STSong-Light", fontSize=10.5, leading=16, wordWrap="CJK")
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, title="AI 工具使用详情")
    doc.build([Paragraph(escape(line).replace("\n", "<br/>"), style) if line else Spacer(1, 8) for line in lines])
    return buf.getvalue()


def paper_trace(row):
    lines = []
    if handoff := row.get("handoff_id"):
        lines.append(f"本问交接版本　{handoff}")
    if fingerprint := row.get("output_fingerprint"):
        lines.append(f"本问输出指纹　{fingerprint}")
    for source in row.get("evidence_sources", []):
        lines.append(f"证据 {source['result_id']} · {source['id']} · {source['file']} · "
                     f"{'、'.join(source['locations'])} · SHA-256 {source['sha256']}")
    return lines


def paper_text(p, rows=None):
    rows = paper.export_rows(p) if rows is None else rows
    if not rows:
        raise ValueError("尚无可导出的正文草稿，请先在论文工作室起草。")
    lines = ["# " + p["name"], "", "> 辅助草稿：请核验全部公式、数值、引用和结论后使用。", ""]
    for row in rows:
        lines.extend(["## " + row["heading"], "", row["body"], ""])
        if trace := paper_trace(row):
            lines.extend([*["- " + line for line in trace], ""])
        if row["evidence_ids"] and not row.get("evidence_sources"):
            lines.extend(["证据：" + "、".join(row["evidence_ids"]), ""])
        if row.get("sources"):
            lines.extend(["题面定位：" + "、".join(row["sources"]), ""])
        if row["missing"]:
            lines.extend(["待补：" + "；".join(row["missing"]), ""])
        if row.get("review_points"):
            lines.extend(["写作核对要点", "", *["- " + point for point in row["review_points"]], ""])
    return "\n".join(lines)


def project_zip(p, store):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        from .quality import checks, handoff, team_baseline
        from . import questions, question_results, output_versions
        report = checks(p)
        z.writestr("handoff.md", handoff(p, report))
        z.writestr("team-baseline.json", json.dumps(team_baseline(p), ensure_ascii=False, indent=2))
        z.writestr("checks.json",json.dumps(report,ensure_ascii=False,indent=2))
        z.writestr("project.json", json.dumps(p, ensure_ascii=False, indent=2))
        state = questions.current(p)
        ledger = question_results.ledger(p, state)
        snapshots = output_versions.snapshots(p, state, ledger)
        for q, item in state.items():
            if item["packet"]:
                for role, document in questions.documents(p, q, item, ledger, snapshots[q]).items():
                    z.writestr(f"questions/{q}/{role}.md", document)
        figures = [
            {**figure, "output_fingerprint": snapshot["fingerprint"]}
            for q, snapshot in snapshots.items() for figure in snapshot["figures"] if figure["question"] == q
        ]
        if figures:
            z.writestr("questions/figures.json", json.dumps(figures, ensure_ascii=False, indent=2))
        for result in p.get("question_results", []):
            data = question_results.original(store, p, result["file"])
            z.writestr(question_results.archive_path(result), data)
        for i, stage in enumerate(STAGES, 1):
            item = active(p, stage)
            if item:
                z.writestr(f"workflow/{i:02}_{stage}.md", stage_text(item))
        index = ["# 实验与证据索引", ""]
        for ev in p["evidence"]:
            status = "当前已核验" if evidence_usable(p, ev) else "待核验或已过期"
            index.extend([f"- {ev['id']} · V{ev['plan_version']} · {status} · {ev['location']}", f"  {ev['summary']}"])
            for file in ev["files"]:
                path = store.blob(p["id"], file["id"])
                z.write(path, f"evidence/{ev['id']}/{file['name']}")
        z.writestr("evidence/README.md", "\n".join(index))
        for item in p["sources"]:
            z.write(store.blob(p["id"], item["id"]), f"sources/{item['id']}_{item['name']}")
        for item in p.get("programs", []):
            z.writestr(f"programs/{item['id']}.py", item["code"])
        z.writestr("runs.json", json.dumps(p.get("runs", []), ensure_ascii=False, indent=2))
        z.writestr("discussions.json", json.dumps(p.get("conversations", []), ensure_ascii=False, indent=2))
        rows = paper.export_rows(p, paper.question_sections(p, state, snapshots))
        if rows:
            z.writestr("paper-draft.md", paper_text(p, rows))
        lines = usage_lines(p)
        z.writestr("AI工具使用详情.md", "\n".join(lines))
        if p["logs"]:
            pdf = usage_pdf(lines)
            if pdf:
                z.writestr("AI工具使用详情.pdf", pdf)
        names = z.namelist()
        if len(names) != len(set(names)):
            raise ValueError("项目附件有重名路径，请检查结果文件清单。")
    files = {}
    buf.seek(0)
    with zipfile.ZipFile(buf) as archive:
        for name in archive.namelist():
            with archive.open(name) as stream:
                files[name] = checksum(stream)
    manifest = {"schema": 1, "questions": {q: item["fingerprint"] for q, item in snapshots.items()}, "files": files}
    buf.seek(0)
    with zipfile.ZipFile(buf, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))
    return buf.getvalue()


def paper_docx(p, store):
    """Editable Word handoff. TeX remains source text; no claim of final typesetting."""
    rows = paper.export_rows(p)
    if not rows:
        raise ValueError('尚无可导出的正文草稿，请先在论文工作室起草。')
    try:
        from docx import Document
        from docx.shared import Cm, Pt
        from docx.oxml.ns import qn
    except ImportError:
        raise ValueError('Word 导出需要安装 requirements.txt 中的 python-docx。') from None
    from .workflow import evidence_available
    doc=Document();section=doc.sections[0]
    section.top_margin=section.bottom_margin=Cm(2.4)
    section.left_margin=section.right_margin=Cm(2.5)
    normal=doc.styles['Normal'];normal.font.name='Times New Roman';normal.font.size=Pt(11)
    normal.element.rPr.rFonts.set(qn('w:eastAsia'),'宋体')
    normal.paragraph_format.line_spacing=1.35
    doc.add_heading(p['name'],0)
    doc.add_paragraph('辅助草稿：结果与引用须由团队核验。公式保留原始文本 / TeX；此文件不是赛事最终排版。')
    used=set()
    for row in rows:
        doc.add_heading(row['heading'],1)
        for paragraph in row['body'].split('\n'):
            if paragraph.strip():doc.add_paragraph(paragraph)
        used.update(row['evidence_ids'])
        for line in paper_trace(row):
            doc.add_paragraph(line)
        if row['evidence_ids'] and not row.get('evidence_sources'):doc.add_paragraph('证据编号：'+', '.join(row['evidence_ids']))
        if row.get('sources'):doc.add_paragraph('题面定位：'+'、'.join(row['sources']))
        if row['missing']:doc.add_paragraph('【待补】'+'；'.join(row['missing']))
        for point in row.get('review_points', []):
            doc.add_paragraph('核对要点：'+point)
    doc.add_heading('结果证据索引（团队核对用）',1)
    for ev in p['evidence']:
        if ev['id'] not in used or not evidence_available(p,ev):continue
        doc.add_heading(ev['id']+' · '+('人工已核验' if ev['verified'] else '自动运行，待人工核验'),2)
        doc.add_paragraph(ev['summary']);doc.add_paragraph('文件内位置：'+ev['location'])
        for f in ev['files']:
            doc.add_paragraph(f['name']+' · SHA-256 '+f['sha256'])
            if f['ext'] in ('.png','.jpg','.jpeg'):
                try:doc.add_picture(str(store.blob(p['id'],f['id'])),width=Cm(15))
                except Exception:doc.add_paragraph('图片未能嵌入，请从项目包打开原图。')
    if p.get('references'):
        doc.add_heading('登记的参考资料（请统一引用格式）',1)
        for n,r in enumerate(p['references'],1):
            doc.add_paragraph(f"[{n}] {r['title']}\n{r['url']}\n"+('团队已核验；' if r['verified'] else '待核验；')+r['note'])
    section.footer.paragraphs[0].text='Modeling Agent · 论文协作草稿'
    data=io.BytesIO();doc.save(data);return data.getvalue()
