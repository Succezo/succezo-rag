"""Sentence-level faithfulness: is every claim in an answer supported
by the cited sources? Deterministic, no LLM needed.

Each answer sentence's content words are compared against each cited
chunk's content words; a sentence counts as supported when its overlap
with at least one cited chunk meets the threshold. Template lines the
synthesiser itself adds ("Based on the authorized sources:", "Derived
conclusion:") are excluded — they are framing, not claims. A derived
conclusion is therefore never scored as a claim either way; it is
reported separately by the generator, not hidden inside this score.
"""
from __future__ import annotations
import re
from common.util import tokenize, STOP


def _content_words(text):
    return {t for t in tokenize(text.lower()) if t not in STOP and len(t) >= 3}


def _sentences(answer):
    lines = []
    for ln in (answer or "").split("\n"):
        s = ln.strip()
        if not s:
            continue
        if s.startswith("Based on the authorized sources:"):
            continue
        if s.startswith("Derived conclusion:"):
            continue
        if s.lower().startswith("citations:"):
            continue
        lines.append(s)
    text = " ".join(lines)
    # Strip citation markers before splitting so "[S1]" never counts.
    text = re.sub(r"\[(S\d+)\]", " ", text)
    text = re.sub(r"\(\s*source\s+S\d+\s*\)", " ", text)
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def check_faithfulness(answer, cites, threshold=0.5):
    """cites: [{id, text}] (chunk texts). Returns score (None when the
    answer has no checkable sentences), counts, and the unsupported
    sentences verbatim so a reviewer can see exactly what failed."""
    sents = _sentences(answer)
    if not sents:
        return {"score": None, "supported": 0, "total": 0, "unsupported": [],
                "threshold": threshold, "note": "no checkable sentences"}
    cite_words = [_content_words(c.get("text", "")) for c in cites]
    supported, unsupported = 0, []
    for s in sents:
        words = _content_words(s)
        if not words:
            supported += 1
            continue
        best = max((len(words & cw) / len(words) for cw in cite_words), default=0.0)
        if best >= threshold:
            supported += 1
        else:
            unsupported.append(s)
    total = len(sents)
    return {"score": round(supported / total, 4), "supported": supported,
            "total": total, "unsupported": unsupported, "threshold": threshold}
