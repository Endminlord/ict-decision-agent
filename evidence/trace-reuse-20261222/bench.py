#!/usr/bin/env python3
"""Paired offline microbenchmark for the trace_source tool body, with identical SQLite inputs."""
import argparse
from collections import Counter
import gc
import hashlib
import json
from pathlib import Path
import platform
import random
import sqlite3
import statistics
import subprocess
import sys
import time
from types import ModuleType

BASE = '4c9d1946849f3be6c4380b229afb73a9d3916a39'
SERVER = 'mcp/retrieval-mcp-server.py'
CORPUS = 'ict-corpus-manufacturing-real/chunks.jsonl'

def sha(b): return hashlib.sha256(b).hexdigest()

def percentile(values, q):
    xs=sorted(values)
    return xs[min(len(xs)-1, max(0, (len(xs)*q+99)//100-1))]

def main():
    p=argparse.ArgumentParser();p.add_argument('--repo',type=Path,required=True);p.add_argument('--db',type=Path,required=True)
    p.add_argument('--receipt',type=Path,required=True);p.add_argument('--n',type=int,default=160);p.add_argument('--rounds',type=int,default=16)
    args=p.parse_args();root=args.repo.resolve()
    source=lambda path: subprocess.check_output(['git','-C',str(root),'show',BASE+':'+path])
    base,cand=source(SERVER),(root/SERVER).read_bytes()
    data=source(CORPUS)
    r=random.Random(4250320); ids = r.sample([json.loads(x)['chunk_id'] for x in data.splitlines()],args.n)
    sys.path.insert(0,str(root/'track2-mcp/src'))
    from ict_track2_mcp import FastQuoteVerifier
    tools={}
    for tag,code in [('base',base),('candidate',cand)]:
        mod=ModuleType('trace_test_'+tag)
        mod.__file__=str(root/SERVER);exec(compile(code,mod.__file__,'exec'),mod.__dict__)
        tool=getattr(mod.retrieval_trace_source,'fn',mod.retrieval_trace_source)
        tools[tag]=(tool,mod)
    def no_network(*a,**kw): raise AssertionError('unexpected network')
    for _,mod in tools.values():mod.core.http_get_json=no_network
    def run(tag,order,warm):
        tool,mod=tools[tag]; v=FastQuoteVerifier(str(args.db.resolve()),warmup=False)
        try:
            assert v.backend=='sqlite' and v.total_chunks==2109
            mod._get_verifier=lambda:v
            if warm:
                for key in order:tool(key)
            elapsed=[]; cpu=[]; semantics={}; verdicts=Counter()
            for key in order:
                c=time.process_time_ns()
                start=time.perf_counter_ns();out=tool(key);t=time.perf_counter_ns()-start
                cpu.append(time.process_time_ns()-c);elapsed.append(t)
                assert out.get('found') and out.get('backend')=='track2_fast_lookup'
                # Only these two specified timing fields differ with an identical run.
                del out['elapsed_ms']; vdict=out['quote_verification']; del vdict['latency_ms']
                verdicts[vdict.get('reason','verified')]+=1
                semantics[key]=sha(json.dumps(out,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode())
            return elapsed,cpu,semantics,dict(verdicts)
        finally:v.close()
    # Prewarm OS file data; each measured arm gets a fresh verifier/SQLite connection.
    run('candidate',ids,False);run('base',ids,False)
    reference={}; phases={}
    for warm in (False,True):
        name='primed_repeat' if warm else 'first_pass'
        batches={t:[] for t in tools}
        lat={t:[] for t in tools}; proc={t:[] for t in tools}
        for i in range(args.rounds):
            order=random.Random(4250320+i).sample(ids,len(ids))
            tags=('base','candidate') if i%2==0 else ('candidate','base')
            for tag in tags:
                t,c,sem,counts=run(tag,order,warm)
                if not reference:reference=sem
                assert sem==reference,(name,i,tag)
                batches[tag].append(sum(t)/1e6);lat[tag]+=t;proc[tag].append(sum(c)/1e6)
            gc.collect()
        def summarize(tag):
            return {'p50_us':round(statistics.median(lat[tag])/1000,3),
                    'p95_us':round(percentile(lat[tag],95)/1000,3),
                    'median_batch_ms':round(statistics.median(batches[tag]),3),
                    'median_batch_cpu_ms':round(statistics.median(proc[tag]),3)}
        paired=[b/a for a,b in zip(batches['base'],batches['candidate'])]
        phases[name]={**{tag:summarize(tag) for tag in tools},
                      'candidate_faster_batches':sum(r<1 for r in paired),
                      'median_paired_wall_pct_saved':round((1-statistics.median(paired))*100,2),
                      'paired_wall_ratio_range':[round(min(paired),4),round(max(paired),4)],
                      'batches_ms':batches,'unique_ids_by_verdict':counts}
    report={'base':BASE,'server_sha256':{'base':sha(base),'candidate':sha(cand)},'chunk_input_sha256':sha(data),'sqlite_bytes':args.db.stat().st_size,'fixed_ids_sha256':sha('\n'.join(ids).encode()),
            'semantics_sha256':sha(json.dumps(reference,sort_keys=True).encode()),'python':platform.python_version(),
            'sqlite':sqlite3.sqlite_version,'sample_count':len(ids),'paired_rounds':args.rounds,'phases':phases,
            'scope':'offline trace_source body; fixed 2,109-chunk SQLite, single process/one request at a time. Each arm opens a fresh connection, OS cache warmed beforehand. First pass is cold app cache; primed repeat gets one identical pass immediately beforehand. Identical complete responses except two latency fields. No HTTP, ES, model, production throughput, or RSS measurement.'}
    args.receipt.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    for name,x in phases.items():print(name,{k:v for k,v in x.items() if k!='batches_ms'})
if __name__=='__main__': main()
