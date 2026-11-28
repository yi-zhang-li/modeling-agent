"""Direct binary uploads, archive intake, previews and optional OCR."""
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile
import zipfile
from . import data_tools as dt, workflow as wf

MAX_FILE = 40 * 1024 * 1024
MAX_EXPANDED = 120 * 1024 * 1024
TYPES = {'.txt','.md','.pdf','.docx','.csv','.tsv','.xlsx','.json','.png','.jpg','.jpeg','.webp'}
KINDS = {'problem','data','reference'}


def clean_name(name):
    name = PurePosixPath(str(name).replace('\\','/')).name.strip()
    if not name or ":" in name or len(name) > 240 or any(ord(c)<32 for c in name):
        raise ValueError('文件名无效或过长。')
    return name


def members(name, content):
    ext = Path(name).suffix.lower()
    if not content or len(content)>MAX_FILE:
        raise ValueError('单文件或压缩包最大 40 MB，且不能为空。')
    if ext != '.zip':
        if ext not in TYPES: raise ValueError('不支持此格式；可上传 PDF、DOCX、TXT、MD、CSV、TSV、XLSX、JSON、图片或 ZIP。')
        return [(name,ext,content)]
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            infos = [i for i in z.infolist() if not i.is_dir()]
            if len(infos)>60 or sum(i.file_size for i in infos)>MAX_EXPANDED:
                raise ValueError('压缩包最多 60 个文件，展开总量不超过 120 MB。')
            result=[]
            for item in infos:
                path=PurePosixPath(item.filename.replace('\\','/'))
                if path.is_absolute() or '..' in path.parts or ':' in item.filename or (item.external_attr>>16)&0o170000==0o120000:
                    raise ValueError('压缩包包含不安全的路径或链接。')
                if item.flag_bits & 1: raise ValueError('不支持加密 ZIP。')
                if item.file_size>MAX_FILE: raise ValueError('压缩包内单文件超过 40 MB。')
                if any(p.startswith('.') or p=='__MACOSX' for p in path.parts): continue
                ext=path.suffix.lower()
                if ext not in TYPES: continue
                result.append((clean_name(path.name),ext,z.read(item)))
            if not result: raise ValueError('ZIP 内没有支持的题目、数据或参考文件。')
            return result
    except (zipfile.BadZipFile,RuntimeError,NotImplementedError):
        raise ValueError('无法读取 ZIP；请检查格式或直接上传其中的文件。') from None


def check_office(content):
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
            if len(infos) > 10000 or sum(item.file_size for item in infos) > MAX_EXPANDED:
                raise ValueError("Office 文件展开体积超出限制。")
    except zipfile.BadZipFile:
        raise ValueError("Office 文件损坏或格式不匹配。") from None


def ingest(name,ext,content):
    if ext in {'.png','.jpg','.jpeg','.webp'}:
        try:
            from PIL import Image
            with Image.open(io.BytesIO(content)) as im:
                im.verify()
        except ImportError:
            raise ValueError('图片上传需要安装 Pillow。') from None
        except Exception:
            raise ValueError('图片内容无效或过大。') from None
        obj=dt.metadata(name,ext,content,'S')
        obj.update(pages=[],tables=[],warnings=['图片已保存，可预览；请运行 OCR 或手动补充文字，尚未作为可读题面。'],needs_ocr=True)
        return obj
    if ext=='.json':
        try: value=json.loads(dt.decode(content))
        except ValueError: raise ValueError('JSON 格式错误。') from None
        obj=dt.metadata(name,ext,content,'S')
        obj.update(pages=[{'page':1,'text':json.dumps(value,ensure_ascii=False,indent=2)[:48000]}],tables=[],warnings=[])
        if len(content)>48000: obj['warnings'].append('JSON 仅保留前 48,000 字供模型读取。')
        return obj
    # Guard compressed Office documents before the parser sees them.
    if ext in {'.docx','.xlsx'}:
        check_office(content)
    return dt.ingest(name,ext,content)


