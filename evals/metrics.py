"""RAGAS-style answer metrics (deterministic where possible).

- faithfulness: sentence-level claim support vs retrieved contexts
  (generation/faithfulness.py — no LLM needed).
- answer_relevancy: cosine between question and answer embeddings
  (the configured embedder; None when no embedder is supplied).
- context_recall: 1.0 when the expected answer's text appears in any
  retrieved context, else 0.0 (None when the eval item has no expected
  answer). This is substring containment, not a judgement — it is
  labelled as such wherever it is reported.
"""
from __future__ import annotations
from generation.faithfulness import check_faithfulness


def answer_relevancy(question, answer, embedder):
    if not embedder or not question or not answer:
        return None
    try:
        qv, av = embedder.embed([question, answer])
        dot = sum(x * y for x, y in zip(qv, av))
        nq = sum(x * x for x in qv) ** 0.5 or 1.0
        na = sum(x * x for x in av) ** 0.5 or 1.0
        return round(dot / (nq * na), 4)
    except Exception:
        return None


def context_recall(retrieved_texts, expected):
    if not expected:
        return None
    exp = expected.strip().lower()
    if not exp:
        return None
    return 1.0 if any(exp in (t or "").lower() for t in retrieved_texts) else 0.0


def score_answer(question, answer, retrieved_texts, cites, expected, embedder, threshold=0.5):
    fh = check_faithfulness(answer, cites, threshold)
    return {"faithfulness": fh["score"], "faithfulness_unsupported": fh["unsupported"],
            "answer_relevancy": answer_relevancy(question, answer, embedder),
            "context_recall": context_recall(retrieved_texts, expected)}
