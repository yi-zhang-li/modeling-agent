"""Per-question decisions and role handoffs, anchored to the current problem brief."""
import json
import re

from . import assistant, workflow as wf
from .data_tools import identifier
from .store import now

FIGURE_TYPES = {
    "time-series": "时间序列与阈值叠图", "scatter": "散点与拟合诊断", "distribution": "分布与分位比较",
    "interval": "区间与效应比较", "heatmap": "热力图与矩阵", "contour": "等高线与响应面",
    "pareto": "帕累托权衡", "flow": "桑基与流向", "map": "空间分布与路径",
    "network": "关系网络", "schedule": "调度与甘特图", "calibration": "概率或区间校准",
    "bar": "条形与类别比较", "curve": "单参数响应曲线", "ranking": "排名与稳定性",
    "residual": "残差诊断", "diagram": "机制或证明示意", "parallel": "多指标平行坐标",
}
WRITING_SECTIONS = ("问题分析", "模型与求解", "结果与检验", "创新与局限")
ROLES = {"modeling": "建模手", "programming": "编程手", "writing": "论文手"}
ROUTE_EXAMPLE = {
    "comparison": "所有路线共用的划分、场景、预算或评价口径",
    "limits": "选项较少时说明数据与题意限制",
    "routes": [{
        "name": "模型或路线名", "kind": "baseline / recommended / alternative",
        "idea": "题目机制、数学对象、核心结构及为何适用", "algorithms": ["算法、适用前提及取舍"],
        "needs": "使用的数据、参数或缺件", "cost": "实现难度、耗时和算力的预估",
        "innovation": "可检验的题目机制或改动", "trial": "最小验证、主指标及失败条件",
        "fallback": "失败时可切回的路线或补件条件",
    }],
}
MODEL_EXAMPLE = {
    "steps": ["有顺序的解题步骤及其与题目的关系"],
    "variables": ["符号、含义、索引、单位、取值域和参数来源"],
    "formulas": [{"equation": "核心公式或可检查的形式化约束",
                  "meaning": "为何需要、适用范围和实现位置", "covers": ["本问交付编号"]}],
    "inputs": ["文件名、工作表、字段、连接键、粒度、单位和必要的数据处理"],
    "solver": "按确认方法给训练、求解或推导步骤，含参数选择、停止条件及异常处理",
    "check": "最小手算例或独立复核办法及通过条件",
    "innovation": {
        "change": "题目机制、基准的不足与本方案可单独检验的改动",
        "baseline": "同口径基准及共享条件", "ablation": "只改变该机制的对照或等价检验",
        "metric": "主指标、单位和判断方式", "falsify": "否证条件及失败后怎样改写结论",
    },
    "missing": ["具体缺件、参数或上游输出，以及影响"],
}
PROGRAMMING_EXAMPLE = {
    "results": [{
        "id": "R1 或 V1（结果或验证）", "covers": ["本问交付编号"], "file": "题目要求的文件名或相对路径",
        "grain": "记录粒度及主键", "fields": ["精确列名或结构字段"],
        "units": "字段单位、精度或无量纲含义", "acceptance": "可复算的通过条件",
    }],
    "figures": [{
        "type": "已给图型代码", "result_id": "同一回复的 R1 或 V1", "fields": ["源结果字段"],
        "purpose": "本图唯一主要判断及为何适合这个图型",
        "axes": "横纵轴、图例、单位及区间含义", "filter": "样本与场景过滤、对照条件",
        "export": "图名、尺寸与保存格式",
    }],
    "figure_refs": ["引用已有图的编号"],
    "figure_note": "无需新图时说明理由或如何复用",
    "reproduce": "脚本入口、运行命令、依赖、配置、种子、日志与运行状态",
}
WRITING_EXAMPLE = {
    "writing": [{
        "section": "问题分析 / 模型与求解 / 结果与检验 / 创新与局限",
        "point": "本段要回答的判断", "covers": ["本问交付编号"],
        "result_ids": ["同一回复的 R1 或 V1"], "figure_ids": ["本问图号或已声明的引用图号"],
        "approach": "按题意、公式、结果和边界组织文字的具体写法",
        "caution": "易错口径、结果待补项和如何核对",
    }],
}


def brief_rows(p):
    brief = wf.active(p, "brief")
    return brief["data"]["questions"] if brief else []


