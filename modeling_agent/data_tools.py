"""Local document intake, table profiling and a reproducible regression baseline."""
import base64
import binascii
import csv
import hashlib
import io
import math
import random
import statistics
from pathlib import PurePosixPath
from uuid import uuid4

ROW_LIMIT = 30_000


def identifier(prefix):
    return prefix + "-" + uuid4().hex[:12]


def read_upload(body, allowed):
    name = PurePosixPath(str(body.get("name", "")).replace(chr(92), "/")).name
    extension = PurePosixPath(name).suffix.lower()
    if not name or extension not in allowed:
        raise ValueError("文件类型不受支持。可用类型为 " + "、".join(sorted(allowed)))
    try:
        content = base64.b64decode(body.get("data", ""), validate=True)
    except (TypeError, binascii.Error, ValueError):
        raise ValueError("上传内容无法解码。") from None
    if not content or len(content) > 12 * 1024 * 1024:
        raise ValueError("文件大小应在 1 字节到 12 MB 之间。")
    return name, extension, content


def metadata(name, extension, content, prefix):
    return {"id": identifier(prefix), "name": name, "ext": extension,
            "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}


def decode(data):
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise ValueError("文本编码无法识别。请另存为 UTF-8。")


def table_rows(data, extension, sheet=None):
    if extension in (".csv", ".tsv"):
        sample = decode(data)
        delimiter = "\t" if extension == ".tsv" else ","
        if extension == ".csv":
            try:
                delimiter = csv.Sniffer().sniff(sample[:4096], delimiters=",;\t").delimiter
            except csv.Error:
                pass
        yield "数据", csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter)
        return
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise ValueError("读取 XLSX 需要安装 requirements.txt 里的 openpyxl。") from None
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise ValueError("无法读取此 XLSX。请确认文件可正常打开。") from None
    try:
        if sheet and sheet not in book.sheetnames:
            raise ValueError("指定工作表不存在。")
        for tab in [book[sheet]] if sheet else book.worksheets:
            yield tab.title, tab.iter_rows(values_only=True)
    finally:
        book.close()


def cell_text(value):
    return "" if value is None else str(value).strip()


