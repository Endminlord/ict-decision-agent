import copy
import json
import os
import random
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import gate

def hit(d,i,s,content=None):
    return {'_index':'fixture','_id':i,'_score':s,
            '_source':{'content':content or 'public fixture '+i,'path_or_url':d}}

with patch.dict(os.environ, {'ES_API_KEY':'offline-fixture'}):
    prod=runpy.run_path(str(ROOT/'tools/cross-doc-demo.py'))['hybrid_search']

def case(d,l,alpha=.6,k=3):
    with patch.dict(prod.__globals__, {'embed':lambda _:[], 'knn':lambda *_:d,
            'http_post_json':lambda *_,**__: {'hits':{'hits':l}}}):
        gold=prod('offline','fixture',k=k,alpha=alpha)
    return dict(pair='x',dense=d,lex=l,alpha=alpha,k=k,observed_legacy=gold)


class TestGate(unittest.TestCase):
    def test_unsorted_first_best_last_are_three_distinct(self):
        d=[hit('x','a',.6),hit('x','b',1.),hit('x','c',.2)]
        c=case(d,[])
        values=[gate.shape(d,[],.6,3,m)[0][0]['_fused'] for m in ('first','best','last')]
        self.assertEqual(len(set(values)),3)
        r=gate.evaluate(c)
        self.assertEqual([r[m]['rows_with_other_score_source'] for m in ('first','best','last')],[0,1,1])
        self.assertEqual(r['best']['common_payload_changed'],0)

    def test_best_keeps_first_equal_winner_while_last_can_change_only_provenance(self):
        d=[hit('x','a',1.),hit('y','c',1.),hit('x','b',1.)]
        r=gate.evaluate(case(d,[]))
        self.assertTrue(r['best']['identical_projected_json'])
        self.assertEqual(r['best']['common_winner_identity_changed'],1)
        for m in ('first','last','best'):
            self.assertEqual([gate.doc(h) for h in gate.shape(d,[],.6,3,m)[0]],['x','y'])

    def test_two_channels_all_policies_have_different_block_support(self):
        d,l=[hit('x','a',.9)],[hit('x','b',9)]
        for x in gate.evaluate(case(d,l)).values():
            self.assertEqual(x['rows_with_other_score_source'],1)
            self.assertTrue(x['identical_projected_json'])

    def test_duplicate_channel_and_cutoff(self):
        d=[hit('x','a',.99),hit('y','c',.9),hit('x','b',.2)]
        r=gate.evaluate(case(d,[],k=1))
        self.assertEqual(r['best']['removed_from_top_k'],1)
        self.assertTrue(r['first']['rank_order_changed'])

    def test_empty_missing_lexical_only_zero_guard(self):
        for d,l in (([],[]),([hit('x','a',0.)],[]),([],[hit('y','b',10.)])):
            c=case(d,l)
            r=gate.evaluate(c)
            self.assertTrue(r['last']['identical_projected_json'])
            if l:
                self.assertEqual(c['observed_legacy'][0]['_score'],0.)
                self.assertEqual(c['observed_legacy'][0]['_fused'],.6*-3.)

    def test_zero_weight_channel_not_attributed(self):
        d,l=[hit('x','a',.9)],[hit('x','b',9)]
        self.assertEqual(gate.evaluate(case(d,l,alpha=1.0))['best']['rows_with_other_score_source'],0)

    def test_changing_payload_or_metadata_rejects_capture(self):
        d,l=[hit('x','a',.9)],[hit('x','a',9,'different content')]
        with self.assertRaisesRegex(ValueError,'conflicting source'):gate.evaluate(case(d,l))
        c=case(d,[])
        c['observed_legacy'][0]=dict(c['observed_legacy'][0],_id='different')
        with self.assertRaisesRegex(ValueError,'recorded legacy'):gate.evaluate(c)

    def test_same_id_with_distinct_index_does_not_merge_source_identity(self):
        d,l=[hit('x','a',.9)],[dict(hit('x','a',9),_index='second')]
        self.assertEqual(gate.evaluate(case(d,l))['last']['rows_with_other_score_source'],1)

    def test_truncated_missing_baseline_rejects(self):
        c=case([hit('x','a',.9),hit('y','b',.8)],[],k=2)
        c['observed_legacy']=c['observed_legacy'][:1]
        with self.assertRaisesRegex(ValueError,'recorded legacy'):gate.evaluate(c)

    def test_repeated_hits_invalid_scores_or_unlabelled_pack(self):
        h=hit('x','a',.8)
        with self.assertRaisesRegex(ValueError,'duplicate ES'):gate.validate([h,h],[])
        for v in (True,float('nan'),float('inf')):
            with self.assertRaisesRegex(ValueError,'score'):gate.validate([dict(h,_score=v)],[])
        pack=dict(schema=1,origin='captured',cases=[case([],[])])
        with self.assertRaisesRegex(ValueError,'source_tree'):gate.summarize(pack)
        pack['origin']='controlled'
        self.assertEqual(gate.summarize(pack)['rollout'],'HOLD')

    def test_seeded_differential_and_fallback_doc_id(self):
        r=random.Random(20261222)
        for _ in range(128):
            universe=[hit(r.choice(['','x','y','z']),str(i),0.) for i in range(8)]
            channels=[[dict(h,_score=r.choice([.2,.5,.8,.9])) for h in r.sample(universe,r.randrange(9))]
                      for __ in range(2)]
            c=case(*channels,alpha=r.choice([0.,.6,1.]),k=r.randrange(1,9))
            self.assertTrue(gate.evaluate(c)['last']['identical_projected_json'])


if __name__=='__main__':
    unittest.main()
