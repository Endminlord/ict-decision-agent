#!/usr/bin/env python3
"""Public offline test of policy ontology scope. Makes no remote calls.
Usage: python3 -B audit_scope.py --repo /path/to/ictrepo --receipt result.json
Reads the specified Git object, writes only to a temporary sandbox and designated receipt.
"""
import argparse, collections, hashlib, json, re, subprocess, sys, tempfile
from pathlib import Path
SHA = '6a7d71ba9582a39dced69cc6ab783000fe41c94b'
SCHEMA = 'ontology/schema.json'
CLI = 'ontology/build.py'
TERMS = ('governance','manufacturing')
CHUNKS = 'ict-corpus-manufacturing-real/chunks.jsonl'
A, B, OTHER = '示例设备运行细则','示例设备检测细则','示例过渡调整规则'
VERBS = {'cites':'依据', 'amends':'修订', 'repeals':'废止'}
def sha(b): return hashlib.sha256(b).hexdigest()
def label(p, verb):
    tail = '制订' if p == 'cites' else ''
    return [
      ('affirm', f'本文件{verb}《{A}》{tail}。', {A:True}),
      ('negate', f'本文件明确不{verb}《{A}》{tail}。', {A:False}),
      ('mixed_ab', f'本文件{verb}《{A}》{tail}，但不{verb}《{B}》{tail}。', {A:True,B:False}),
      ('mixed_ba', f'本文件不{verb}《{B}》{tail}，而{verb}《{A}》{tail}。', {B:False,A:True}),
      ('report', f'本文件仅记录下述历史事实。《{OTHER}》{verb}《{A}》{tail}。', {A:False})]
def main():
    ap=argparse.ArgumentParser();ap.add_argument('--repo',required=True);ap.add_argument('--receipt',required=True)
    args=ap.parse_args()
    def git(p): return subprocess.check_output(['git','-C',args.repo,'show',SHA+':'+p])
    with tempfile.TemporaryDirectory() as td:
      tmp=Path(td)
      files=[CLI,SCHEMA,CHUNKS]+['ontology/terms.'+t+'.zh.json' for t in TERMS]
      hashes={}
      for f in files:
        data=git(f); path=tmp/f; path.parent.mkdir(exist_ok=True,parents=True); path.write_bytes(data); hashes[f]=sha(data)
      fixtures=[];check={}
      for j,(p,v) in enumerate(VERBS.items()):
        for i,(kind,t,labels) in enumerate(label(p,v)):
          key=f'synthetic-{j}-{i}';subject='工程测试材料'+key
          fixtures.append(dict(doc_id=key,chunk_id=key+'-0000',char_offset=0,text=t,title=subject,date='',source=''))
          check[subject]=dict(case=kind, predicate=p, targets=labels, text=t)
      (tmp/'synthetic.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in fixtures),encoding='utf-8')
      def cli(term,src):
        out=tmp/'out.jsonl'
        cmd=[sys.executable,'-I','-B',str(tmp/CLI),'--terms',str(tmp/('ontology/terms.'+term+'.zh.json')),
             '--src',str(src),'--out',str(out),'--workers','1']
        x=subprocess.run(cmd,cwd=tmp,capture_output=True)
        if x.returncode:raise RuntimeError((x.stdout+x.stderr)[-1000:].decode('utf-8','replace'))
        return [json.loads(l) for l in out.read_text(encoding='utf-8').splitlines() if l]
      arms={}
      for term in TERMS:
        triples=cli(term,tmp/'synthetic.jsonl')
        auto={(x['subject'],x['predicate'],x['object']) for x in triples if x['tier']=='strict' and x['review_status']=='auto' and x['confidence']=='high'}
        probes=[];stats=collections.Counter()
        for subj,r in check.items():
          for target,expected in r['targets'].items():
            actual=(subj,r['predicate'],target) in auto
            stats['tp' if expected and actual else 'fn' if expected else 'fp' if actual else 'tn']+=1
            probes.append({'fixture':subj,'case':r['case'],'predicate':r['predicate'],'target':target,'expected_positive':expected,'actual_strict_high_auto':actual})
        real=cli(term,tmp/CHUNKS); terms=json.loads((tmp/('ontology/terms.'+term+'.zh.json')).read_bytes()); by_kind=collections.Counter(); num_neg_hits=0
        relevant={'repeals':terms['repeal_verbs'],'amends':terms['amend_verbs'],'cites':terms['cite_verbs']}
        for row in real:
            if row['predicate'] not in relevant or row['tier']!='strict' or row['review_status']!='auto': continue
            by_kind[row['predicate']]+=1
            # Narrow lexical screen: negation immediately preceding a dictionary verb and quoted target.
            # It is only a screen: a zero cannot establish corpus prevalence or the absence of scope errors.
            words=sorted(relevant[row['predicate']],key=len,reverse=True)
            if re.search('(?:明确不|并未|并不|未曾|不得|无需|不予|暂不|尚未|没有|不|未)(?:'+
                 '|'.join(map(re.escape,words))+')《'+re.escape(row['object'])+'》',row['provenance'].get('evidence','')):num_neg_hits+=1
        arms[term]={'synthetic_checks':probes,'synthetic_confusion':dict(stats),'public_corpus':{'strict_output_all':len(real),'strict_auto_by_tested_relation':by_kind,'adjacent_negation_target_screen_hits':num_neg_hits}}
      result={'git':SHA,'python':sys.version.split()[0],'object_sha256':hashes,'fixture_count':len(fixtures),'fixture_utf8_sha256':sha((tmp/'synthetic.jsonl').read_bytes()),
              'scope':'closed benchmark of 15 authored diagnostic examples, 21 target assertions per domain dictionary; not independent holdout or prevalence; frozen real corpus totals and one narrow lexical screen separately reported','fixtures':check,'arms':arms}
      Path(args.receipt).write_text(json.dumps(result,ensure_ascii=False,indent=2,sort_keys=True)+'\n',encoding='utf-8')
      print(json.dumps({k:(v['synthetic_confusion'],v['public_corpus']) for k,v in arms.items()},ensure_ascii=False))
if __name__=='__main__':main()