def prerequisites(rows):
    prior = set()
    links = {}
    for row in rows:
        refs = row.get("depends_on") or re.findall(
            r"Q[1-9][0-9]{0,2}(?![0-9])", " ".join(row.get("dependencies", []))
        )
        links[row["id"]] = list(dict.fromkeys(ref for ref in refs if ref in prior))
        prior.add(row["id"])
    return links


def current(p, exclude=None):
    """Resolve versioned inputs, including the exact prior handoffs behind figure references."""
    brief = wf.active(p, "brief")
    if not brief:
        return {}
    rows = brief["data"]["questions"]
    links = prerequisites(rows)
    records = p.get("question_work", {})
    items = {}
    for row in rows:
        q = row["id"]
        record = records.get(q, {})
        items[q] = {
            name: record[name] if record.get(name, {}).get("brief_id") == brief["id"] else None
            for name in ("options", "decision")
        }
        items[q].update(packet=None, needs=links[q], previous=bool(record.get("packet")))
    visiting, resolved = set(), set()

    def packet(q):
        if q not in items or q == exclude or q in visiting:
            return None
        item = items[q]
        if q in resolved:
            return item["packet"]
        visiting.add(q)
        decision = item["decision"]
        previous = records.get(q, {}).get("packet")
        if decision and previous and previous.get("decision_id") == decision["id"]:
            upstream = upstream_versions(items, links[q], packet)
            figures = {ref: (packet(ref) or {}).get("id", "") for ref in previous.get("figure_sources", {})}
            if upstream == previous["upstream"] and figures == previous.get("figure_sources", {}):
                item["packet"] = previous
        visiting.remove(q)
        resolved.add(q)
        return item["packet"]

    for q in items:
        packet(q)
    return items


def upstream_versions(state, refs, packet):
    return {ref: {"decision": (state[ref]["decision"] or {}).get("id", ""),
                  "handoff": (packet(ref) or {}).get("id", "")} for ref in refs}


def scope(p, q, handoff=False):
    rows = brief_rows(p)
    row = next((row for row in rows if row["id"] == q), None)
    if not row:
        raise ValueError("请先完成整题分析并选择当前题问。")
    if p["mode"] == "contest" and not wf.active(p, "brief")["approved"]:
        raise ValueError("参赛项目请先在分步建模页人工核验问题卡。")
    if handoff and not current(p)[q]["decision"]:
        raise ValueError("请由团队确认本问的模型和求解算法。")
    return row


def field(value, name, limit=2200, required=True):
    raw = value.get(name)
    if isinstance(raw, str) and raw.strip() and len(raw.strip()) <= limit:
        return raw.strip()
    if not required and (raw is None or isinstance(raw, str) and not raw.strip()):
        return ""
    raise ValueError(f"{name} 需填写 1–{limit} 字的内容。")


def entries(value, name, limit=16, required=True, objects=False):
    rows = value.get(name, [])
    expected = dict if objects else str
    if not isinstance(rows, list) or len(rows) > limit or (required and not rows):
        raise ValueError(f"{name} 需提供{'至少 1 项、' if required else ''}最多 {limit} 项。")
    if any(not isinstance(row, expected) or (not objects and (not row.strip() or len(row) > 2200)) for row in rows):
        raise ValueError(f"{name} 中有空值、超长内容或类型错误。")
    return rows if objects else list(dict.fromkeys(row.strip() for row in rows))


def references(value, name, allowed, required=False):
    refs = entries(value, name, limit=24, required=required)
    unknown = set(refs) - allowed
    if unknown:
        raise ValueError(f"{name} 有无效引用：{'、'.join(sorted(unknown))}。")
    return refs


def record(p, q, key, value):
    work = p.setdefault("question_work", {}).setdefault(q, {})
    if previous := work.get(key):
        work.setdefault("history", []).append({"kind": key, **previous})
    work[key] = value


def revision(p, **data):
    return {"id": identifier("QW"), "brief_id": wf.active(p, "brief")["id"], "at": now(), **data}


def decide(p, q, data):
    scope(p, q)
    item = current(p)[q]
    options, existing = item["options"], item["decision"]
    if "route_id" not in data and existing:
        route, options_id = existing["route"], existing["options_id"]
    else:
        route_id = field(data, "route_id", 80, required=False)
        route = next((r for r in options["routes"] if r["id"] == route_id), None) if options and route_id else None
        if route_id and not route:
            raise ValueError("候选路线已更新，请重新选择当前候选或录入团队方案。")
        options_id = options["id"] if route else ""
    selected = {
        "route": route, "options_id": options_id,
        "model": field(data, "model", 800), "algorithm": field(data, "algorithm", 1200),
        "bounds": field(data, "bounds", 2200, required=False),
        "owner": field(data, "owner", 120), "rationale": field(data, "rationale", 1600),
    }
    if existing and all(existing[key] == value for key, value in selected.items()):
        return existing
    decision = revision(p, **selected)
    record(p, q, "decision", decision)
    return decision


