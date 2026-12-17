"""Schema-constrained, source-grounded graph extraction.
Rule-based baseline (deterministic, no LLM hallucination): capitalized phrases +
ontology patterns. LLM extraction is an optional adapter (see graph/llm_extract.py
contract) — its output is validated against the ontology and always linked to a chunk.
Deduplication is conservative: exact normalized (tenant, type, name) only; aliases
are admin-provided, never auto-merged on fuzzy similarity."""
from __future__ import annotations
import re, json
from common.util import new_id, now_iso, normalize_entity
ORG_SUFFIX = r"(?:Inc|LLC|Ltd|Corp|Corporation|Company|Group|Holdings)"
CAP = r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3}"
def extract_entities(text, cfg=None):
    ents=[]
    for m in re.finditer(rf"\b({CAP}\s+{ORG_SUFFIX}\b)", text): ents.append(("Organization", m.group(1)))
    for m in re.finditer(r"\b([A-Z][a-z]+ [A-Z][a-z]+)\b", text):
        name=m.group(1)
        if name not in [e[1] for e in ents]: ents.append(("Person", name))
    # admin-configured custom patterns: [{"type": "Product", "regex": "..."}] — group 1 is the entity
    if cfg:
        for pat in cfg["graph"].get("custom_patterns", []):
            try:
                for m in re.finditer(pat["regex"], text):
                    ents.append((pat["type"], m.group(1)))
            except Exception: continue
        # alias map: canonical name <- alias (applied at storage time via normalized match)
        # ontology filter: drop types not in the configured ontology
        ont=set(cfg["graph"].get("ontology", []))
        if ont: ents=[e for e in ents if e[0] in ont]
    # single capitalized concepts in headings style are left to ontology config; keep conservative
    seen=set(); out=[]
    for t,n in ents:
        key=(t,normalize_entity(n).lower())
        if key in seen or len(n)<3: continue
        seen.add(key); out.append((t,n))
    return out
def extract_facts(store, cfg, tenant_id, chunk_rows):
    now=now_iso()
    for ch in chunk_rows:
        text=ch["text_content"]; ents=extract_entities(text, cfg)
        ent_ids={}
        for typ,name in ents:
            norm=normalize_entity(name).lower()
            row=store.query_one("SELECT * FROM entities WHERE tenant_id=? AND normalized=? AND type=?", (tenant_id,norm,typ))
            if row: eid=row["id"]
            else:
                # Audit 3, P2-12: SELECT-then-INSERT raced across processes
                # (both miss, second INSERT violates UNIQUE and rolls the
                # whole ingest back). INSERT OR IGNORE + reselect instead.
                eid=new_id("ENT")
                store.execute("INSERT OR IGNORE INTO entities VALUES(?,?,?,?,?,?,?)", (eid,tenant_id,name,norm,typ,json.dumps([]),now))
                row=store.query_one("SELECT * FROM entities WHERE tenant_id=? AND normalized=? AND type=?", (tenant_id,norm,typ))
                eid=row["id"] if row else eid
            ent_ids[name]=eid
        # relationship: co-occurrence in same chunk = MENTIONS / CO_OCCURS, confidence 0.6
        # plus explicit patterns: "X acquired Y", "X launched Y", "X reported Y"
        pairs=[]
        for a in ents:
            for b in ents:
                if a!=b: pairs.append((a,b,"CO_OCCURS_WITH",cfg["graph"].get("cooccurrence_confidence",0.6)))
        for m in re.finditer(rf"({CAP})\s+(acquired|launched|reported|announced)\s+({CAP})", text):
            pairs.append((("Organization",m.group(1)),("Organization",m.group(3)),m.group(2).upper(),0.75))
        for (ta,na),(tb,nb),pred,conf in pairs:
            if conf < cfg["graph"]["min_confidence"]: continue
            if cfg["graph"].get("relation_types") and pred not in cfg["graph"]["relation_types"]: continue
            sid=ent_ids.get(na); oid=ent_ids.get(nb)
            if not sid or not oid or sid==oid: continue
            # Audit 3, P2-12: same natural key from a second chunk (or a
            # second process) must attach a new source to the same fact,
            # not duplicate the fact. INSERT OR IGNORE on the natural
            # unique index + reselect + OR IGNORE source row.
            fid=new_id("FAC")
            store.execute("INSERT OR IGNORE INTO facts VALUES(?,?,?,?,?,?,?,?,?,?)", (fid,tenant_id,sid,pred,oid,"",conf,None,None,now))
            row=store.query_one("SELECT id FROM facts WHERE tenant_id=? AND subject_id=? AND predicate=? AND object_id=?", (tenant_id,sid,pred,oid))
            fid=row["id"] if row else fid
            store.execute("INSERT OR IGNORE INTO fact_sources VALUES(?,?)", (fid,ch["id"]))
    # invalidate global summaries for this tenant (they must regenerate)
    store.execute("UPDATE summaries SET valid=0 WHERE tenant_id=? AND scope='global'", (tenant_id,))
