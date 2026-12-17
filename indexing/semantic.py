"""Semantic chunking: split sentences, embed adjacent sentences, break where
similarity drops below threshold — keeps a clause intact instead of cutting it
at a fixed size. Falls back to paragraph chunking when no embedder is available.
Preserves section/page like the other chunkers."""
from __future__ import annotations
import re
from indexing.chunking import chunk_text
def semantic_chunk_text(text, embedder, max_chars=1200, threshold=0.5):
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    if len(sents) < 3 or not embedder: return chunk_text(text, max_chars=max_chars)
    vecs = embedder.embed(sents)
    groups=[]; cur=[sents[0]]
    for i in range(1, len(sents)):
        a, b = vecs[i-1], vecs[i]; sim = sum(x*y for x, y in zip(a, b))
        if sim < threshold and len(" ".join(cur)) > 200: groups.append(" ".join(cur)); cur=[sents[i]]
        else: cur.append(sents[i])
    groups.append(" ".join(cur))
    # pack groups to max_chars with overlap handled by chunk_text on joined groups
    return chunk_text("\n\n".join(groups), max_chars=max_chars)