def materials(p, row, state):
    q = row["id"]
    upstream = []
    for ref in state[q]["needs"]:
        item = state[ref]
        previous = item["packet"]
        decision = item["decision"]
        upstream.append({
            "question": ref,
            "decision": {"id": decision["id"], "model": decision["model"]} if decision else None,
            "handoff": previous["id"] if previous else None,
            "expected_results": [
                {key: result[key] for key in ("id", "file", "grain", "fields", "units")}
                for result in previous["delivery"]["results"] if result["id"].startswith(ref + "-R")
            ] if previous else [],
        })
    return {
        "question": row, "overview": wf.active(p, "brief")["data"].get("overview", ""),
        "deliverables": [d for d in wf.deliverables(p) if d["question"] == q],
        "notes": p["notes"], "sources": wf.source_context(p, 18000),
        "field_contracts": p.get("contracts", []), "upstream": upstream,
    }


def generate_options(p, cfg, q):
    row = scope(p, q)
    prompt = (
        f"只比较 {q} 的候选解题路线。用一个可执行基准，数据允许时给 5–8 条机制不同的路线（基准计入）。"
        "按可行性推荐至多一条，其他为备选。不要把换一个求解器当作新模型。"
        "每条列可用算法、数据和资源成本，创新写成待实测命题，列最小试验和失败后的回退。"
        "比较使用同样本、情景、预算或评价口径。路线少于三条时写明限制。"
        "不要确认团队选择，不要运行或编造结果。\n返回 JSON 结构："
        + json.dumps(ROUTE_EXAMPLE, ensure_ascii=False)
        + "\n题问和资料：" + json.dumps(materials(p, row, current(p)), ensure_ascii=False)
    )

    def validate(value):
        routes = []
        for raw in entries(value, "routes", 8, objects=True):
            route = {key: field(raw, key, 850) for key in ROUTE_EXAMPLE["routes"][0] if key != "algorithms"}
            if route["kind"] not in ("baseline", "recommended", "alternative"):
                raise ValueError("kind 使用 baseline、recommended 或 alternative。")
            route["algorithms"] = entries(raw, "algorithms", 5)
            routes.append({"id": f"{q}-M{len(routes) + 1}", **route})
        kinds = [route["kind"] for route in routes]
        if kinds.count("baseline") != 1 or kinds.count("recommended") > 1:
            raise ValueError("请给出一个基准和至多一个推荐。")
        if len({route["name"].casefold() for route in routes}) != len(routes):
            raise ValueError("请合并名称重复的路线。")
        return {
            "comparison": field(value, "comparison"), "limits": field(value, "limits", required=len(routes) < 3),
            "routes": routes,
        }

    result, log_id = assistant.call(p, cfg, "逐问选型", wf.SYSTEM, prompt, validate, reasoning=False)
    return revision(p, **result, log_id=log_id)


def validate_model(value, deliverables):
    out = {key: field(value, key) for key in ("solver", "check")}
    for key in ("steps", "variables", "inputs", "missing"):
        out[key] = entries(value, key, required=key != "missing")
    out["formulas"] = [
        {"equation": field(row, "equation"), "meaning": field(row, "meaning"),
         "covers": references(row, "covers", deliverables)}
        for row in entries(value, "formulas", objects=True)
    ]
    if deliverables - {ref for formula in out["formulas"] for ref in formula["covers"]}:
        raise ValueError("核心公式或推导需逐项关联本问交付编号。")
    innovation = value.get("innovation")
    if not isinstance(innovation, dict):
        raise ValueError("请提供单独的创新与验证说明。")
    out["innovation"] = {key: field(innovation, key) for key in MODEL_EXAMPLE["innovation"]}
    return out


def figure_register(state):
    return [
        {"question": q, "packet_id": item["packet"]["id"], **figure}
        for q, item in state.items() if item["packet"]
        for figure in item["packet"]["delivery"]["figures"]
    ]


