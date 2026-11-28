import copy,io,json,tempfile,threading,time,unittest,zipfile,http.client,shutil
from pathlib import Path
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from modeling_agent import intake,quality,knowledge,backup,exports,workflow as wf,connections
from modeling_agent.store import Store,Conflict
from modeling_agent.server import Handler
from modeling_agent.jobs import Jobs

class UpgradeChecks(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name);self.p=self.store.create('升级检查','training')
 def tearDown(self):self.tmp.cleanup()
 def upload(self,name,raw,kind='data'):return intake.upload(self.store,self.p,name,raw,kind)
 def archive(self,files):
  b=io.BytesIO()
  with zipfile.ZipFile(b,'w') as z:
   for name,raw in files.items():z.writestr(name,raw)
  return b.getvalue()
 def test_archive_batch_dedup_and_preview(self):
  b=self.archive({'nested/题目.txt':'预测模型与留出误差','input.csv':'beer,x,y\nb1,1,2\nb2,2,4\n'})
  self.assertEqual(self.upload('batch.zip',b,'problem')['added'],2)
  self.assertEqual(self.upload('same.zip',b)['added'],0)
  v=intake.preview(self.store,self.p,self.p['sources'][1]['id'],'数据')
  self.assertEqual(v['headers'],['beer','x','y']);self.assertEqual(v['rows'][1],['b2','2','4'])
 def test_archive_security_and_atomic_parse_failure(self):
  for name in ('../bad.txt','C:/bad.txt','/bad.txt'):
   with self.assertRaises(ValueError):self.upload('bad.zip',self.archive({name:'bad'}))
  with self.assertRaises(ValueError):self.upload('invalid.zip',self.archive({'good.txt':'hello','bad.json':'{oops'}))
  self.assertEqual(self.p['sources'],[])
 def test_pdf_docx_xlsx_actual_parsing(self):
  from docx import Document
  from openpyxl import Workbook
  from reportlab.pdfgen import canvas
  b=io.BytesIO();d=Document();d.add_paragraph('问题一：预测负荷。');d.save(b);self.upload('p.docx',b.getvalue(),'problem')
  self.assertIn('问题一',self.p['sources'][-1]['pages'][0]['text'])
  b=io.BytesIO();w=Workbook();w.active.append(['id','load']);w.active.append(['A',12]);w.save(b);self.upload('d.xlsx',b.getvalue())
  self.assertEqual(self.p['sources'][-1]['tables'][0]['rows_scanned'],1)
  b=io.BytesIO();c=canvas.Canvas(b);c.drawString(50,750,'Problem 1: Predict demand.');c.save();self.upload('p.pdf',b.getvalue(),'problem')
  self.assertIn('Predict demand',self.p['sources'][-1]['pages'][0]['text'])
 def test_contract_and_pairing_detect_expansion(self):
  self.upload('l.csv',b'beer,x\nb1,1\nb2,2\nb2,3\n,4\n');self.upload('r.csv',b'beer,y\nb2,8\nb2,9\nb3,6\n')
  l,r=self.p['sources'];quality.contract(self.p,{'source_id':l['id'],'sheet':'数据','fields':[{'name':'beer','role':'key','note':'精确配对，不作特征'}]})
  v=quality.join_audit(self.store,self.p,{'left_source':l['id'],'left_key':'beer','right_source':r['id'],'right_key':'beer'})
  self.assertEqual(v['inner_join_rows'],4);self.assertEqual(v['left']['missing'],1);self.assertFalse(v['one_to_one']);self.assertIn('精确配对',wf.prompt(self.p,'brief'))
 def test_knowledge_local_refs(self):
  self.upload('reference.txt','最优传输用于分布匹配，迁移必须检查约束。'.encode(),'reference')
  self.assertTrue(any(h['ref'].startswith('S-') for h in knowledge.search(self.p,'最优传输约束')))
  self.assertEqual(knowledge.search(self.p,''),[])
 def test_backup_roundtrip_hash_failure(self):
  self.upload('one.txt',b'hello','problem');content=exports.project_zip(self.p,self.store);p2=backup.restore(self.store,content)
  self.assertNotEqual(p2['id'],self.p['id']);self.assertEqual(self.store.blob(p2['id'],p2['sources'][0]['id']).read_bytes(),b'hello')
  with zipfile.ZipFile(io.BytesIO(content)) as z:broken=self.archive({n:b'changed' if n.startswith('sources/') else z.read(n) for n in z.namelist()})
  with self.assertRaisesRegex(ValueError,'校验'):backup.restore(self.store,broken)
  self.assertEqual(len(self.store.list()),2)
 def test_revision_conflict_and_blob_path_guard(self):
  old=copy.deepcopy(self.p);self.store.save(self.p)
  with self.assertRaises(Conflict):self.store.save(old)
  self.assertEqual(old['rev'],0)
  with self.assertRaises(ValueError):self.store.blob(self.p['id'],'../../outside')
 def test_checks_and_handoff(self):
  r=quality.checks(self.p);self.assertTrue(any(i['title']=='缺少当前已核验的实验结果' for i in r['items']))
  self.assertIn('团队交接',quality.handoff(self.p))
 def test_role_dispatch_no_secret_persistence(self):
  self.p['notes']='问题一：预测数值并验证误差。';self.store.save(self.p);jobs=Jobs(self.store);seen=[];original=wf.generate
  def generate(p,stage,cfg):seen.append(cfg.get('model'));return original(p,stage,{'protocol':'rules'})
  with patch('modeling_agent.workflow.generate',side_effect=generate):
   jobs.start(self.p['id'],{'kind':'stage','stage':'brief','rev':self.p['rev'],'provider':{'preset':'rules'},'role_providers':{'modeler':{'preset':'custom','url':'http://localhost:1234/v1','model':'role-model','key':'SECRET_TEST_VALUE'}}})
   for _ in range(200):
    current=jobs.list(self.p['id'])[0]
    if current['status'] in ('completed','failed'):break
    time.sleep(.01)
  self.assertEqual(current['status'],'completed');self.assertEqual(seen,['role-model'])
  self.assertNotIn('SECRET_TEST_VALUE',self.store.db.read_bytes().decode('latin1'))
 def test_env_loader_and_discovery_hide_key(self):
  env=Path(self.tmp.name)/'.env';env.write_text('DEEPSEEK_API_KEY=test-secret\nDEEPSEEK_MODEL=example\nUNRELATED_SECRET=ignored\n')
  with patch.dict('os.environ',{},clear=True),patch('modeling_agent.connections.local_candidate',side_effect=lambda k:{'preset':k,'status':'offline'}):
   connections.load_env(env);r=connections.discover();import os
   self.assertNotIn('UNRELATED_SECRET',os.environ);self.assertNotIn('test-secret',json.dumps(r));self.assertTrue(any(c.get('model')=='example' for c in r['candidates']))
 def test_http_binary_deep_routes_and_origins(self):
  class Quiet(Handler):
   def log_message(self,*args):pass
  s=ThreadingHTTPServer(('127.0.0.1',0),Quiet);s.store=self.store;s.jobs=Jobs(self.store);t=threading.Thread(target=s.serve_forever,daemon=True);t.start()
  def req(method,path,body=None,headers=None):
   c=http.client.HTTPConnection('127.0.0.1',s.server_port);c.request(method,path,body,headers or {});r=c.getresponse();b=r.read();code=r.status;c.close();return code,b
  try:
   self.assertEqual(req('GET','/paper')[0],200);self.assertEqual(req('GET','/api/projects',headers={'Host':'evil.example'})[0],403)
   path='/api/projects/'+self.p['id']+'/upload-file';h={'X-Modeling-Client':'local-app','X-File-Name':'data.csv','X-File-Kind':'data','X-Project-Rev':'0'}
   code,b=req('POST',path,b'x,y\n1,2\n',h);self.assertEqual(code,200);p=json.loads(b)['project']
   self.assertEqual(req('GET','/api/projects/'+p['id']+'/preview/'+p['sources'][0]['id'])[0],200)
   self.assertEqual(req('POST',path,b'x,y\n2,4\n',h)[0],409);h['Origin']='https://evil.example';self.assertEqual(req('POST',path,b'x,y\n2,4\n',h)[0],403)
  finally:s.shutdown();s.server_close();t.join()
 def test_word_export_preserves_text_evidence_and_stale_guard(self):
  from docx import Document
  self.p['notes']='问题一：预测并验证。'
  for stage in wf.STAGES:
   if stage=='model':
    wf.choose(self.p,self.p['artifacts']['routes']['data']['routes'][0]['id'],'测试','检查 Word 导出')
   wf.generate(self.p,stage,{'protocol':'rules'})
  original=self.p['artifacts']['draft']['data']['paragraphs'][0]['body']
  raw=exports.paper_docx(self.p,self.store);doc=Document(io.BytesIO(raw));text='\n'.join(p.text for p in doc.paragraphs)
  self.assertIn(original,text);self.assertIn('公式保留原始文本',text)
  wf.inputs_changed(self.p,'测试失效')
  with self.assertRaises(ValueError):exports.paper_docx(self.p,self.store)
 def test_real_optional_ocr(self):
  if not shutil.which('tesseract'):self.skipTest('Tesseract not installed')
  from PIL import Image,ImageDraw,ImageFont
  im=Image.new('RGB',(1200,200),'white');draw=ImageDraw.Draw(im);fonts=list(Path('/usr/share/fonts').rglob('DejaVuSans.ttf'))
  font=ImageFont.truetype(str(fonts[0]),42) if fonts else ImageFont.load_default()
  draw.text((30,50),'MODELING TEST 12345',fill='black',font=font);b=io.BytesIO();im.save(b,'PNG');self.upload('scan.png',b.getvalue(),'problem');s=self.p['sources'][-1]
  intake.ocr(self.store,self.p,s['id']);self.assertIn('12345',s['pages'][0]['text']);self.assertFalse(s['needs_ocr'])

if __name__=='__main__':unittest.main()
