from pathlib import Path
import json,sqlite3,hashlib,zlib
from common import *
edge=base/'edge.db'
# sealed private test copy; drop in synthetic docs to exercise SQLite's text rules
if not edge.exists():
 con=sqlite3.connect(edge); src=sqlite3.connect(DB); src.backup(con);src.close()
 docs=[('A','aB\0x'),('B','aB\0x'),('C',None),('D',''),('E','、。'),('F','混 合')]
 for j,(key,title) in enumerate(docs,1):
  didx=10000+j;con.execute('insert into docs(doc_idx,doc_id,title,date,source,chunk_count) values(?,?,?,null,null,2)',(didx,key,title))
  for k in (1,2):
   con.execute('insert into chunks(id,cid,doc_idx,char_offset,flags,ztext) values(?,?,?,?,?,?)',(10000+2*j+k,f'edge{j}-{k}',didx,0,0,zlib.compress(('QΩ' if title is None else 'aB\0x, test AB q').encode('utf8'))))
 con.commit();con.close()
d={}
for p in (edge,DB):
 data=[]
 for query in ['x','X','aB','ab','AB','b','B','\0','\0x','x\0','Ω','。','、。','。     。','混 合','智能制造','工厂','龘龘','制造业','','机械制造政务示范']+['\ud800']:
  for top in (0,1,30):
   def run(m):
    c=m.Corpus(str(p))
    try:return 'output',hashlib.sha256(canon(c.sources(query,top))).hexdigest()
    except Exception as e:return 'error',type(e).__name__+':'+str(e)
    finally:c.close()
   r=run(a);assert r==run(b),(p,repr(query),top,r);data.append((query,top,*r))
 d[p.name]=data
c=a.Corpus(str(DB));sqls=[]
c._conn().set_trace_callback(sqls.append);c.sources('工厂');c._conn().set_trace_callback(None)
d['plan']={k:[r[3] for r in c._conn().execute('explain query plan '+s)] for k,s in enumerate(sqls) if 'SELECT' in s}
c.close()
c=b.Corpus(str(DB));sqls=[]
c._conn().set_trace_callback(sqls.append);c.sources('工厂');c._conn().set_trace_callback(None)
d['plan_b']={s:[r[3] for r in c._conn().execute('explain query plan '+s)] for s in sqls if 'SELECT' in s};c.close()
(base/'edge-and-plan.json').write_text(json.dumps(d,ensure_ascii=True,indent=2))
print(d['plan'],d['plan_b'])
for p0 in ('edge.db','bench.db'): print(p0,len(d[p0]),sum(x[2]=='error' for x in d[p0]),set(x[-1] for x in d[p0] if x[2]=='error'))
