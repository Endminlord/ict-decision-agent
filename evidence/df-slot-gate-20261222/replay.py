#!/usr/bin/env python3
"""Deterministic, offline DF cache/gate differential; creates no files by default."""
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import runpy
import socket
import sys
import tempfile
from unittest.mock import patch

sys.dont_write_bytecode = True
from shadow import UNKNOWN, exact_slot, install, parsed_batch

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "tools/cross-doc-demo.py"
CHUNKS = ROOT / "ict-corpus-manufacturing-real/chunks.jsonl"
BASE_TREE = "bd69ac4b872c438fa5f9ab75d3ba7cbcea14c116"
ENGINE_DIGEST = "ecb85aea9b2ae5917c365aae77d923e06ae17c4caaf87bfc7dfe900acaee3195"
CORPUS_DIGEST = "d80df33596c70bbef5d5db07163a9f5f97c2eb19e4c45cba4d0a4ea1c9f67c05"
sha = lambda b: hashlib.sha256(b).hexdigest()
INDEX = "offline-mfg-a"


def valid(n):
    return {"status": 200, "timed_out": False, "_shards": {"total": 1, "successful": 1, "failed": 0},
            "hits": {"total": {"relation": "eq", "value": n}, "hits": []}}


def fail():
    return {"status": 503, "error": {"type": "search_phase_execution_exception"}}


def parse_request(buf):
    lines = [json.loads(line) for line in buf.splitlines()]
    assert len(lines) % 2 == 0 and all(h == {} for h in lines[::2])
    qs = lines[1::2]
    assert all(q["size"] == 0 and q["track_total_hits"] is True for q in qs)
    assert all(q["query"]["multi_match"]["fields"] == ["title", "content"] for q in qs)
    return [q["query"]["multi_match"]["query"] for q in qs]


def forbidden(*args, **kwargs):
    raise AssertionError("unexpected network call")


class Wire:
    def __init__(self, n, responder):
        self.n = n
        self.responder = responder
        self.batches = []
        self.count_calls = []
        self.raw = []

    def count(self, url, **kw):
        assert url.endswith("/_count")
        self.count_calls.append(url.split("/")[-2])
        return {"count": self.n}

    def request(self, method, url, **kw):
        assert method == "POST" and url.endswith("/_msearch") and kw["timeout"] == 2.5
        terms = parse_request(kw["raw_body"])
        assert 1 <= len(terms) <= 24, terms
        self.batches.append(terms)
        self.raw.append(kw["raw_body"])
        return self.responder(terms, len(self.raw))


@contextmanager
def arm(g, policy, n, responder):
    wire = Wire(n, responder)
    for key in ("_DF_CACHE", "_N_CACHE", "_INDEX_SCRIPT_CACHE"):
        g[key].clear()
    g["_ES_DF_DOWN_UNTIL"] = 0.
    g["_INDEX_SCRIPT_CACHE"][INDEX] = "zh"  # fixed fixture language, no ES sample request
    inject = {"http_get_json": wire.count, "http_request_json": wire.request,
              "http_post_json": forbidden, "_get_http_client": forbidden}
    if policy != "legacy":
        assert policy in ("memo-unknown", "retry-unknown")
        inject.update(install(g, wire.request, g["_ensure_term_dfs"], g["_term_idf"],
                              policy == "memo-unknown", parse_request))
    with patch.dict(g, inject):
        yield wire


