#!/usr/bin/env python3
"""Controlled _msearch partial-error response; no actual network activity."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
from unittest.mock import Mock, patch
ROOT=Path(__file__).resolve().parents[2]
BASE="4c9d1946849f3be6c4380b229afb73a9d3916a39"

def probe(responses):
    code=subprocess.check_output(['git','-C',str(ROOT),'show',BASE+':tools/cross-doc-demo.py'])
    with tempfile.TemporaryDirectory() as t, patch.dict(os.environ,{'HOME':t,'ES_API_KEY':''}):
        p=Path(t)/'cross-doc-demo.py'
        p.write_bytes(code)
        c=runpy.run_path(str(p))
    f=c['_ensure_term_dfs'];g=f.__globals__
    m=Mock(return_value={'responses':responses})
    with patch.dict(g,{'_get_index_doc_count':lambda i:1000,'http_request_json':m}):
        first=f(['智能','制造'],'fixture')
        second=f(['智能','制造'],'fixture')
    return {"first":first,"second":second,"requests":m.call_count,
            "cached":{k[1]:v for k,v in g['_DF_CACHE'].items()}}

if __name__=='__main__':
    error=probe([{'error':{'type':'timeout_exception'}},{'hits':{'total':{'value':100}}}])
    true_zero=probe([{'hits':{'total':{'value':0}}},{'hits':{'total':{'value':100}}}])
    assert error==true_zero
    print(json.dumps({"base":BASE,"controlled_partial_error":error,"controlled_real_zero":true_zero,
        "scope":"actual function, injected ES response/count only; no network, not an observed service incident"},
        ensure_ascii=False,indent=2))
