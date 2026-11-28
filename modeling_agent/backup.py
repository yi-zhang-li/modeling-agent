"""Restore a project export as a new project, validating every referenced blob."""
import hashlib
import io
import json
import re
import zipfile
from pathlib import PurePosixPath
from .question_results import archive_path
from .store import now
from .intake import MAX_EXPANDED, MAX_FILE


def restore(store,raw):
    if len(raw)>MAX_FILE: raise ValueError('备份包最大 40 MB。')
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            infos=z.infolist()
            if len(infos)>2000 or sum(i.file_size for i in infos)>MAX_EXPANDED: raise ValueError('备份展开体积或文件数超过限制。')
            names=[i.filename for i in infos]
            if len(names)!=len(set(names)):raise ValueError('备份包含重复文件路径。')
            for i in infos:
                path=PurePosixPath(i.filename.replace('\\','/'))
                if path.is_absolute() or '..' in path.parts or ':' in i.filename or i.flag_bits&1:
                    raise ValueError('备份含无效路径或加密内容。')
            p=json.loads(z.read('project.json'))
            if not isinstance(p,dict) or p.get('mode') not in ('training','contest'):raise ValueError('备份项目结构无效。')
            for key in ('sources','history','selection_history','evidence','logs'):
                if not isinstance(p.get(key),list):raise ValueError('备份缺少列表：'+key)
            if not isinstance(p.get('artifacts'),dict) or not isinstance(p.get('notes'),str):raise ValueError('备份项目结构无效。')
            files=[];ids=set()
            for s in p['sources']:
                files.append((s,'sources/'+s['id']+'_'+s['name']))
                if not all(isinstance(s.get(k),list) for k in ('pages','tables','warnings')):raise ValueError('备份材料结构无效。')
            for e in p['evidence']:
                for f in e['files']:files.append((f,'evidence/'+e['id']+'/'+f['name']))
            returned = p.get("question_results", [])
            if not isinstance(returned, list):
                raise ValueError("逐问结果记录结构无效。")
            result_ids = set()
            for entry in returned:
                q, ref, eid = entry["question"], entry["result_id"], entry["id"]
                if (not re.fullmatch(r"[A-Z][0-9]{1,3}", q)
                    or not re.fullmatch(re.escape(q) + r"-[RV][1-9][0-9]?", ref)
                    or not re.fullmatch(r"E-[a-f0-9]{12}", eid) or eid in result_ids
                    or not isinstance(entry["reviews"], list)):
                    raise ValueError("逐问结果编号或核验记录无效。")
                result_ids.add(eid)
                files.append((entry["file"], archive_path(entry)))
            blobs=[]
            for f,arc in files:
                if not re.fullmatch(r'[SF]-[a-f0-9]{12}',f['id']) or f['id'] in ids:raise ValueError('备份文件标识无效或重复。')
                ids.add(f['id']);content=z.read(arc)
                if hashlib.sha256(content).hexdigest()!=f['sha256'] or len(content)!=f['bytes']:raise ValueError('备份文件校验不一致：'+f['name'])
                blobs.append((f['id'],content))
    except (zipfile.BadZipFile,KeyError,TypeError,UnicodeDecodeError,json.JSONDecodeError):
        raise ValueError('备份无效、缺少文件或不是本工作台的导出包。') from None
    fresh=store.create(str(p.get('name','项目'))[:105]+' · 恢复',p['mode'])
    p.update(id=fresh['id'],rev=0,name=fresh['name'],created=fresh['created'],updated=now())
    for fid,content in blobs:store.write_blob(p['id'],fid,content)
    return store.save(p)