def classify_tests(n):
    clean = valid(0)
    examples = {}
    def add(label, change):
        row = deepcopy(clean)
        change(row)
        examples[label] = row
    examples.update({"exact-zero": clean, "exact-positive": valid(91), "exact-corpus-size": valid(n),
                     "nested-error": fail(), "not-object": ["invalid"], "empty-object": {},
                     "error-and-hits": {**clean, "error": {"reason": "partial"}},
                     "minimal-no-transport-metadata": {"hits": {"total": {"value": 100}}}})
    add("status-429", lambda r: r.update(status=429))
    add("missing-status", lambda r: r.pop("status"))
    add("timed-out", lambda r: r.update(timed_out=True))
    add("missing-timeout", lambda r: r.pop("timed_out"))
    add("early-exit", lambda r: r.update(terminated_early=True))
    add("shard-failed", lambda r: r.update(_shards={"total": 2, "successful": 1, "failed": 1}))
    add("shard-silent-incomplete", lambda r: r.update(_shards={"total": 2, "successful": 1, "failed": 0}))
    add("shards-wrong-shape", lambda r: r.update(_shards=1))
    add("shards-failed-bool", lambda r: r["_shards"].update(failed=False))
    add("missing-shards", lambda r: r.pop("_shards"))
    add("missing-hits", lambda r: r.pop("hits"))
    add("hits-null", lambda r: r.update(hits=None))
    add("legacy-numeric-total", lambda r: r["hits"].update(total=0))
    add("missing-relation", lambda r: r["hits"]["total"].pop("relation"))
    add("lower-bound", lambda r: r["hits"]["total"].update(relation="gte"))
    for label, v in (("boolean", False), ("negative", -1), ("fraction", 3.5), ("numeric-text", "0"),
                     ("outside-count-fixture", n + 1), ("null-value", None)):
        add(label, lambda r, x=v: r["hits"]["total"].update(value=x))
    add("missing-value", lambda r: r["hits"]["total"].pop("value"))
    result = {k: exact_slot(v, n) for k, v in examples.items()}
    assert {k for k,(v,why) in result.items() if v is not None} == {"exact-zero", "exact-positive", "exact-corpus-size"}
    assert result["exact-zero"] == (0, "exact") and result["exact-positive"] == (91, "exact")
    malformed = {k: parsed_batch(v, 2, n) for k,v in {
        "short": {"responses":[clean]}, "extra": {"responses":[clean]*3},
        "non-list": {"responses":{}}, "absent": {}, "array-top": []}.items()}
    assert all(vals==[(None,"unbound-batch")]*2 for vals in malformed.values())
    return examples, {"slot_count": len(result), "envelope_count": len(malformed), "slots": result,
                      "bad_envelope_decision": "all slots unknown; no positional guess"}


def core_probes(g, examples, n):
    terms = ["智能", "制造"]
    rows = {}
    for label, slot in examples.items():
        trial = {}
        for policy in ("legacy","memo-unknown"):
            with arm(g,policy,n,lambda ts,seq: {"responses":[slot if t==terms[0] else valid(100) for t in ts]}) as w:
                calls = [g["_ensure_term_dfs"](terms,INDEX) for _ in range(2)]
                trial[policy] = {"first": calls[0], "again": calls[1], "count":len(w.count_calls),
                                 "msearch":len(w.raw), "cached":{k[1]:v for k,v in g["_DF_CACHE"].items()}}
                if policy == "memo-unknown":
                    v, _ = exact_slot(slot,n)
                    assert calls == [(n,{terms[0]: UNKNOWN if v is None else v, terms[1]: 100})]*2
                    assert len(w.count_calls) == len(w.raw) == 1
        rows[label] = trial
    assert rows["nested-error"]["legacy"]==rows["exact-zero"]["legacy"]
    assert rows["nested-error"]["memo-unknown"]!=rows["exact-zero"]["memo-unknown"]
    for k in ("exact-zero","exact-positive","exact-corpus-size"):
        assert rows[k]["legacy"] == rows[k]["memo-unknown"]
    counts = Counter("cached-zero" if r["legacy"]["cached"].get(terms[0])==0 else
                     "cached-other" if terms[0] in r["legacy"]["cached"] else
                     "not-cached" for l,r in rows.items() if exact_slot(examples[l],n)[0] is None)
    envelopes = {}
    for k, reply in {"short": {"responses":[valid(100)]}, "extra": {"responses":[valid(100),valid(95),fail()]},
                     "non-list":{"responses":42},"absent":{},"array-top":[]}.items():
        with arm(g,"memo-unknown",n,lambda ts,s,r=reply:r) as w:
            result = g["_ensure_term_dfs"](terms,INDEX); again=g["_ensure_term_dfs"](terms,INDEX)
            assert result==again==(n,{terms[0]:UNKNOWN,terms[1]:UNKNOWN}) and len(w.raw)==1
            envelopes[k]=[result,len(w.raw)]
    return {"baseline_when_shadow_rejects_by_cache_state":dict(counts), "partial_and_zero_receipts":
            {k:rows[k] for k in ("nested-error","exact-zero","shard-failed","lower-bound","fraction")},
            "malformed_envelopes":envelopes}


def budget_probes(g,n):
    detail={}
    for mode in ("always-failed","heals-on-next-request"):
        traces={}
        for pol in ("legacy","memo-unknown","retry-unknown"):
            def respond(ts, seq):
                return {"responses":[(fail() if t=="智能" and (mode=="always-failed" or seq==1)
                                      else valid(75 if t=="智能" else 100)) for t in ts]}
            with arm(g,pol,n,respond) as w:
                values=[g["_ensure_term_dfs"](["智能","制造"], INDEX)[1]["智能"] for _ in range(10)]
                traces[pol]={"df_first_last":[values[0],values[-1]],"warm_msearch_count":len(w.raw)-1,
                             "total_count_requests":len(w.count_calls),"total_msearch_requests":len(w.raw),
                             "subqueries":sum(map(len,w.batches))}
        detail[mode]=traces
    for mode in detail:
        assert [detail[mode][p]["total_msearch_requests"] for p in
                ("legacy","memo-unknown","retry-unknown")]==[1,1,10 if mode=="always-failed" else 2]
    return detail