def qualify(q, ref):
    return ref if ref.startswith(q + "-") else f"{q}-{ref}"


def validate_programming(value, q, deliverables, registry):
    results = {}
    paths = set()
    for raw in entries(value, "results", objects=True):
        ref = qualify(q, field(raw, "id", 20))
        if not re.fullmatch(re.escape(q) + r"-[RV][1-9][0-9]?", ref) or ref in results:
            raise ValueError("结果编号需要唯一，使用 R1、V1 等格式。")
        row = {key: field(raw, key) for key in ("file", "grain", "units", "acceptance")}
        path = row["file"].replace("\\", "/")
        if path.startswith("/") or ".." in path.split("/") or path.casefold() in paths or ":" in path:
            raise ValueError("结果规格需要各自唯一的相对路径。")
        paths.add(path.casefold())
        row["fields"] = entries(raw, "fields", 24)
        row["covers"] = references(raw, "covers", deliverables)
        results[ref] = {"id": ref, **row}
    delivered = {ref for rid, row in results.items() if rid.startswith(q + "-R") for ref in row["covers"]}
    if deliverables - delivered or not any(ref.startswith(q + "-V") for ref in results):
        raise ValueError("结果需覆盖本问各项交付，并安排至少一项 V 类独立验证。")
    existing = {row["id"]: row for row in registry}
    types = {row["type"]: row["id"] for row in registry}
    figures = []
    purposes = {re.sub(r"[^\w]", "", row["purpose"].casefold()) for row in registry}
    for raw in entries(value, "figures", limit=8, required=False, objects=True):
        kind = field(raw, "type", 40)
        if kind not in FIGURE_TYPES:
            raise ValueError("图型使用提供的代码。")
        if kind in types:
            raise ValueError(f"图型 {FIGURE_TYPES[kind]} 已由 {types[kind]} 使用，请复用该图、合并面板或选择其他图型。")
        ref = qualify(q, field(raw, "result_id", 20))
        if ref not in results:
            raise ValueError(f"图表源结果 {ref} 不在本问结果规格中。")
        row = {key: field(raw, key) for key in ("purpose", "axes", "filter", "export")}
        purpose = re.sub(r"[^\w]", "", row["purpose"].casefold())
        if not purpose or purpose in purposes:
            raise ValueError("同一主要判断请由一张主图支持。")
        purposes.add(purpose)
        fid = f"{q}-F{len(figures) + 1}"
        types[kind] = fid
        figures.append({"id": fid, "type": kind, "result_id": ref, **row,
                        "fields": references(raw, "fields", set(results[ref]["fields"]), required=True)})
    reused = references(value, "figure_refs", set(existing))
    figure_note = field(value, "figure_note", required=not (figures or reused))
    return {
        "results": list(results.values()), "figures": figures, "figure_refs": reused,
        "figure_note": figure_note, "reproduce": field(value, "reproduce"),
    }


def validate_writing(value, q, deliverables, programming):
    results = {row["id"]: row for row in programming["results"]}
    figure_sources = {row["id"]: row["result_id"] for row in programming["figures"]}
    figure_ids = figure_sources.keys() | set(programming["figure_refs"])
    writing = []
    for raw in entries(value, "writing", 12, objects=True):
        row = {key: field(raw, key) for key in ("section", "point", "approach", "caution")}
        if row["section"] not in WRITING_SECTIONS:
            raise ValueError("写作指引需使用给定的小节名称。")
        row["covers"] = references(raw, "covers", deliverables)
        refs = {qualify(q, ref) for ref in entries(raw, "result_ids", required=False)}
        if refs - results.keys():
            raise ValueError("论文段落只能引用本问已登记的结果规格。")
        row["result_ids"] = [ref for ref in results if ref in refs]
        row["figure_ids"] = references(raw, "figure_ids", figure_ids)
        missing_sources = {figure_sources[fig] for fig in row["figure_ids"] if fig in figure_sources} - refs
        if missing_sources:
            raise ValueError("本问图表和论文段落须引用同一结果规格。请补上 " + "、".join(sorted(missing_sources)) + "。")
        if row["section"] == "结果与检验":
            if not refs or set(row["covers"]) - {ref for rid in refs for ref in results[rid]["covers"]}:
                raise ValueError("结果与检验段需要引用覆盖相同交付项的结果编号。")
        writing.append(row)
    result_sections = [row for row in writing if row["section"] == "结果与检验"]
    if not any(ref.startswith(q + "-V") for row in result_sections for ref in row["result_ids"]):
        raise ValueError("结果与检验段需指明至少一项待复核的验证规格。")
    if set(WRITING_SECTIONS) - {row["section"] for row in writing} or deliverables - {
        ref for row in result_sections for ref in row["covers"]
    }:
        raise ValueError("补齐四类写作指引，结果与检验段需覆盖本问各交付项。")
    return writing


