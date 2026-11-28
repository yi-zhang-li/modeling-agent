"""Check returned tables using the active delivery specification and original files."""
from collections import Counter
from itertools import islice
import math
import re
from xml.etree.ElementTree import ParseError

from . import data_tools as dt, question_results as qr, questions

MAX_DATA_ROWS = 100_000
LABELS = {"pass": "表格验收通过", "structure_pass": "表头与行结构通过",
          "fail": "表格验收未通过", "incomplete": "表格验收未完成",
          "stale": "表格验收待重跑"}


def basis(entry):
    return {"evidence_id": entry["id"], "file": entry["file"]["name"], "sha256": entry["file"]["sha256"]}


def empty_config():
    return {"sheet": "", "keys": [], "actual": "", "predicted": "", "comparison_result": "",
            "comparison_sheet": "", "comparison_cell": "", "comparison_metric": "", "tolerance": 1e-6}


def table_check(entry, spec, content, config=None, *, custom=False):
    """Inspect at most MAX_DATA_ROWS records. Publish metrics only for a complete, valid table."""
    config = empty_config() if config is None else config
    report = {"source": basis(entry), "custom": custom, "config": config, "sheet": "",
              "status": "pass", "rows": 0, "issues": [], "metrics": {}}
    issues = {}

    def add(kind, message, example=""):
        issue = issues.setdefault(kind, {"kind": kind, "message": message, "count": 0, "examples": []})
        issue["count"] += 1
        if example and len(issue["examples"]) < 4:
            issue["examples"].append(example)

    actual, predicted, keys = config["actual"], config["predicted"], config["keys"]
    required = dict.fromkeys([*map(str.strip, spec["fields"]), *keys, *filter(None, (actual, predicted))])
    truncated = False
    errors = []
    seen = {}
    try:
        with qr.open_table(content, entry["file"]["ext"], config["sheet"]) as (sheet, rows):
            report["sheet"] = sheet
            headers = list(map(dt.cell_text, next(rows, ())))
            duplicates = [name for name, count in Counter(headers).items() if name and count > 1]
            if not headers or "" in headers:
                add("header", "表头为空或含无名列。")
            if duplicates:
                add("duplicate_headers", "重复列名 " + "、".join(duplicates[:8]))
            missing = [name for name in required if name not in headers]
            if missing:
                add("missing_headers", "缺少列 " + "、".join(missing))
            positions = {name: i for i, name in enumerate(headers)}
            key_indices = [positions[name] for name in keys] if all(name in positions for name in keys) else []
            has_metrics = bool(actual and actual in positions and predicted in positions)
            for number, row in enumerate(islice(rows, MAX_DATA_ROWS + 1), 2):
                if number > MAX_DATA_ROWS + 1:
                    truncated = True
                    add("limit", f"超过 {MAX_DATA_ROWS:,} 行，验收覆盖前 {MAX_DATA_ROWS:,} 行。")
                    break
                if not any(map(dt.cell_text, row)):
                    continue
                report["rows"] += 1
                location = f"第 {number} 行"
                if len(row) != len(headers):
                    add("width", "数据行的列数与表头不一致。", location)
                    continue
                if key_indices:
                    key = tuple(dt.cell_text(row[i]) for i in key_indices)
                    if "" in key:
                        add("empty_key", "主键含空值。", location)
                    elif key in seen:
                        add("duplicate_key", "主键重复。", location + f"与第 {seen[key]} 行重复")
                    else:
                        seen[key] = number
                if has_metrics:
                    y, estimate = (dt.num(dt.cell_text(row[positions[name]])) for name in (actual, predicted))
                    error = abs(y - estimate) if y is not None and estimate is not None else math.inf
                    if not math.isfinite(error):
                        add("numeric", "真实值、预测值或两者的绝对误差无法表示为有限数。", location)
                    else:
                        errors.append(error)
            if not report["rows"] and not truncated:
                add("empty_table", "没有可验收的数据行。")
    except (ValueError, OSError, ParseError) as exc:
        add("read", str(exc)[:300])
    report["issues"] = list(issues.values())
    if issues:
        report["status"] = "incomplete" if issues.keys() <= {"limit", "read"} else "fail"
    elif errors:
        # Scaling keeps finite large errors from overflowing when squared or summed.
        scale = max(errors)
        scaled = [error / scale for error in errors] if scale else [0.0]
        report["metrics"] = {
            "mae": math.fsum(scaled) / len(scaled) * scale,
            "rmse": math.sqrt(math.fsum(error * error for error in scaled) / len(scaled)) * scale,
        }
    return report