def upload(store,p,name,content,kind):
    if kind not in KINDS: raise ValueError('请选择题目、数据或参考资料。')
    parsed=[]; skipped=[]; hashes={s['sha256'] for s in p['sources']}
    # Parse the full batch before mutating the project.
    for fname,ext,raw in members(clean_name(name),content):
        sha=hashlib.sha256(raw).hexdigest()
        if sha in hashes:
            skipped.append(fname); continue
        item=ingest(fname,ext,raw)
        item['kind']=('data' if ext in {'.csv','.tsv','.xlsx'} else kind)
        parsed.append((item,raw));hashes.add(sha)
    for item,raw in parsed:
        store.write_blob(p['id'],item['id'],raw)
        p['sources'].append(item)
    if parsed: wf.inputs_changed(p,'题目、数据或参考资料已更新。')
    store.save(p)
    return {'added':len(parsed),'duplicates':skipped}


def preview(store,p,sid,sheet=None):
    source=next((s for s in p['sources'] if s['id']==sid),None)
    if not source: raise ValueError('找不到文件。')
    out={'id':sid,'name':source['name'],'pages':source['pages'],'tables':source['tables'],'warnings':source['warnings']}
    if source['ext'] in {'.csv','.tsv','.xlsx'}:
        it=dt.table_rows(store.blob(p['id'],sid).read_bytes(),source['ext'],sheet)
        try:
            title,rows=next(it)
            out['sheet']=title
            out['headers']=[dt.cell_text(c) for c in next(rows,())][:80]
            data=[]
            for i,row in enumerate(rows):
                if i>=15: break
                data.append([dt.cell_text(c)[:400] for c in row][:80])
            out['rows']=data
        finally: it.close()
    return out


def ocr(store,p,sid):
    source=next((s for s in p['sources'] if s['id']==sid),None)
    if not source or source['ext'] not in {'.pdf','.png','.jpg','.jpeg','.webp'}:
        raise ValueError('OCR 适用于 PDF 或图片。')
    binary=shutil.which('tesseract')
    if not binary: raise ValueError('尚未安装 Tesseract OCR。可先上传后手动补充识别文字，或安装 OCR 后重试。')
    try:
        langs=subprocess.run([binary,'--list-langs'],capture_output=True,text=True,timeout=8).stdout
        language='chi_sim+eng' if 'chi_sim' in langs else 'eng'
        pages=[]
        with tempfile.TemporaryDirectory() as tmp:
            images=[]
            raw=store.blob(p['id'],sid).read_bytes()
            if source['ext']=='.pdf':
                try: import fitz
                except ImportError: raise ValueError('PDF OCR 需要安装 PyMuPDF（requirements-ocr.txt）。') from None
                with fitz.open(stream=raw,filetype='pdf') as doc:
                    if len(doc)>20: raise ValueError('单次 OCR 最多 20 页，请先拆分 PDF。')
                    for index,page in enumerate(doc):
                        dest=Path(tmp)/f'page{index}.png'
                        page.get_pixmap(matrix=fitz.Matrix(1.5,1.5)).save(dest)
                        images.append(dest)
            else:
                dest=Path(tmp)/('image'+source['ext']);dest.write_bytes(raw);images.append(dest)
            for i,image in enumerate(images,1):
                res=subprocess.run([binary,str(image),'stdout','-l',language],capture_output=True,timeout=40)
                if res.returncode: raise ValueError('OCR 执行失败，请检查语言包和图片格式。')
                pages.append({'page':i,'text':res.stdout.decode('utf-8',errors='replace')[:5500]})
        if not any(a['text'].strip() for a in pages): raise ValueError('未识别出可读文字。可使用手动补充文字。')
        source.update(pages=pages,needs_ocr=False)
        source['warnings']=['OCR 自动识别，请人工核对数字、公式、表格和题问。'+('当前仅有英文语言包。' if language=='eng' else '')]
        wf.inputs_changed(p,'OCR 题面已更新。')
        store.save(p)
    except subprocess.TimeoutExpired: raise ValueError('OCR 超时，请降低图片尺寸或拆分页数。') from None
