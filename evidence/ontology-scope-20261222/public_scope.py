#!/usr/bin/env python3
"""Replay three public source families through a pinned CLI and source verifier.
Inputs from Git's object store, not the working copy; no model, network or persistent writes to the repo.
Optional --candidate-build runs a separately reviewed CLI in the temporary workspace against identical official inputs.
JSON records observed states, including failed expectations, and never guesses a score for Nexent.
"""
import argparse, hashlib, importlib.util, json, subprocess, sys, tempfile
from pathlib import Path
BASE='6a7d71ba9582a39dced69cc6ab783000fe41c94b'
DATA='ict-corpus-manufacturing-real/'
TGT1='中华人民共和国慈善法'
TGT2='邮件快件安全检查管理办法'
TGT3=('中国保监会关于印发〈个人税收优惠型健康保险业务管理暂行办法〉的通知','中国保监会关于印发个人税收优惠型健康保险产品指引框架和示范条款的通知','中国保监会办公厅关于开展个人税收优惠型健康保险业务有关事项的通知')
SPEC={
 '45225ebce448d872-0000':{
 'source':'https://www.cac.gov.cn/2026-04/30/c_1779276538655621.htm',
 'quotes':['为贯彻落实《中华人民共和国慈善法》有关规定','对《公开募捐平台服务管理办法》（民发〔2016〕157号）进行了修订'],
 'targets':[('cites',TGT1,True),('amends',TGT1,False)]},
 '1ff62d15acb6f637-0003':{
 'source':'https://xxgk.mot.gov.cn/jigou/zhghs/202406/t20240607_4142138.html',
 'quotes':['推动出台《邮件快件安全检查管理办法》等部门规章，修订《邮件快件智能X射线安全检查设备技术要求》'],
 'targets':[('amends',TGT2,False)]},
 '2f31afdc5acb1c4e-0003':{
 'source':None,'quotes':['（保监厅发〔2016〕1号）同时废止'],
 'targets':[('repeals',t,True) for t in TGT3]},
}
def main():
 ap=argparse.ArgumentParser(); ap.add_argument('--repo',required=True);ap.add_argument('--receipt',required=True);ap.add_argument('--candidate-build');args=ap.parse_args()
 def read(path): return subprocess.check_output(['git','-C',args.repo,'show',BASE+':'+path])
 def h(data): return hashlib.sha256(data).hexdigest()
 paths=['ontology/build.py','ontology/schema.json','ontology/terms.manufacturing.zh.json',DATA+'docs.jsonl',DATA+'chunks.jsonl',DATA+'source_view.py','tools/corpus-clean.py']; digests={}; anchors={}; findings=[]
 with tempfile.TemporaryDirectory() as td:
  root=Path(td)
  for p in paths:
   blob=read(p);digests[p]=h(blob);dest=root/p;dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(blob)
  cli=root/'ontology/build.py'
  if args.candidate_build:cli.write_bytes(Path(args.candidate_build).read_bytes())
  mod_spec=importlib.util.spec_from_file_location('ict_gov_archives',root/DATA/'source_view.py');sv=importlib.util.module_from_spec(mod_spec);mod_spec.loader.exec_module(sv)
  docs=sv.make_index(sv.rows(root/DATA/'docs.jsonl')); chunks={r['chunk_id']:r for r in sv.rows(root/DATA/'chunks.jsonl')}
  o=root/'out.jsonl';subprocess.run([sys.executable,'-I','-B',str(cli),'--src',str(root/DATA/'chunks.jsonl'),'--terms',str(root/'ontology/terms.manufacturing.zh.json'),'--out',str(o),'--workers','1'],cwd=root,check=True,capture_output=True)
  strict=[x for x in map(json.loads,o.read_bytes().splitlines()) if x['confidence']=='high' and x['tier']=='strict' and x['review_status']=='auto']
  for cid,s in SPEC.items():
   c=chunks[cid]; anchors[cid]=[{'quote':q,'resolution':sv.resolve(c,docs,q)} for q in s['quotes']]
   for pred,target,exp in s['targets']:
    observed=any(x['provenance']['chunk_id']==cid and x['subject']==c['title'] and x['predicate']==pred and x['object']==target for x in strict)
    findings.append(dict(chunk_id=cid,predicate=pred,target=target,expected_auto=exp,observed_auto=observed,matched=(exp==observed)))
  summary={'base_git':BASE,'inputs_sha256':digests,'cli_under_test_sha256':h(cli.read_bytes()),'candidate_overridden':bool(args.candidate_build),
           'labels':'public development controls selected after observing frozen output, not independent blind scoring; no generated answer or model calls',
           'archive_checks':anchors,'official_cross_checked':{k:x['source'] for k,x in SPEC.items() if x['source']},
           'results':findings,'pass':sum(x['matched'] for x in findings),'checks':len(findings)}
  Path(args.receipt).write_text(json.dumps(summary,ensure_ascii=False,sort_keys=True,indent=2)+'\n',encoding='utf-8')
  print(json.dumps({'pass':summary['pass'],'checks':len(findings),'cases':findings,'archive_checks':{k:[x['resolution'].get('quote_status',x['resolution']['status']) for x in v] for k,v in anchors.items()}},ensure_ascii=False))
if __name__=='__main__':main()
