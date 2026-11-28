"""Explicit discovery of supported local services and known environment keys."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from urllib.request import Request,build_opener,ProxyHandler
from . import providers


def load_env(path):
    """Only load known app/provider keys from the user's app .env file."""
    path=Path(path)
    if not path.is_file(): return
    allowed={v[3] for v in providers.PRESETS.values() if v[3]}
    allowed|={k.upper()+'_MODEL' for k in providers.PRESETS}
    allowed|={'MODELING_AGENT_BASE_URL','MODELING_AGENT_MODEL','OPENAI_BASE_URL','ANTHROPIC_BASE_URL'}
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        if not line.strip() or line.lstrip().startswith('#') or '=' not in line: continue
        key,value=line.split('=',1);key=key.strip();value=value.strip().strip('"').strip("'")
        if key in allowed and value: os.environ.setdefault(key,value)


def local_candidate(preset):
    label,protocol,base,env=providers.PRESETS[preset]
    endpoint=base+('/api/tags' if preset=='ollama' else '/models')
    try:
        with build_opener(ProxyHandler({})).open(Request(endpoint),timeout=2) as r:
            value=json.loads(r.read(2_000_000))
        rows=value.get('models' if preset=='ollama' else 'data',[])
        models=[str(x.get('name') or x.get('id')) for x in rows if isinstance(x,dict) and (x.get('name') or x.get('id'))]
        return {'preset':preset,'label':label,'protocol':protocol,'url':base,'models':models[:100],
                'model':models[0] if models else '', 'status':'available' if models else 'no_models',
                'message':'发现可用模型。' if models else '服务已启动，但没有已下载或已加载模型。'}
    except Exception:
        return {'preset':preset,'label':label,'status':'offline','models':[],'message':'未检测到运行中的本机服务。'}


def discover():
    with ThreadPoolExecutor(max_workers=2) as pool:
        items=list(pool.map(local_candidate,['ollama','lmstudio']))
    seen=set()
    for preset,(label,protocol,base,env) in providers.PRESETS.items():
        if not env or env in seen or not os.environ.get(env): continue
        seen.add(env)
        if preset=='custom': base=os.environ.get('MODELING_AGENT_BASE_URL','')
        if preset=='openai': base=os.environ.get('OPENAI_BASE_URL') or base
        if preset=='anthropic': base=os.environ.get('ANTHROPIC_BASE_URL') or base
        model=os.environ.get(preset.upper()+'_MODEL','') or (os.environ.get('MODELING_AGENT_MODEL','') if preset=='custom' else '')
        items.append({'preset':preset,'label':label,'protocol':protocol,'url':base,'model':model,'models':[],
                      'status':'configured','message':'发现环境变量中的密钥；尚未验证接口。','env':env})
    return {'candidates':items,'note':'只探测本机 Ollama/LM Studio 与当前进程的已知 API 环境变量，不读取浏览器登录信息。'}