def malformed_behavior(g,n):
    out={}
    for pol in ("legacy","memo-unknown"):
        def via_negative(ts,seq):
            return {"responses":[valid(-1) if t=="智能" else valid(75) for t in ts]}
        with arm(g,pol,n,via_negative) as w:
            try:
                val=g["idf_lexical_coverage"]("智能制造示范工厂","示范工厂",index=INDEX)
                lexical={"coverage":val}
            except ValueError as exc:
                lexical={"exception":type(exc).__name__,"message":str(exc)}
            assert ("exception" in lexical)==(pol=="legacy")
        def via_malformed(ts,seq):
            return {"responses":[[] if t=="制造" else valid(75) for t in ts]}
        with patch("time.monotonic",return_value=10.),arm(g,pol,n,via_malformed) as w:
            first=g["_ensure_term_dfs"](["智能","制造"],INDEX)
            second=g["_ensure_term_dfs"](["工厂"],"offline-mfg-b")
            assert (second is None)==(pol=="legacy") and len(w.raw)==(1 if pol=="legacy" else 2)
            out[pol]={"negative_df_lexical":lexical,"malformed_first_response":first,
                      "healthy_second_index":second,"count_indexes":w.count_calls,"msearch_terms":w.batches}
    return out


def cache_partition(g,n):
    seq=[]
    for pol in ("legacy","memo-unknown","retry-unknown"):
        def respond(terms,req):
            return {"responses":[fail() if req==1 and t=="智能" else valid(75) for t in terms]}
        with arm(g,pol,n,respond) as w:
            f=g["_ensure_term_dfs"]
            q1=f(["智能","制造"],INDEX)[1]
            q2=f(["智能","工厂"],INDEX)[1]  # overlapping next question, service now healthy
            other=f(["智能"],"offline-mfg-b")[1]
            assert q1["智能"]==(0 if pol=="legacy" else UNKNOWN)
            assert q2=={"智能":0 if pol=="legacy" else UNKNOWN if pol=="memo-unknown" else 75,
                        "工厂":75}
            assert other=={"智能":75}
            seq.append({"policy":pol,"second_question_same_index":q2,"separate_index":other,
                        "msearch_terms":w.batches, "count_indexes":w.count_calls})
    return seq


def cap_probe(g,n):
    ts=["term%02d"%i for i in range(29)]
    def respond(terms, seq):
        return {"responses":[fail() if t==ts[12] else valid(100) for t in terms]}
    with arm(g,"memo-unknown",n,respond) as w:
        fst=g["_ensure_term_dfs"](ts,INDEX)[1]; warm=g["_ensure_term_dfs"](ts,INDEX)[1]
        assert [len(batch) for batch in w.batches]==[24,5]
        assert fst[ts[12]]==warm[ts[12]]==UNKNOWN and all(fst[t]==UNKNOWN for t in ts[24:])
        assert all(warm[t]==100 for t in ts[24:])
        return {"input_terms":29,"partial_slot_index":12,"batches":[len(x) for x in w.batches],
                "unqueried_first_return":"unknown","warm_cached_failed_slot":"unknown",
                "outside_scope":"healthy long-query ring ordering is separately investigated"}

QUESTIONS = ("智能制造示范工厂", "智能制造出口退税", "制造工厂排污许可", "企业数字化改造",
             "制造业技术创新补贴", "示范工厂申报条件", "工业软件安全生产", "示范工厂节能评价")


