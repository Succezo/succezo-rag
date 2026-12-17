"""BM25 lexical retrieval over the tenant's authorized chunks (in-memory for compact
scale; Postgres FTS is the documented scale-out path). k1/b are configurable."""
from __future__ import annotations
import math
from collections import Counter
from common.util import tokenize
def bm25_search(query, chunks, top_k=20, k1=1.2, b=0.75):
    q = tokenize(query); docs = [(c, tokenize(c["text_content"])) for c in chunks]
    if not q or not docs: return []
    N=len(docs); avg=sum(len(t) for _,t in docs)/N
    df=Counter()
    for _,t in docs:
        for tok in set(t): df[tok]+=1
    out=[]
    for c,t in docs:
        tf=Counter(t); score=0.0
        for tok in q:
            if tf[tok]==0: continue
            idf=math.log(1+(N-df[tok]+0.5)/(df[tok]+0.5))
            score += idf * (tf[tok]*(k1+1))/(tf[tok]+k1*(1-b+b*len(t)/avg))
        if score>0: out.append((score,c))
    out.sort(key=lambda x:-x[0]); return out[:top_k]