def generate_handoff(p, config, q, progress):
    row = scope(p, q, handoff=True)
    state = current(p, exclude=q)
    decision = state[q]["decision"]
    context = materials(p, row, state)
    deliverables = {row["id"] for row in context["deliverables"]}
    if not deliverables:
        raise ValueError("本问没有可验收交付项。请先补充问题卡的交付物。")
    context["decision"] = decision
    progress(f"{q} · 细化已确认方案的公式与检验")
    prompt = (
        f"为团队已经确认的 {q} 方案生成建模手的设计。严格保持模型、算法、约束及允许调整范围。"
        "写出每项交付对应的公式或推导、单位和索引、数据处理、求解步骤、最小算例或独立复核、"
        "创新与同口径对照、消融、指标及否证条件。已定方法缺少独立创新时说明当前边界。"
        "数据或前问产物尚缺时列影响和等待条件。只写设计，不计算或编造结果。"
        "\n返回 JSON 结构：" + json.dumps(MODEL_EXAMPLE, ensure_ascii=False)
        + "\n当前题问与方案：" + json.dumps(context, ensure_ascii=False)
    )
    model, model_log = assistant.call(p, config("modeler"), "逐问建模交接", wf.SYSTEM, prompt,
                                      lambda value: validate_model(value, deliverables), reasoning=False)
    progress(f"{q} · 设计结果文件、图表和复现步骤")
    registry = figure_register(state)
    figure_context = [{key: fig[key] for key in ("id", "type", "purpose", "result_id")} for fig in registry]
    prompt = (
        f"为团队已经确认的 {q} 方案设计编程交付。只写设计。"
        "保留题面文件名、格式、字段、粒度、单位及禁用项。R 类输出逐项覆盖题问交付，V 类给公平对照、"
        "创新消融或独立检验，列字段、主键、单位和验收。图表按判断挑选有必要的高级表达。"
        "相同图型或同一证据用途优先复用既有图；figure_refs 填已有图号。新图按回复顺序编号 "
        f"{q}-F1、{q}-F2；每图写数据字段、轴、单位、过滤、对照和保存规格。"
        "\n返回 JSON 结构：" + json.dumps(PROGRAMMING_EXAMPLE, ensure_ascii=False)
        + "\n图型代码：" + json.dumps(FIGURE_TYPES, ensure_ascii=False)
        + "\n可用既有图：" + json.dumps(figure_context, ensure_ascii=False)
        + "\n当前题问与方案：" + json.dumps(context, ensure_ascii=False)
        + "\n建模规格：" + json.dumps(model, ensure_ascii=False)
    )
    delivery, program_log = assistant.call(p, config("programmer"), "逐问编程交接", wf.SYSTEM, prompt,
                                           lambda value: validate_programming(value, q, deliverables, registry),
                                           reasoning=False)
    reuse = {row["id"]: row for row in registry if row["id"] in delivery["figure_refs"]}
    progress(f"{q} · 生成逐段论文写法与核对要点")
    prompt = (
        f"为团队已经确认的 {q} 方案生成论文写作指引。"
        "分四类段落说明题意怎样导向公式，为什么采用这些约束、怎样用表和图回答题问，以及最易写错的口径。"
        "通过给定的编号引用公式对应的交付、结果和图表，正文建议只说明写法和推理顺序。"
        "结果与检验段逐项对应交付和结果规格；引用本问图时同时列出其源结果 result_id。"
        "字段、单位、公式和实测数值由工作台依据登记记录展示。"
        "创新说明用哪个基准和消融支撑，结论能推广到哪里。所有结果仍待团队实际运行和核验。"
        "\n返回 JSON 结构：" + json.dumps(WRITING_EXAMPLE, ensure_ascii=False)
        + "\n当前题问、交付及定案：" + json.dumps(context, ensure_ascii=False)
        + "\n建模规格：" + json.dumps(model, ensure_ascii=False)
        + "\n结果与图表规格：" + json.dumps(delivery, ensure_ascii=False)
        + "\n本问复用的图：" + json.dumps(list(reuse.values()), ensure_ascii=False)
    )
    writing, writing_log = assistant.call(p, config("writer"), "逐问论文交接", wf.SYSTEM, prompt,
                                          lambda value: validate_writing(value, q, deliverables, delivery),
                                          reasoning=False)
    delivery["writing"] = writing
    return revision(
        p, question=q, decision_id=decision["id"],
        upstream=upstream_versions(state, state[q]["needs"], lambda ref: state[ref]["packet"]),
        figure_sources={figure["question"]: figure["packet_id"] for figure in reuse.values()},
        reused_figures=list(reuse.values()), model=model, delivery=delivery,
        logs=[model_log, program_log, writing_log],
    )


