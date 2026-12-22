"""Run from checkout: python <path>/replay.py; network disabled, no model/ES/reranker.
Feeds both revisions the same real public ES-shaped hits (not a replay of ES ranking)."""
import argparse, collections, hashlib, json, os, statistics, subprocess, sys, time, tracemalloc
from pathlib import Path
import socket
os.environ['ES_API_KEY']='fixture'
def no_network(*args, **kwargs):
    raise AssertionError('unexpected network access')
socket.socket.connect=no_network
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--check-only',action='store_true',help='verify frozen outputs and work counts without timing')
args=parser.parse_args()
# The original run was recorded on 7e70bd1; this public ancestor contains the identical baseline file.
BASE='4c9d1946849f3be6c4380b229afb73a9d3916a39'
receipt=json.loads(Path(__file__).with_name('receipt.json').read_text(encoding='utf-8'))
p=Path('tools/cross-doc-demo.py')
corpus=Path('ict-corpus-manufacturing-real/chunks.jsonl')
source=[subprocess.check_output(['git','show',BASE+':'+str(p)]),p.read_bytes()]
if hashlib.sha256(source[0]).hexdigest()!=receipt['source_sha256'][0]:
    raise SystemExit('baseline source differs from the frozen receipt')
def load(src):
    g=dict(__name__='offlinereplay',__file__=str(p.resolve()))
    exec(compile(src,p,'exec'),g)
    return g
mods=[load(s) for s in source]
rows=[json.loads(line) for line in corpus.read_text().splitlines()]
heads=[i for i,row in enumerate(rows) if row['chunk_id'].endswith('-0000')]
# One head every 29 docs, then four later heads. Subsequent hops advance by five documents.
cases=[(n,h) for n in range(0,len(heads),29) for h in (1,2,3)]
def hits(n):
    out=[]
    for i in range(n,n+5):
        row=rows[heads[i%len(heads)]]
        out.append({'_id':row['chunk_id'], '_score':.955,'_source':dict(
            content=row['text'],title=row['title'],date=row['date'],
            path_or_url=row['doc_id']+'.txt',doc_id=row['doc_id'],chunk_id=row['chunk_id'],
            char_offset=row['char_offset'])})
    return out
groups={n:hits(n) for n in {n+j for n,h in cases for j in (0,5,10)}}
def sweep(g, instrument=False, fingerprint=False):
    work=collections.Counter()
    orig_extract=g['extract'];orig_plan=g['_next_hop_query'];orig_search=g['hybrid_search']
    allresults=[];paths={}
    def extract(text):
        work['extract']+=1;return orig_extract(text)
    def plan(ents,query):
        work['plan']+=1;return orig_plan(ents,query)
    if instrument:g.update(extract=extract,_next_hop_query=plan)
    try:
        for n,h in cases:
            calls=[]
            def retrieve(query,index,k,*,trace):
                out=groups[n+5*len(calls)];calls.append(query);return out
            g['hybrid_search']=retrieve
            result=g['cross_doc_search'](groups[n][0]['_source']['title'],hops=h,index='',use_graph=False,use_rerank=False)
            if fingerprint:
                key=f"h{h}:searched{len(calls)}"
                paths[key]=paths.get(key,0)+1
                result['execution']['stage_ms']=sorted(result['execution']['stage_ms'])
                allresults.append([calls,result])
        sha=hashlib.sha256(json.dumps(allresults,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        return dict(sha=sha,work=work,paths=paths)
    finally:
        g.update(extract=orig_extract,_next_hop_query=orig_plan,hybrid_search=orig_search)
checks=[sweep(g,True,True) for g in mods]
if checks[0]['sha']!=checks[1]['sha']:
    raise SystemExit('paired output digest mismatch')
if args.check_only:
    frozen=dict(source_sha256=[hashlib.sha256(s).hexdigest() for s in source],
                corpus_sha256=hashlib.sha256(corpus.read_bytes()).hexdigest(),
                cases=len(cases),checks=checks)
    if any(value!=receipt[key] for key,value in frozen.items()):
        raise SystemExit('source, input, output or operation count differs from the frozen receipt')
    print(json.dumps(dict(base=BASE,**frozen),ensure_ascii=False,indent=2))
    raise SystemExit(0)
# Warm both. Alternate order by pair to reduce order-related effects. CPU and wall times per sweep.
for g in mods:sweep(g)
durations=[[],[]];cpu=[[],[]]
for j in range(8):
    for arm in ([0,1] if j%2==0 else [1,0]):
        t=time.perf_counter_ns();c=time.process_time_ns()
        sweep(mods[arm])
        cpu[arm].append(round((time.process_time_ns()-c)/1e6,3))
        durations[arm].append(round((time.perf_counter_ns()-t)/1e6,3))
mem=[]
for g in mods:
    tracemalloc.start();sweep(g);mem.append(tracemalloc.get_traced_memory()[1]);tracemalloc.stop()
print(json.dumps(dict(scope='fixed ES-shaped public inputs, actual gate and lexical logic, no graph/rerank/network/model, routes/digests cover outputs except varying stage durations; not live C',
  base=BASE,python=sys.version,source_sha256=[hashlib.sha256(s).hexdigest() for s in source],
  corpus_sha256=hashlib.sha256(corpus.read_bytes()).hexdigest(),cases=len(cases),checks=checks,
  durations_ms=durations,cpu_ms=cpu,median_elapsed_ms=[statistics.median(a) for a in durations],median_cpu_ms=[statistics.median(a) for a in cpu],
  peak_traced_python_bytes=mem),indent=2))