def compare(store, p, entry, report):
    cfg = report["config"]
    check = {**basis(entry), "ref": cfg["comparison_result"], "cell": cfg["comparison_cell"],
             "sheet": cfg["comparison_sheet"], "metric": cfg["comparison_metric"], "ok": None}
    report["comparison"] = check
    if report["status"] != "pass":
        return
    file = entry["file"]
    try:
        content = qr.original(store, p, file)
        cell, = qr.cell_values(content, file["ext"], check["sheet"], check["cell"])
        check["sheet"] = cell["sheet"]
        observed = dt.num(cell["value"])
        if observed is None or observed < 0:
            raise ValueError("汇总单元格须填写有限且非负的误差值。")
        computed = report["metrics"][check["metric"]]
        delta = abs(computed - observed)
        check.update(observed=observed, computed=computed, delta=delta, ok=delta <= cfg["tolerance"])
        if not check["ok"]:
            raise ValueError(f"{check['ref']} 的 {check['sheet']}!{check['cell']} 中，"
                             f"{check['metric'].upper()} 填写 {observed:.12g}，复算 {computed:.12g}，"
                             f"差 {delta:.12g}，允许差 {cfg['tolerance']:.12g}。")
    except (ValueError, OSError, ParseError) as exc:
        check["ok"] = False
        report["status"] = "fail"
        report["issues"].append({"kind": "comparison", "message": str(exc)[:300], "count": 1, "examples": []})


def audit(store, p, body):
    entry = qr.lookup(p, body.get("id"))
    packet, row, _ = qr.target(p, entry["question"], entry["result_id"])
    if not row["evidence"] or row["evidence"]["id"] != entry["id"] or entry["file"]["ext"] not in qr.TABLE_TYPES:
        raise ValueError("请选择当前交接最近上传的 CSV、TSV 或 XLSX 文件。")
    cfg = {key: questions.field(body, key, 900 if key == "keys" else 200, required=False)
           for key in empty_config()}
    cfg["keys"] = list(dict.fromkeys(part.strip() for part in re.split(r"[,，\n]+", cfg["keys"]) if part.strip()))
    if len(cfg["keys"]) > 16:
        raise ValueError("组合主键最多 16 列。")
    if bool(cfg["actual"]) != bool(cfg["predicted"]) or cfg["actual"] and cfg["actual"] == cfg["predicted"]:
        raise ValueError("复算误差需要填写两个不同的列名，分别对应真实值和预测值。")
    if cfg["sheet"] and entry["file"]["ext"] != ".xlsx":
        raise ValueError("工作表名称仅适用于 XLSX。")
    comparison = None
    tolerance = cfg["tolerance"]
    cfg["tolerance"] = dt.num(tolerance) if tolerance else 1e-6
    if cfg["tolerance"] is None or cfg["tolerance"] < 0:
        raise ValueError("允许差须为有限且非负的数值，例如 0.005。")
    ref = cfg["comparison_result"]
    if ref:
        if not cfg["actual"] or cfg["comparison_metric"] not in {"mae", "rmse"}:
            raise ValueError("核对汇总值需要指定真实值列、预测值列及 MAE 或 RMSE。")
        cfg["comparison_cell"] = cfg["comparison_cell"].upper()
        address = re.fullmatch(r"[A-Z]{1,3}([1-9][0-9]{0,5})", cfg["comparison_cell"])
        if not address or not 2 <= int(address[1]) <= qr.MAX_CELL_ROW:
            raise ValueError("请填写一个汇总数值单元格，例如 C2，行号为 2–100000。")
        if ref == row["id"]:
            raise ValueError("请选择另一份汇总表。")
        _, target, _ = qr.target(p, entry["question"], ref)
        comparison = target["evidence"]
        if not comparison or comparison["file"]["ext"] not in qr.TABLE_TYPES:
            raise ValueError("请先上传汇总表，支持 CSV、TSV 和 XLSX。")
        if cfg["comparison_sheet"] and comparison["file"]["ext"] != ".xlsx":
            raise ValueError("汇总工作表名称仅适用于 XLSX。")
    elif any(cfg[key] for key in ("comparison_sheet", "comparison_cell", "comparison_metric")):
        raise ValueError("请先选择要核对的汇总表。")

    spec = next(spec for spec in packet["delivery"]["results"] if spec["id"] == row["id"])
    report = table_check(entry, spec, qr.original(store, p, entry["file"]), cfg, custom=True)
    if comparison:
        compare(store, p, comparison, report)
    entry["audit"] = report


def apply(rows, entries):
    """Bind current audit status to the exact inputs, including both sides of a comparison."""
    by_ref = {row["id"]: row for row in rows}
    # Keep the latest user-configured check when a file is replaced within this handoff.
    custom = {entry["result_id"]: entry["audit"] for entry in entries
              if entry.get("audit", {}).get("custom")}
    for row in rows:
        evidence = row["evidence"]
        if not evidence or evidence["file"]["ext"] not in qr.TABLE_TYPES:
            continue
        report = custom.get(row["id"], evidence.get("audit"))
        if not report:
            continue
        comparison = report.get("comparison")
        stale = report["source"] != basis(evidence)
        if comparison:
            target = by_ref.get(comparison["ref"])
            linked = target["evidence"] if target else None
            stale = stale or not linked or comparison["evidence_id"] != linked["id"]
            if target and (stale or comparison["ok"] is not True):
                target.setdefault("related_audits", []).append(row["id"])
        if stale:
            report = {**report, "status": "stale", "sheet": "", "rows": 0, "metrics": {},
                      "comparison": None, "issues": [
                {"kind": "stale", "message": "明细或汇总文件已更新，请按新文件重跑验收。", "count": 1, "examples": []}
            ]}
        row["audit"] = report
    for row in rows:
        if row["status"] == "verified" and needs_review(row):
            row["status"] = "audit_review"


def needs_review(row):
    return bool(row.get("related_audits")) or row.get("audit", {}).get("status", "pass") != "pass"