def num(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def profile(rows, title):
    headers = [cell_text(c) for c in next(rows, ())]
    inspected_headers = headers[:80]
    stats = [{"name": c, "missing": 0, "numeric": 0, "unique": set()} for c in inspected_headers]
    count = mismatched = 0
    truncated = False
    for row in rows:
        if not any(cell_text(c) for c in row):
            continue
        if count == ROW_LIMIT:
            truncated = True
            break
        count += 1
        mismatched += len(row) != len(headers)
        for i, item in enumerate(stats):
            val = cell_text(row[i]) if i < len(row) else ""
            item["missing"] += not val
            item["numeric"] += num(val) is not None
            if val:
                item["unique"].add(val)
    for item in stats:
        item["unique"] = len(item["unique"])
    return {"sheet": title, "rows_scanned": count, "total_columns": len(headers), "truncated": truncated,
            "irregular_rows": mismatched, "columns": stats,
            "duplicate_headers": sorted({x for x in headers if x and headers.count(x) > 1}),
            "empty_headers": headers.count("")}


def ingest(name, extension, content):
    obj = metadata(name, extension, content, "S")
    obj.update({"pages": [], "tables": [], "warnings": []})
    if extension in (".csv", ".tsv", ".xlsx"):
        try:
            for i, (title, rows) in enumerate(table_rows(content, extension), 1):
                if i > 20:
                    obj["warnings"].append("只分析前 20 个工作表。")
                    break
                item = profile(rows, title)
                obj["tables"].append(item)
        except csv.Error:
            raise ValueError("CSV/TSV 格式无法读取。") from None
    elif extension == ".docx":
        try:
            from docx import Document
            document = Document(io.BytesIO(content))
            parts = [p.text for p in document.paragraphs if p.text.strip()]
            parts += [" | ".join(c.text for c in r.cells) for t in document.tables for r in t.rows]
            text = "\n".join(parts)
            obj["pages"].append({"page": 1, "text": text[:48000]})
            if len(text) > 48000:
                obj["warnings"].append("DOCX 只提取前 48,000 字；页码定位不代表 Word 分页。")
        except ImportError:
            raise ValueError("读取 DOCX 需要安装 python-docx。") from None
        except Exception:
            raise ValueError("DOCX 无法读取，请确认文件有效或粘贴题目文字。") from None
    elif extension == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise ValueError("读取 PDF 需要安装 requirements.txt 里的 pypdf。") from None
        try:
            document = PdfReader(io.BytesIO(content))
            for i, page in enumerate(document.pages, 1):
                if i > 40:
                    obj["warnings"].append("只提取前 40 页。")
                    break
                text = (page.extract_text() or "").strip()
                if not text:
                    obj["warnings"].append(f"第 {i} 页无可提取文字，可在项目备注补充。")
                if len(text) > 5500:
                    obj["warnings"].append(f"第 {i} 页仅保留前 5,500 字供模型阅读。")
                obj["pages"].append({"page": i, "text": text[:5500]})
        except Exception:
            raise ValueError("PDF 文字无法提取。可把题目复制到项目备注。") from None
    else:
        text = decode(content)
        if len(text) > 48_000:
            obj["warnings"].append("文字文件只提取前 48,000 字。")
        obj["pages"].append({"page": 1, "text": text[:48_000]})
    return obj


def linear_baseline(data, extension, sheet, feature, target, split):
    if extension not in (".csv", ".tsv", ".xlsx"):
        raise ValueError("回归实验需要 CSV、TSV 或 XLSX。")
    if not feature or not target or feature == target:
        raise ValueError("请填写两个不同的列名。")
    if split not in ("ordered", "random"):
        raise ValueError("请选择留出方式。")
    tables = table_rows(data, extension, sheet or None)
    try:
        actual_sheet, rows = next(tables)
        headers = [cell_text(c) for c in next(rows, ())]
        if headers.count(feature) != 1 or headers.count(target) != 1:
            raise ValueError("指定的特征列和目标列应各出现一次。")
        xi, yi = headers.index(feature), headers.index(target)
        valid, excluded = [], 0
        for n, row in enumerate(rows, 2):
            if n > ROW_LIMIT + 1:
                raise ValueError("回归实验支持最多 30,000 行。请先选出适用的分析数据。")
            if not any(cell_text(c) for c in row):
                continue
            x = num(row[xi]) if xi < len(row) else None
            y = num(row[yi]) if yi < len(row) else None
            if x is None or y is None:
                excluded += 1
            else:
                valid.append((n, x, y))
    except StopIteration:
        raise ValueError("表内没有数据。") from None
    finally:
        tables.close()
    if len(valid) < 10:
        raise ValueError("至少需要 10 行特征和目标均为有效数字的数据。")
    if split == "random":
        random.Random(42).shuffle(valid)
    cut = max(2, int(len(valid) * 0.8))
    train, test = valid[:cut], valid[cut:]
    try:
        xmean = statistics.mean(r[1] for r in train)
        ymean = statistics.mean(r[2] for r in train)
        dx = [r[1] - xmean for r in train]
        dy = [r[2] - ymean for r in train]
        variation = math.fsum(v * v for v in dx)
        if variation <= 0:
            raise ValueError("训练集特征列为常数，无法拟合单变量线性回归。")
        slope = math.fsum(a * b for a, b in zip(dx, dy)) / variation
        prediction = [(n, y, ymean, ymean + slope * (x - xmean)) for n, x, y in test]
        if not all(math.isfinite(y) for row in prediction for y in row[1:]) or not math.isfinite(slope):
            raise OverflowError
        metrics = []
        for i, model in ((2, "训练均值"), (3, "单变量线性回归")):
            errors = [r[i] - r[1] for r in prediction]
            metrics.append({"model": model, "MAE": statistics.mean(abs(x) for x in errors),
                            "RMSE": math.sqrt(statistics.mean(x * x for x in errors))})
        if not all(math.isfinite(v[k]) for v in metrics for k in ("MAE", "RMSE")):
            raise OverflowError
    except (ArithmeticError, OverflowError):
        raise ValueError("数值范围超出基线计算能力。请先检查量纲和异常值。") from None
    return {"sheet": actual_sheet, "feature": feature, "target": target, "split": split,
            "seed": 42 if split == "random" else None, "train": len(train), "test": len(test),
            "excluded": excluded, "slope": slope, "metrics": metrics}, prediction


def prediction_csv(prediction):
    result = io.StringIO()
    writer = csv.writer(result)
    writer.writerow(["source_row", "observed", "train_mean", "linear_prediction"])
    writer.writerows(prediction)
    return result.getvalue().encode("utf-8-sig")


def prediction_svg(prediction):
    points = [(r[1], r[3]) for r in prediction]
    lo = min(min(p) for p in points)
    hi = max(max(p) for p in points)
    scale = max(abs(lo), abs(hi), 1)
    left, right = lo / scale, hi / scale
    span = right - left or 1
    circles = "".join(f'<circle cx="{66 + 366 * ((x / scale - left) / span):.2f}" '
                      f'cy="{416 - 366 * ((y / scale - left) / span):.2f}" r="3.2"/>'
                      for x, y in points[::max(1, (len(points)+1199)//1200)])
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 500 480" role="img" '
            f'aria-label="Observed versus predicted on holdout data">'
            f'<rect width="500" height="480" fill="#f8fafc"/><g font-family="sans-serif" fill="#162535">'
            f'<text x="66" y="27" font-size="16">Holdout | Observed vs predicted</text>'
            f'<text x="180" y="455" font-size="13">Observed</text>'
            f'<text transform="translate(22 285) rotate(-90)" font-size="13">Predicted</text>'
            f'<text x="66" y="434" font-size="11">{lo:.3g}</text>'
            f'<text x="404" y="434" font-size="11">{hi:.3g}</text></g>'
            f'<path d="M66 50 V416 H432" fill="none" stroke="#64748b"/>'
            f'<path d="M66 416 L432 50" fill="none" stroke="#64748b" stroke-dasharray="6 5"/>'
            f'<g fill="#087f70" fill-opacity=".55">{circles}</g></svg>').encode()
