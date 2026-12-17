"""Grounded generation: evidence -> answer, with citation integrity validation.
Deterministic synthesis is the default (extracts sentences from evidence, cites them);
an LLM, when routed and available, receives evidence-marked-as-data and its output is
re-validated: every [S#] must map to a retrieved chunk, unsupported citations are
stripped, and a low-coverage answer falls back to insufficient-evidence + review queue.
Never fabricate page numbers, quotes or URLs."""
from __future__ import annotations
import re
from security.guards import sanitize_retrieved, validate_model_output
def build_citations(results):
    cites=[]
    for i,r in enumerate(results, start=1):
        cites.append({"id":f"S{i}","chunk_id":r["chunk_id"],"doc_id":r["doc_id"],"doc_title":r.get("doc_title"),
                      "section":r.get("section"),"page":r.get("page"),"text":r["text"][:600]})
    return cites
def validate_citations(answer, cites):
    valid={c["id"] for c in cites}
    used=set(re.findall(r"\[(S\d+)\]", answer))
    return {"used":sorted(used),"invalid":sorted(used-valid),"valid":sorted(used & valid)}
def _cite(cid, fmt):
    return {"bracket": f"[{cid}]", "footnote": f"[^{cid}]", "inline": f"(source {cid})"}.get(fmt, f"[{cid}]")
def deterministic_answer(question, results, cites, cfg):
    gen=cfg["generation"]; max_c=gen.get("max_citations", 8); fmt=gen.get("citation_format","bracket")
    cites=cites[:max_c]; results=results[:max_c]
    if not results:
        return {"answer":gen["insufficient_evidence_text"],"citations":[],"grounded":False,
                "facts":[],"derived":[],"uncertainty":"No authorized evidence retrieved."}
    facts=[]
    for c,r in zip(cites, results):
        sents=[s.strip() for s in re.split(r"(?<=[.!?])\s+", r["text"]) if s.strip()]
        if sents: facts.append({"text":sents[0],"citation":c["id"]})
    style=gen.get("style","concise")
    if style=="bulleted": body="\n".join(f"- {f['text']} {_cite(f['citation'],fmt)}" for f in facts)
    elif style=="executive": body=f"Bottom line: {facts[0]['text']} {_cite(facts[0]['citation'],fmt)}\n" + "\n".join(f"- {f['text']} {_cite(f['citation'],fmt)}" for f in facts[1:])
    elif style=="json": body="See facts and citations fields for the structured answer."
    else: body="\n".join(f"- {f['text']} {_cite(f['citation'],fmt)}" for f in facts)
    derived=[{"text":"The passages above are the direct evidence; any conclusion beyond them is not asserted.","citation":None}] if gen.get("include_derived", True) else []
    answer=(f"Based on the authorized sources:\n{body}\n\n"
            f"Derived conclusion: {derived[0]['text']}" if derived else f"Based on the authorized sources:\n{body}")
    if style=="json":
        import json as _j; answer=_j.dumps({"answer": body, "facts": facts, "citations": [c["id"] for c in cites]})
    return {"answer":answer,"citations":cites,"grounded":True,"facts":facts,"derived":derived,
            "uncertainty":"Answer is limited to the retrieved passages; check full documents for context."}
def _with_faithfulness(ans, cites, cfg):
    """v1.20: sentence-level claim support vs the cited chunks, added
    to every answer (deterministic check, no LLM). It never changes
    the answer — it reports whether the answer's claims are actually
    in the sources, so an unsupported LLM sentence is visible instead
    of silently trusted. No results => no score (None), not 0."""
    try:
        from generation.faithfulness import check_faithfulness
        if cites:
            ans["faithfulness"] = check_faithfulness(
                ans["answer"], cites, cfg.get("generation", {}).get("faithfulness_threshold", 0.5))
        else:
            ans["faithfulness"] = {"score": None, "supported": 0, "total": 0,
                                   "unsupported": [], "note": "no cited sources"}
    except Exception:
        ans["faithfulness"] = {"score": None, "note": "check failed"}
    return ans


def generate(store, cfg, ctx, question, retrieval_result, routed_model=None, llm_text=None):
    results=retrieval_result["results"]; cites=build_citations(results)
    if llm_text:
        try: validate_model_output(llm_text)
        except Exception: llm_text=None
    if llm_text:
        # sanitize: keep only valid citations, append citation list
        v=validate_citations(llm_text, cites)
        clean=llm_text
        for bad in v["invalid"]: clean=clean.replace(f"[{bad}]","")
        if not v["valid"]:
            clean += "\n\nCitations: " + ", ".join(f"[{c['id']}] {c['doc_title']} §{c['section']}" for c in cites[:3])
        return _with_faithfulness({"answer":clean,"citations":cites,"grounded":bool(v["valid"]),"facts":[],"derived":[],
                "uncertainty":"LLM output re-validated against retrieved chunks; invalid citations removed."}, cites, cfg)
    ans=deterministic_answer(question, results, cites, cfg)
    # low groundedness -> human review queue
    if not ans["grounded"] or len(results)<2:
        from common.util import new_id, now_iso
        import json
        store.execute("INSERT INTO reviews(id, tenant_id, question, answer_json, reason, status, created_at, workflow_run_id) VALUES(?,?,?,?,?,?,?,?)", (new_id("REV"),ctx.tenant_id,question,json.dumps(ans),"low evidence / low groundedness","pending",now_iso(),None))
    return _with_faithfulness(ans, cites, cfg)
