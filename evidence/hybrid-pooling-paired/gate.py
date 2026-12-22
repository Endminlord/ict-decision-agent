"""Offline paired scorer. Only accepts an already exported, authorized public trace."""
import argparse
import collections
import hashlib
import json
import math
from pathlib import Path


def wire(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(x):
    return hashlib.sha256(wire(x)).hexdigest()


def doc(h):
    return h['_source'].get('path_or_url') or h['_id']


def validate(dense, lex):
    sources = {}
    for channel in (dense, lex):
        seen = set()
        for h in channel:
            s = h['_source']
            key = h['_index'], h['_id']
            if not all(isinstance(i, str) and i for i in key):
                raise ValueError('empty hit identity')
            if key in seen:
                raise ValueError('duplicate ES hit identity in one channel')
            seen.add(key)
            score = h['_score']
            if isinstance(score, bool) or not isinstance(score, (int,float)) or not math.isfinite(score):
                raise ValueError('invalid score')
            if not isinstance(s.get('content'), str) or not s['content'] or not isinstance(doc(h), str):
                raise ValueError('missing content or document identity')
            fingerprint = digest(s)
            if sources.setdefault(key, fingerprint) != fingerprint:
                raise ValueError('conflicting source payload for one index/hit')
    # This checks consistency of the two projections; archive binding is a separate test.


def select(hits, mode):
    n = len(hits) or 1
    mu = sum(h['_score'] for h in hits) / n
    sd = (sum((h['_score']-mu)**2 for h in hits)/n)**0.5 or 1.
    winners = {}
    for h in hits:
        z = (h['_score']-mu)/sd
        d = doc(h)
        if d not in winners or mode == 'last' or (mode == 'best' and z > winners[d][0]):
            winners[d] = z,h
    return winners


def shape(dense, lex, alpha, k, mode):
    a,b = (select(channel, mode) for channel in (dense,lex))
    representative = {}
    for h in dense + lex:
        representative.setdefault(doc(h), h)
    # Same insertion-order tie break and floating expression as production.
    ranked = []
    sources = {}
    for d,h in representative.items():
        z = alpha * (a[d][0] if d in a else -3.) + (1-alpha) * (b[d][0] if d in b else -3.)
        item = dict(h, _fused=z)
        if d not in a:
            item['_score'] = 0.
        ranked.append(item)
        sources[d] = tuple((p[d][1]['_index'],p[d][1]['_id']) if d in p else None for p in (a,b))
    return sorted(ranked, key=lambda h: -h['_fused'])[:k],sources


def evaluate(c):
    dense,lex,k,alpha = (c[field] for field in ('dense','lex','k','alpha'))
    if not isinstance(k,int) or isinstance(k,bool) or k<=0:
        raise ValueError('invalid k')
    if type(alpha) not in (int,float) or not 0 <= alpha <= 1:
        raise ValueError('invalid alpha')
    validate(dense,lex)
    old,old_src = shape(dense,lex,alpha,k,'last')
    # Refuse incomplete baseline and deliberate drift rather than deriving both arms from this script alone.
    if wire(old) != wire(c['observed_legacy']):
        raise ValueError('recorded legacy output differs from replay')
    out = {}
    for mode in ('last','first','best'):
        rows,src = shape(dense,lex,alpha,k,mode)
        old_d, new_d = {doc(h):h for h in old},{doc(h):h for h in rows}
        shared = set(old_d) & set(new_d)
        out[mode] = {
            'identical_projected_json': wire(rows)==wire(old),
            'rank_order_changed': list(old_d)!=list(new_d),
            'removed_from_top_k': len(set(old_d)-set(new_d)),
            'common_fused_changed': sum(wire(old_d[d]['_fused'])!=wire(new_d[d]['_fused']) for d in shared),
            'common_payload_changed': sum(wire({key:v for key,v in new_d[d].items() if key!='_fused'}) !=
                                          wire({key:v for key,v in old_d[d].items() if key!='_fused'}) for d in shared),
            'rows_with_other_score_source': sum(any(origin is not None and weight != 0 and origin!=(h['_index'],h['_id'])
                for origin,weight in zip(src[doc(h)],(alpha,1-alpha))) for h in rows),
            'common_winner_identity_changed': sum(old_src[d]!=src[d] for d in shared),
            'top_k':len(rows)
        }
    return out


def summarize(pack):
    if pack.get('schema') != 1 or pack.get('origin') not in ('controlled','captured'):
        raise ValueError('expected schema=1 and controlled/captured origin')
    cases = pack['cases']
    if not isinstance(cases,list) or not cases:
        raise ValueError('empty case list')
    ids = [c['pair'] for c in cases]
    if len(set(ids))!=len(ids) or not all(isinstance(t,str) and t for t in ids):
        raise ValueError('invalid or repeated pair ID')
    if pack['origin']=='captured':
        # Required provenance references, not authenticated by this offline program.
        import re
        for key in ('source_tree','index_snapshot_manifest_sha256','acquisition_manifest_sha256','question_panel_sha256'):
            n = 40 if key=='source_tree' else 64
            if not re.fullmatch('[a-f0-9]{'+str(n)+'}',str(pack.get(key,''))):
                raise ValueError('missing or malformed '+key)
    results = [evaluate(c) for c in cases]
    return {
        'schema':1,'origin':pack['origin'],'pack_sha256':digest(pack),'pairs':len(cases),
        'rollout':'HOLD','counts_are_query_pairs_except_summed_hit_counters':True,
        'policies':{mode:dict(sum_counts(r[mode] for r in results)) for mode in ('last','first','best')}
    }


def sum_counts(rows):
    out = collections.Counter()
    for row in rows:
        for key,v in row.items():
            out[key] += int(v)
    return out


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('capture',type=Path)
    args=p.parse_args()
    try:
        print(json.dumps(summarize(json.loads(args.capture.read_bytes())),indent=2))
    except (ValueError,KeyError,TypeError,OverflowError) as ex:
        p.exit(2, f'HOLD: invalid paired capture: {ex}\n')