def gate_matrix(g, corpus):
    bodies = [row["title"] + " " + row["text"] for row in corpus]
    # N is number of chunks, DF counts chunks with exact substrings. No ES analyzer
    # is emulated, and the injected dense score is not a measured retrieval score.
    n = len(corpus)
    by_id = {c["chunk_id"]:c for c in corpus}
    keys = sorted(by_id, key=lambda k:sha(k.encode()))[:24]
    sample = list(dict.fromkeys(["e60f3d73d68d2781-0000"]+keys))
    counts = {}
    def freq(term):
        if term not in counts:
            counts[term] = sum(term in txt for txt in bodies)
        return counts[term]

    def run(q, c, broken, policy):
        def serve(ts, seq):
            return {"responses":[fail() if t==broken else valid(freq(t)) for t in ts]}
        src = {k:c[k] for k in ("chunk_id","title","doc_id","date","char_offset")}
        hit = {"_id":c["chunk_id"], "_score":.90, "_source":{**src,"content":c["text"]}}
        with arm(g,policy,n,serve) as w, patch.dict(g,{"hybrid_search":lambda *a,**k:[hit]}):
            out=g["cross_doc_search"](q,hops=1,top_k=1,index=INDEX,use_graph=False,use_rerank=False)
            ring=out["rings"][0]
            decision=[ring["lex_cov"],ring["grounded"],out["insufficient_evidence"]]
            assert len(w.raw)==len(w.count_calls)==1
            assert len(w.batches[0])<=24
            return decision,w

    healthy=Counter()
    partial=Counter()
    examples={}
    digest=hashlib.sha256()
    for q in QUESTIONS:
        for cid in sample:
            c=by_id[cid]
            ref,w=run(q,c,None,"legacy")
            shadow,v=run(q,c,None,"memo-unknown")
            assert ref==shadow and w.raw==v.raw
            healthy["pairs"]+=1
            healthy["same_outcomes_and_request_bytes"]+=1
            for broken in w.batches[0]:
                old,wo=run(q,c,broken,"legacy")
                shadow,ws=run(q,c,broken,"memo-unknown")
                assert w.raw==wo.raw==ws.raw
                partial["pairs"]+=1
                key0="legacy_flips_to_"+("refuse" if old[2] else "pass") if old[2]!=ref[2] else None
                key1="shadow_flips_to_"+("refuse" if shadow[2] else "pass") if shadow[2]!=ref[2] else None
                kfix="shadow_restores_healthy_gate" if ref[2]!=old[2] and ref[2]==shadow[2] else None
                kvar="shadow_vs_legacy_error_disagree" if old[2]!=shadow[2] else None
                kreg="shadow_diverges_where_legacy_matches" if old[2]==ref[2] and shadow[2]!=ref[2] else None
                item={"q":q,"chunk_id":cid,"injected_error_term":broken,"fixture_complete_df":freq(broken),
                      "complete":ref,"error_legacy":old,"error_shadow":shadow}
                for key in filter(None,[key0,key1,kfix,kvar,kreg]):
                    partial[key]+=1
                    examples.setdefault(key,item)
                digest.update((json.dumps(item,ensure_ascii=False,sort_keys=True,separators=(",",":"))+"\n").encode())
    return {"fixture":{"n_chunks":n,"selected_ids":sample,"questions":QUESTIONS,"term_dfs":counts,
             "retrieval_send":"fixed 1 public chunk, dense=.90, graph/rerank off; no retrieval service",
             "reference":"local title+body exact-substring DF, not live ES; no human labels",
             "result_order":["lex_cov","grounded","insufficient_evidence"]},
            "healthy":dict(healthy),"inject_one_error":dict(partial),"representative_flips":examples,
            "all_failure_rows_sha256":digest.hexdigest()}


def main():
    code=ENGINE.read_bytes(); raw=CHUNKS.read_bytes()
    assert sha(code)==ENGINE_DIGEST and sha(raw)==CORPUS_DIGEST
    corpus=[json.loads(line) for line in raw.splitlines() if line]
    assert len(corpus)==len({r["chunk_id"] for r in corpus})==2109
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ,{"HOME":home,"ES_API_KEY":"offline-fixture",
            "ES_URL":"http://offline.invalid","ES_INDEX":INDEX}), patch.object(socket,"socket",forbidden):
        g=runpy.run_path(str(ENGINE))["_ensure_term_dfs"].__globals__
        examples,classifications=classify_tests(1000)
        return {"scope":"offline controlled failure injection only; production untouched",
                "base_tree":BASE_TREE,"source_sha256":ENGINE_DIGEST,"chunks_sha256":CORPUS_DIGEST,
                "reference_stability":"full valid 200 + no timeout, successful shards, exact (=eq) bounded count",
                "classification":classifications,"core":core_probes(g,examples,1000),
                "recovery_and_request_budget":budget_probes(g,1000),"index_partition":cache_partition(g,1000),
                "cap":cap_probe(g,1000),"malformed_behavior":malformed_behavior(g,1000),
                "public_text_decisions":gate_matrix(g,corpus),"decision":"HOLD"}


if __name__=="__main__":
    print(json.dumps(main(),ensure_ascii=False,sort_keys=True,indent=2))