def formulas(packet):
    return [{**row, "id": f"{packet['question']}-EQ{i}"}
            for i, row in enumerate(packet["model"]["formulas"], 1)]


def matching_formulas(packet, deliverables):
    return [row["id"] for row in formulas(packet) if set(row["covers"]).intersection(deliverables)]


def model_text(packet):
    data = packet["model"]
    lines = ["## 解题步骤", *[f"{i}. {step}" for i, step in enumerate(data["steps"], 1)],
             "", "## 变量、参数与数据", *[f"- {entry}" for entry in data["variables"] + data["inputs"]],
             "", "## 核心公式"]
    for row in formulas(packet):
        lines.extend(["", f"### {row['id']}", "", row["equation"], "",
                      f"{row['meaning']}　{'、'.join(row['covers'])}".strip()])
    lines.extend(["", "## 求解与独立验收", "", data["solver"], "", data["check"], "", "## 创新与否证", ""])
    labels = {"change": "改动及机制", "baseline": "同口径基准", "ablation": "消融或等价检验",
              "metric": "主指标", "falsify": "失败条件"}
    lines.extend(f"- **{label}**　{data['innovation'][key]}" for key, label in labels.items())
    if data["missing"]:
        lines.extend(["", "## 待补输入或口径", *[f"- {entry}" for entry in data["missing"]]])
    return "\n".join(lines)


def result_specs(packet):
    delivery = packet["delivery"]
    lines = ["## 结果与验证文件"]
    for row in delivery["results"]:
        lines.extend(["", f"### {row['id']} · {row['file']}",
                      f"- 交付编号　{'、'.join(row['covers']) or '验证或诊断'}",
                      f"- 粒度与键　{row['grain']}", f"- 字段　{'、'.join(row['fields'])}",
                      f"- 单位与精度　{row['units']}", f"- 验收　{row['acceptance']}"])
        if refs := matching_formulas(packet, row["covers"]):
            lines.append(f"- 关联公式　{'、'.join(refs)}")
    lines.extend(["", "## 图表规格"])
    for row in delivery["figures"]:
        lines.extend(["", f"### {row['id']} · {FIGURE_TYPES[row['type']]}",
                      f"- 判断　{row['purpose']}", f"- 来源　{row['result_id']} / {'、'.join(row['fields'])}",
                      f"- 坐标与单位　{row['axes']}", f"- 样本与条件　{row['filter']}",
                      f"- 保存　{row['export']}"])
    for row in packet["reused_figures"]:
        lines.append(f"- 引用 {row['id']}（{row['packet_id']}） · {row['purpose']}　沿用源图的口径与图注。")
    if delivery["figure_note"]:
        lines.append(delivery["figure_note"])
    lines.extend(["", "## 运行与复现", "", delivery["reproduce"]])
    return "\n".join(lines)


def writing_text(packet):
    own_figures = {figure["id"]: figure["result_id"] for figure in packet["delivery"]["figures"]}
    lines = []
    for index, row in enumerate(packet["delivery"]["writing"], 1):
        lines.extend([f"## {packet['question']}-W{index} · {row['section']}", "", f"- 段落任务　{row['point']}",
                      f"- 写法　{row['approach']}", f"- 核对　{row['caution']}"])
        if row["covers"]:
            lines.append(f"- 交付编号　{'、'.join(row['covers'])}")
        scope = row["covers"]
        if row["section"] == "模型与求解" and not scope:
            scope = [ref for formula in formulas(packet) for ref in formula["covers"]]
        if refs := matching_formulas(packet, scope):
            lines.append(f"- 关联公式　{'、'.join(refs)}")
        refs = list(dict.fromkeys(row["result_ids"] + [own_figures[ref] for ref in row["figure_ids"] if ref in own_figures]))
        if refs:
            lines.append(f"- 结果编号　{'、'.join(refs)}")
        if row["figure_ids"]:
            lines.append(f"- 图表　{'、'.join(row['figure_ids'])}")
        lines.append("")
    return "\n".join(lines)


