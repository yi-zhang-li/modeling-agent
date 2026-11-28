"""Return actual results to a specific revision of a question handoff."""
from contextlib import closing, contextmanager
import csv
from hashlib import sha256
from itertools import islice
from pathlib import Path
import re

from . import data_tools as dt, intake, questions
from .store import now

FILE_TYPES = {".txt", ".md", ".csv", ".tsv", ".xlsx", ".json", ".pdf", ".png", ".jpg", ".jpeg", ".svg", ".zip"}
TABLE_TYPES = {".csv", ".tsv", ".xlsx"}
LABELS = {"missing": "待上传", "pending": "待核验", "verified": "已核验", "stale": "旧交接待核对",
          "inputs_changed": "前序结果变化待复核", "audit_review": "表格验收待处理",
          "replaced": "已替换", "history": "历史交接"}
MAX_CELL_ROW = 100_000


def review_of(result):
    reviews = result["reviews"] if result else []
    return reviews[-1] if reviews else None


def coverage(entries, packet, upstream):
    """Resolve which submissions are eligible for citation in this handoff."""
    from . import result_audit

    by_ref = {entry["result_id"]: entry for entry in entries}
    active = [entry for entry in entries if packet and entry["packet_id"] == packet["id"]]
    current = {entry["result_id"]: entry for entry in active}
    rows = []
    for spec in packet["delivery"]["results"] if packet else ():
        ref = spec["id"]
        evidence = current.get(ref)
        review = review_of(evidence)
        status = ("verified" if review and review["verified"] else "pending") if evidence else (
            "stale" if ref in by_ref else "missing"
        )
        if status == "verified" and review.get("upstream_results", {}) != upstream:
            status = "inputs_changed"
        rows.append({"id": ref, "status": status, "evidence": evidence})
    result_audit.apply(rows, active)
    latest = {row["evidence"]["id"] for row in rows if row["evidence"]}
    history = [
        {**entry, "status": "replaced" if packet and packet["id"] == entry["packet_id"] else "history"}
        for entry in reversed(entries) if entry["id"] not in latest
    ]
    return rows, history


def ledger(p, state):
    """Read results in question order so a stale input propagates to its dependents."""
    grouped = {}
    for entry in p.get("question_results", []):
        grouped.setdefault(entry["question"], []).append(entry)
    output = {}
    for q, item in state.items():
        upstream = {}
        for previous in item["needs"]:
            for row in output[previous]["rows"]:
                if row["id"].startswith(previous + "-R"):
                    result = row["evidence"]
                    upstream[row["id"]] = {
                        "evidence_id": result["id"], "file": result["file"]["name"],
                        "sha256": result["file"]["sha256"],
                    } if row["status"] == "verified" else None
        rows, history = coverage(grouped.get(q, []), item["packet"], upstream)
        output[q] = {"rows": rows, "history": history, "upstream": upstream}
    return output


def target(p, q, ref):
    state = questions.current(p)
    item = state.get(q)
    packet = item["packet"] if item else None
    if not packet or not any(spec["id"] == ref for spec in packet["delivery"]["results"]):
        raise ValueError("请选择当前题问有效交接中的结果或验证编号。")
    results = ledger(p, state)[q]
    return packet, next(row for row in results["rows"] if row["id"] == ref), results["upstream"]


def upload(store, p, q, ref, expected_packet, name, content):
    from . import result_audit

    packet, row, _ = target(p, q, ref)
    if expected_packet != packet["id"]:
        raise ValueError("交接版本已更新，请刷新后按当前规格上传。")
    name = intake.clean_name(name)
    ext = Path(name).suffix.lower()
    if ext not in FILE_TYPES or not content or len(content) > intake.MAX_FILE:
        raise ValueError("请选择支持的非空结果文件，单文件最多 40 MB。")
    evidence = row["evidence"]
    file = dt.metadata(name, ext, content, "F")
    if evidence and all(evidence["file"][key] == file[key] for key in ("name", "sha256")):
        try:
            original(store, p, evidence["file"])
        except ValueError:
            store.write_blob(p["id"], evidence["file"]["id"], content)
        return evidence
    if ext == ".xlsx":
        intake.check_office(content)
    result = {"id": dt.identifier("E"), "question": q, "result_id": ref, "packet_id": packet["id"],
              "file": file, "at": now(), "reviews": []}
    if ext in TABLE_TYPES:
        spec = next(spec for spec in packet["delivery"]["results"] if spec["id"] == ref)
        result["audit"] = result_audit.table_check(result, spec, content)
    store.write_blob(p["id"], file["id"], content)
    p.setdefault("question_results", []).append(result)
    return result


def lookup(p, ref):
    result = next((entry for entry in p.get("question_results", []) if entry["id"] == ref), None)
    if not result:
        raise ValueError("找不到这份结果文件。")
    return result


def original(store, p, file):
    try:
        content = store.blob(p["id"], file["id"]).read_bytes()
    except OSError:
        raise ValueError("原始结果附件不可读，请重新上传。") from None
    if len(content) != file["bytes"] or sha256(content).hexdigest() != file["sha256"]:
        raise ValueError("原始结果附件校验不一致，请重新上传。")
    return content


def column_number(letters):
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


@contextmanager
def open_table(content, ext, sheet):
    if ext == ".xlsx":
        intake.check_office(content)
    try:
        with closing(dt.table_rows(content, ext, sheet or None)) as tables:
            title, data = next(tables)
            yield title, iter(data)
    except (csv.Error, StopIteration):
        raise ValueError("无法读取表格或字段过长，请核对原文件。") from None


