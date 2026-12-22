"""Offline G metric predicate sensitivity diagnostic; run from the public repository root."""
import copy, importlib.util, json, subprocess, sys
from pathlib import Path
p=Path('tools/eval-stratified.py'); spec=importlib.util.spec_from_file_location('g_local',p)
m=importlib.util.module_from_spec(spec); sys.modules[spec.name]=m; spec.loader.exec_module(m)
qs=m.build_g(); h=m.run_g(qs); pert=copy.deepcopy(qs)
for q in pert:
    for t in q['triples']:
        t['predicate']='__control_missing_predicate__'
mut=m.run_g(pert); g=m.graph_retrieval; st=g._get_store(); norm=g._norm

def labels(questions):
    count=source=0
    for q in questions:
        for t in q['triples']:
            edges=[e for e in st['by_subj'].get(norm(t['subject']),()) if norm(e['object'])==norm(t['object']) and e.get('predicate')==t['predicate']]
            count+=bool(edges)
            source+=any((e.get('provenance') or {}).get('chunk_id')==t['chunk_id'] for e in edges)
    return {'exact_graph_labels':count,'exact_graph_label_plus_chunk_id':source}

print(json.dumps({'commit':subprocess.check_output(['git','rev-parse','HEAD']).decode().strip(),'scope':'G metric is endpoint recall by design; label perturbation evaluates predicate sensitivity only. Graph membership is not independently verified semantic correctness.','questions':len(qs),'labels':sum(len(q['triples']) for q in qs),'original':{'G_passed':h['passed'],**labels(qs)},'predicate_mutation':{'G_passed':mut['passed'],**labels(pert)}},ensure_ascii=False,indent=2))
