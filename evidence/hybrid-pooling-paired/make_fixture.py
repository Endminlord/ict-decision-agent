"""Generate controlled inert fixtures and independent legacy rows from the current local core."""
import json
from test_gate import case,hit

def rows():
    a=hit('x','a',.99); b=hit('x','b',.2); c=hit('y','c',.9)
    items=[('cutoff',[a,c,b],[],1),('cross_channel',[a],[dict(b,_score=9)],2),
           ('ties',[a,dict(c,_score=.99),dict(b,_score=.99)],[],2),
           ('unsorted',[dict(a,_score=.6),dict(b,_score=1.),dict(c,_score=.3),hit('x','d',.4)],[],2),
           ('lex_only',[],[dict(c,_score=5)],2),('empty',[],[],2)]
    return dict(schema=1,origin='controlled',
                cases=[dict(case(d,l,k=k),pair=name) for name,d,l,k in items])

if __name__=='__main__':print(json.dumps(rows(),indent=2))