def cell_values(content, ext, sheet, addresses):
    cells = list(dict.fromkeys(filter(None, re.split(r"[\s,，、;；]+", addresses.upper()))))
    if not cells:
        raise ValueError("请填写有效的引用单元格，例如 B2。")
    locations = {}
    if len(cells) > 20:
        raise ValueError("每个文件最多登记 20 个引用单元格。")
    for cell in cells:
        match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,5})", cell)
        if not match or int(match[2]) > MAX_CELL_ROW:
            raise ValueError(f"引用位置 {cell} 无效，请使用 B2、D3 等单元格地址，行号最多 100000。")
        locations[cell] = (int(match[2]), column_number(match[1]) - 1)
    wanted_rows = {number for number, _ in locations.values()}
    with open_table(content, ext, sheet) as (title, data):
        headers = next(data, ())
        selected = {1: headers}
        for index, row in enumerate(islice(data, max(wanted_rows) - 1), 2):
            if index in wanted_rows:
                selected[index] = row
    values = []
    for cell, (number, column) in locations.items():
        row = selected.get(number, ())
        value = dt.cell_text(row[column]) if column < len(row) else ""
        if not value or len(value) > 1000:
            raise ValueError(f"{title} 的 {cell} 为空、越界或超过 1000 字，请核对原表与位置。")
        values.append({"sheet": title, "cell": cell,
                       "field": dt.cell_text(headers[column])[:200] if column < len(headers) else "",
                       "value": value})
    return values


def preview(store, p, ref, sheet):
    result = lookup(p, ref)
    file = result["file"]
    if file["ext"] not in TABLE_TYPES:
        raise ValueError("表格预览支持 CSV、TSV 和 XLSX。")
    content = original(store, p, file)
    with open_table(content, file["ext"], sheet) as (title, data):
        headers = [dt.cell_text(value)[:200] for value in next(data, ())[:80]]
        rows = [[dt.cell_text(value)[:200] for value in row[:80]] for row in islice(data, 12)]
    return {"name": file["name"], "sheet": title, "headers": headers, "rows": rows}


def review(store, p, body):
    from . import result_audit

    result = lookup(p, body.get("id"))
    packet, row, upstream = target(p, result["question"], result["result_id"])
    if not row["evidence"] or row["evidence"]["id"] != result["id"]:
        raise ValueError("请核验当前交接下最新上传的文件。")
    owner = questions.field(body, "owner", 120)
    note = questions.field(body, "note", 2000)
    verified = body.get("verified")
    if type(verified) is not bool:
        raise ValueError("请选择核验或撤回核验。")
    entry = {"verified": verified, "owner": owner, "note": note, "at": now()}
    if verified:
        file = result["file"]
        content = original(store, p, file)
        addresses = questions.field(body, "cells", 300, required=False)
        location = questions.field(body, "location", 1000, required=False)
        sheet = questions.field(body, "sheet", 100, required=False) if file["ext"] == ".xlsx" else ""
        cells = []
        if addresses:
            if file["ext"] not in TABLE_TYPES:
                raise ValueError("单元格引用适用于 CSV、TSV 和 XLSX。")
            cells = cell_values(content, file["ext"], sheet, addresses)
        if not cells and not location:
            raise ValueError("请填写引用单元格，或说明文件内的页码、图号或段落位置。")
        entry.update(cells=cells, location=location, upstream_results=upstream)
        audit = result.get("audit")
        if file["ext"] in TABLE_TYPES and (not audit or sheet and not audit["custom"] and sheet != audit["sheet"]):
            spec = next(spec for spec in packet["delivery"]["results"] if spec["id"] == row["id"])
            config = {**result_audit.empty_config(), "sheet": sheet}
            result["audit"] = result_audit.table_check(result, spec, content, config)
    result["reviews"].append(entry)
    return result


def citation_lines(row, indent=""):
    from . import result_audit

    ref, status = row["id"], row["status"]
    audit = row.get("audit")
    audit_lines = []
    if audit:
        detail = f" · {audit['sheet']} · {audit['rows']} 行" if audit["sheet"] and audit["status"] != "stale" else ""
        label = "structure_pass" if audit["status"] == "pass" and not audit["custom"] else audit["status"]
        audit_lines.append(f"{indent}  - {result_audit.LABELS[label]}{detail}")
        if audit["issues"]:
            audit_lines.append(f"{indent}  - {audit['issues'][0]['message']}")
        if status == "verified" and audit["metrics"]:
            metrics = " · ".join(f"{name.upper()} {value:.10g}" for name, value in audit["metrics"].items())
            audit_lines.append(f"{indent}  - 明细复算　{metrics}")
    if row.get("related_audits"):
        audit_lines.append(f"{indent}  - 关联验收待处理 {'、'.join(row['related_audits'])}")
    if status != "verified":
        return [f"{indent}- {ref} · {LABELS[status]}", *audit_lines]
    result = row["evidence"]
    review = review_of(result)
    lines = [f"{indent}- {ref} · {result['id']} · {result['file']['name']} · {review['owner']}已核验"]
    if review["location"]:
        lines.append(f"{indent}  - 文件内定位　{review['location']}")
    for cell in review["cells"]:
        field = f"（{cell['field']}）" if cell["field"] else ""
        lines.append(f"{indent}  - {cell['sheet']}!{cell['cell']}{field} = {cell['value']}")
    lines.append(f"{indent}  - 核验说明　{review['note']}")
    return lines + audit_lines


def archive_path(result):
    return f"questions/{result['question']}/results/{result['id']}/{result['file']['name']}"
