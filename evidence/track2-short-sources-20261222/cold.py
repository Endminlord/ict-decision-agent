import os,mmap,ctypes,resource,time,sqlite3,zlib,json,sys,hashlib,importlib.util,subprocess,statistics
from pathlib import Path
base=Path(os.environ['OUT']).resolve();base.mkdir(parents=True,exist_ok=True)
DB=Path(os.environ['DB']).resolve()
old_path=Path(os.environ['OLD']).resolve()
new_path=Path(os.environ['NEW']).resolve()
db=DB
def residency():
 f=open(db,'rb');m=mmap.mmap(f.fileno(),0,access=mmap.ACCESS_COPY);size=os.stat(db).st_size;pg=os.sysconf('SC_PAGESIZE');n=(size+pg-1)//pg;v=(ctypes.c_ubyte*n)();cv=ctypes.c_char.from_buffer(m)
 status=ctypes.CDLL(None,use_errno=True).mincore(ctypes.c_void_p(ctypes.addressof(cv)),ctypes.c_size_t(size),v)
 assert status==0; del cv;m.close();f.close();return sum(e&1 for e in v),n
if len(sys.argv)>1:
 arm,q=sys.argv[1:3];p=(old_path if arm=='A' else new_path);s=importlib.util.spec_from_file_location('reader',str(p));m=importlib.util.module_from_spec(s);sys.modules['reader']=m;s.loader.exec_module(m)
 # Only evict this private benchmark file; no drop_caches, no host-wide cache flush.
 with open(db,'rb') as f:
  os.fsync(f.fileno());os.posix_fadvise(f.fileno(),0,0,os.POSIX_FADV_DONTNEED)
 pre=residency()
 def io():return int(next(z.split()[1] for z in open('/proc/self/io') if z.startswith('read_bytes:')))
 before=io();wall=time.perf_counter_ns();cpu=time.process_time_ns();c=m.Corpus(str(db));result=c.sources(q);c.close();wc=(time.perf_counter_ns()-wall)/1e6;cc=(time.process_time_ns()-cpu)/1e6;rb=io()-before
 rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
 print(json.dumps([wc,cc,rss,rb,pre,hashlib.sha256(json.dumps(result,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()]));sys.exit()
res={}
for qi,q in enumerate(['制造','标准','工厂','龘龘','制造业']):
  pairs={'A':[],'B':[]}
  for n in range(6):
   for a in ('AB' if (n+qi)%2==0 else 'BA'):
    r=json.loads(subprocess.check_output([sys.executable,'-B',str(Path(__file__)),a,q],text=True));pairs[a].append(r)
  assert len({r[-1] for ar in pairs.values() for r in ar})==1
  res[q]=pairs
  print(q,[(a,[round(statistics.median(r[j] for r in v),2) for j in range(4)],max(r[4][0] for r in v)) for a,v in pairs.items()],flush=True)
  (base/'cold.json').write_text(json.dumps(res,ensure_ascii=False,indent=2))
