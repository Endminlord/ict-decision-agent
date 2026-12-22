from pathlib import Path
import os,json,sys,time,statistics,sqlite3,tracemalloc,importlib.util,hashlib,gc,platform
base=Path(os.environ['OUT']).resolve();base.mkdir(parents=True,exist_ok=True)
DB=Path(os.environ['DB']).resolve()
old_path=Path(os.environ['OLD']).resolve()
new_path=Path(os.environ['NEW']).resolve()
def load(name,p):
 sp=importlib.util.spec_from_file_location(name,str(p));m=importlib.util.module_from_spec(sp);sys.modules[name]=m;sp.loader.exec_module(m);return m
a=load('old',old_path);b=load('new',new_path)
queries=['制造','工业','智能','创新','国家','工厂','管理','企业','标准','5G','“','龘龘','制造业','智能制造','']
def canon(o):return json.dumps(o,ensure_ascii=False,separators=(',',':')).encode()
def med(rows,j):return round(statistics.median(z[j] for z in rows),2)
