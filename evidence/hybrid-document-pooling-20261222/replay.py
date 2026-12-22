#!/usr/bin/env python3
"""Controlled document-pooling probes; real public chunk IDs, injected candidate scores."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import os
import runpy
import subprocess
import tempfile
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
BASE="4c9d1946849f3be6c4380b229afb73a9d3916a39"
def run():
    raw=subprocess.check_output(['git','-C',str(ROOT),'show',BASE+':ict-corpus-manufacturing-real/chunks.jsonl'])
    code=subprocess.check_output(['git','-C',str(ROOT),'show',BASE+':tools/cross-doc-demo.py'])
    groups=defaultdict(list)
    for row in raw.splitlines():
        c=json.loads(row)
        groups[c['doc_id']].append(c)
    a,b,c=sorted(groups, key=lambda key:(-len(groups[key]),key))[:3]
    def hit(doc,index,score):
        ch=groups[doc][index]
        return {"_id":ch["chunk_id"],"_score":score,"_source":{"path_or_url":doc+".txt",
                "content":ch["text"],"title":ch["title"]}}
    # Scores are controlled, ordered backend-like lists; no real model output.
    dense=[hit(a,0,.95),hit(b,0,.86),hit(c,0,.60),hit(a,1,.40)]
    lex=[hit(b,0,10),hit(a,0,9),hit(c,0,6),hit(b,1,2)]
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{"HOME":tmp,"ES_API_KEY":""}):
        script=Path(tmp)/'cross-doc-demo.py'
        script.write_bytes(code)
        core=runpy.run_path(str(script))
    func=core['hybrid_search'];z=core['_zn']
    def doc(h):return h['_source']['path_or_url']
    def compact(result):
        return [{"doc":doc(h), "chunk":h["_id"], "dense_score":h["_score"],"fused":h["_fused"]} for h in result]
    def replay(d,l):
        with patch.dict(func.__globals__,{"embed":lambda q:[0.0],"knn":lambda *args:d,
                                "http_post_json":lambda *args,**kwargs:{"hits":{"hits":l}}}):
            got=func("controlled probe","fixture",k=3)
        # A first/best-per-document reference, retaining the same normalization,
        # weights, ranking and selected-hit rule. It is not a quality gold standard.
        dz={};lz={}
        for h,s in zip(d,z([x['_score'] for x in d])):
            dz.setdefault(doc(h),s)
        for h,s in zip(l,z([x['_score'] for x in l])):
            lz.setdefault(doc(h),s)
        fused={k:.6*v+.4*lz.get(k,-3.) for k,v in dz.items()}
        for k,v in lz.items():fused.setdefault(k,.6*-3.+.4*v)
        return {"baseline":compact(got),"first_per_doc_reference":[{"doc":k,"fused":v}
                for k,v in sorted(fused.items(),key=lambda kv:-kv[1])]}
    results={"dense_duplicates":replay(dense,[]),"lex_duplicates":replay([],lex),
             "both_duplicates":replay(dense,lex),"unique_control":replay(dense[:3],lex[:3])}
    assert results['dense_duplicates']['baseline'][0]['doc'] != a+'.txt'
    assert results['dense_duplicates']['first_per_doc_reference'][0]['doc']==a+'.txt'
    assert [r['doc'] for r in results['unique_control']['baseline']]==[r['doc'] for r in results['unique_control']['first_per_doc_reference']]
    return {"base":BASE,
            "core_sha256":hashlib.sha256(code).hexdigest(),
            "corpus_sha256":hashlib.sha256(raw).hexdigest(),"documents":len(groups),"chunks":sum(map(len,groups.values())),
            "multi_chunk_documents":sum(len(x)>1 for x in groups.values()),
            "chunks_in_multi_chunk_docs":sum(len(x) for x in groups.values() if len(x)>1),
            "max_chunks_per_doc":max(map(len,groups.values())),
            "scope":"Actual hybrid_search, real archive IDs and text, injected descending scores; no online ES, model or semantic relevance labels. Alternative score pooling is diagnostic only.",
            "results":results}
if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('--output',type=Path);a=ap.parse_args()
    s=json.dumps(run(),ensure_ascii=False,indent=2)+'\n'
    if a.output:a.output.write_text(s,encoding='utf8')
    else:print(s,end='')