def documents(p, q, item, result_ledger=None, snapshot=None):
    from . import output_versions, question_results

    if result_ledger is None or snapshot is None:
        state = current(p)
        result_ledger = question_results.ledger(p, state)
        snapshot = output_versions.snapshots(p, state, result_ledger)[q]

    packet, decision = item["packet"], item["decision"]
    row = next(row for row in brief_rows(p) if row["id"] == q)
    context = [
        f"题问　{q} · {row['ask']}", f"题面定位　{'、'.join(row.get('sources', [])) or '待确认'}",
        f"问题卡版本　{packet['brief_id']}", f"团队定案　{decision['id']} · {decision['owner']}",
        f"本问交接版本　{packet['id']}", f"模型　{decision['model']}", f"求解算法　{decision['algorithm']}",
        f"本问输出指纹　{snapshot['fingerprint']}",
        f"确认依据　{decision['rationale']}",
    ]
    if decision["bounds"]:
        context.append("团队约束与调整范围　" + decision["bounds"])
    if row.get("constraints"):
        context.append("题面硬约束　" + "；".join(row["constraints"]))
    for ref, versions in packet["upstream"].items():
        context.append(f"前序 {ref}　定案 {versions['decision'] or '待确认'} · 交接 {versions['handoff'] or '待补'}")
        upstream = p.get("question_work", {}).get(ref, {}).get("packet")
        if versions["handoff"] and upstream and upstream["id"] == versions["handoff"]:
            for result in upstream["delivery"]["results"]:
                if result["id"].startswith(ref + "-R"):
                    context.append(f"前序预期文件　{result['id']} · {result['file']} · "
                                   f"{result['grain']} · {'、'.join(result['fields'])} · {result['units']}")
    context.extend(row.get("dependencies", []))
    context.extend(f"附件　{source['name']}（{source['id']}）" for source in p["sources"] if source.get("kind") != "reference")
    sources = {source["id"]: source["name"] for source in p["sources"]}
    for contract in p.get("contracts", []):
        name = sources.get(contract["source_id"], contract["source_id"])
        for field in contract["fields"]:
            context.append(f"字段约定　{name} / {contract['sheet']} / {field['name']} · "
                           f"{field['role']} · {field['unit'] or '单位待确认'} · {field['note']}")
    outputs = [row for row in wf.deliverables(p) if row["question"] == q]
    context.extend(f"{output['id']}　{output['text']}" for output in outputs)
    if p["notes"].strip():
        context.append("团队题面与要求\n" + p["notes"])
    for ref, basis in result_ledger[q]["upstream"].items():
        provenance = f"{basis['evidence_id']} · {basis['file']} · SHA-256 {basis['sha256']}" if basis else "当前待核验"
        context.append(f"前序结果 {ref}　{provenance}")
    citations = ["## 结果回填与图表数据来源", ""]
    for result in result_ledger[q]["rows"]:
        citations.extend(question_results.citation_lines(result))
    for figure in snapshot["figures"]:
        source = figure["source_evidence_id"] or question_results.LABELS[figure["source_status"]]
        citations.append(f"- {figure['id']} · 数据结果 {figure['result_id']} · {source}")
    common = "\n\n".join(("\n".join(context), model_text(packet), result_specs(packet), "\n".join(citations)))
    coding = (
        f"# {q} 编程运行提示词\n\n"
        f"你是本队编程手。读取题面和附件，只实现 {q} 的团队定案。"
        "在本问的工作目录按下列公式、约束、字段和结果规格编写并实际运行代码。"
        "优先核对输入和最小算例，再进行主实验、同口径基准及创新检验。"
        "缺字段、求解不可行或运行失败时，记录受影响产物、日志与重跑条件。"
        "逐项给出实际运行状态、原始结果位置与复现命令。图表引用已有编号时保留同一数据口径。\n\n"
        f"{common}\n"
    )
    return {
        "modeling": f"# {q} 建模交接\n\n{common}\n",
        "programming": coding,
        "writing": f"# {q} 论文写作指引\n\n{common}\n\n## 写作安排\n\n{writing_text(packet)}\n",
    }
