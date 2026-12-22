from common import *
out={'python':platform.python_version(),'sqlite':sqlite3.sqlite_version,'db_bytes':(DB).stat().st_size,'method':'fresh readonly connection per call after init; OS cache warm; alternating AB/BA on CPU3; ms wall and Python peak bytes instrumented separately','queries':{}}
for i,q in enumerate(queries):
 vals=[[],[]]; hashes=set()
 for r in range(12):
  for arm in ((0,1) if (r+i)%2==0 else (1,0)):
   m=(a,b)[arm];c=m.Corpus(str(DB))
   if r>=8:tracemalloc.start()
   t=time.perf_counter_ns();o=c.sources(q);elapsed=(time.perf_counter_ns()-t)/1e6
   mem=tracemalloc.get_traced_memory()[1] if r>=8 else 0
   if r>=8:tracemalloc.stop()
   hashes.add(hashlib.sha256(canon(o)).hexdigest());vals[arm].append((elapsed,mem));c.close()
 assert len(hashes)==1,(q,hashes)
 out['queries'][q]={'a_ms':med(vals[0][:8],0),'b_ms':med(vals[1][:8],0),'a_peak':med(vals[0][8:],1),'b_peak':med(vals[1][8:],1),'docs':o['matched_docs'],'chunks':o['matched_chunks'],'hash':hashes.pop()}
 (base/'bench.json').write_text(json.dumps(out,ensure_ascii=False,indent=2))
 print(q,out['queries'][q],flush=True)
