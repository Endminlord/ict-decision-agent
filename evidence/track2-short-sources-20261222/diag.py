from pathlib import Path
from common import *
out={}
from types import SimpleNamespace
for q in queries:
 vals=[]
 for m in (a,b):
  real=m.zlib; counts=[0,0]
  def counted(data):
   counts[0]+=1;counts[1]+=len(data);return real.decompress(data)
  m.zlib=SimpleNamespace(decompress=counted);c=m.Corpus(str(DB));con=c._conn();sql=[];con.set_trace_callback(sql.append)
  try:r=c.sources(q)
  finally:c.close();m.zlib=real
  vals.append((counts,len(sql)))
 assert vals[0]==vals[1]
 out[q]={'zlib_decompress_calls':vals[0][0][0],'input_bytes_including_any_postings':vals[0][0][1],'sql_trace_entry_count':vals[0][1]}
(base/'sql-decode-counts.json').write_text(json.dumps(out,ensure_ascii=False,indent=2))
