"""Ingestion: validate -> parse -> canonical store -> chunk -> embed (batched, idempotent).
Content-hash idempotency: re-ingesting an unchanged document creates NO new chunks,
embeddings or facts. Same-title different-content creates a NEW document row (v1):
same-title versioning is a documented deferred item, not a version bump.
Deletion is in storage.Store.delete_document_cascade.
Audit 4, P1: the compute phases (chunking, embedding batches, chunk-link
scoring) run OUTSIDE the store transaction — the old code held the global
store lock through embedding and graph extraction, so one large ingest
serialized every other request, all tenants included. Only the inserts
(quota re-check, document/chunk/embedding/link rows, facts, audit) run
inside the transaction. Vector mirroring runs AFTER commit (a mirror
write inside the transaction could not be rolled back, so a failed
ingest left orphaned points; a failed post-commit mirror is now
reported in the response and repaired by Vector sync). Artifacts and
the S3 copy are likewise written after commit, for the same reason."""
from __future__ import annotations
import os, json
from common.util import new_id, now_iso, content_hash
from common.errors import QuotaError, RagosError
from ingestion.parsers import parse
from ingestion.cleaning import clean_text  # kept for legacy callers/tests
from ingestion.transform import (
    DEFAULT_CLEANING_OPTS, transform_document, compact_report)
from ingestion.transform_profiles import record_history
from indexing.chunking import chunk_text
from storage.store import pack_vec, unpack_vec
from graph.extract import extract_facts

def _embedding_texts(store, cfg, ctx, title, chunks):
    """Build the texts that get embedded (display text is untouched;
    only the embedding input changes). Default is the existing
    contextual prefix (title | section | text). With
    advanced.contextual_llm_enabled, the first
    contextual_llm_max_chunks chunks get a one-sentence LLM context
    instead (Anthropic-style); any failure for a chunk falls back to
    the default prefix for that chunk, never blocking the ingest.
    Returns (texts, contexts) where contexts maps chunk index to
    (context, model) for the chunk_contexts audit table."""
    contextual = cfg.get("advanced", {}).get("contextual_enabled", True)
    texts = [(f"{title} | {c['section']} | {c['text']}" if contextual and c["section"] else c["text"])
             for c in chunks]
    contexts = {}
    if cfg.get("advanced", {}).get("contextual_llm_enabled"):
        try:
            from retrieval.quality import llm_complete as _lc
            cap = cfg["advanced"].get("contextual_llm_max_chunks", 200)
            for i, c in enumerate(chunks):
                if i >= cap:
                    break
                prompt = ("Document title: " + title +
                          "\nWrite one short sentence of context that situates this passage "
                          "within the document, so it can be understood on its own. "
                          "Return ONLY that sentence.\nPassage: " + c["text"][:1500])
                text, model = _lc(store, cfg, prompt,
                                  max_tokens=cfg["advanced"].get("contextual_llm_max_tokens", 128),
                                  purpose="context", tenant_id=ctx.tenant_id, user_id=ctx.user_id)
                if text:
                    text = " ".join(text.split())[:500]
                    texts[i] = f"{text} | {c['text']}"
                    contexts[i] = (text, model)
        except Exception:
            pass
    return texts, contexts


def _apply_late_blend(embedder, vecs, full_text, weight):
    """Document-context blend (late-chunking approximation): each chunk
    vector is blended with the whole-document vector, then
    re-normalised. weight 0 returns the input untouched. True
    token-level late chunking needs a token-embedding model this
    stdlib runtime does not bundle; this is labelled as an
    approximation wherever it is reported."""
    if not weight:
        return vecs
    import math
    doc_vec = embedder.embed([full_text])[0]
    out = []
    for v in vecs:
        blended = [(1 - weight) * a + weight * b for a, b in zip(v, doc_vec)]
        n = math.sqrt(sum(x * x for x in blended)) or 1.0
        out.append([x / n for x in blended])
    return out


def _read_member_capped(z, info, per_member_cap, aggregate_remaining):
    """Read one ZIP member in chunks, enforcing the ACTUAL decompressed
    size, not just the declared file_size (a lying header must not smuggle
    a zip bomb past the per-member cap). Raises QuotaError past either cap."""
    import zipfile as _zf
    out = bytearray(); remaining_member = per_member_cap; remaining_total = aggregate_remaining
    try:
        with z.open(info) as _f:
            while True:
                _chunk = _f.read(65536)
                if not _chunk: break
                out += _chunk
                remaining_member -= len(_chunk); remaining_total -= len(_chunk)
                if remaining_member < 0: raise QuotaError("ZIP member exceeds max_upload_bytes")
                if remaining_total < 0: raise QuotaError("ZIP exceeds max_zip_total_bytes")
    except QuotaError: raise
    except Exception as _e:
        raise RagosError("bad_zip", f"cannot read ZIP member {info.filename}: {_e}", 400)
    return bytes(out)

def ingest_zip(store, cfg, embedder, artifacts_dir, ctx, data: bytes, kb_id=None, transform=None):
    """Safe ZIP ingestion: no traversal, no absolute paths, per-member size cap.
    Each member becomes its own document, preserving its folder path in the title."""
    import zipfile, io
    try: z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile: raise RagosError("bad_zip", "content is not a valid ZIP archive", 400)
    # Audit pass 3, P2-8: no member-count cap — a 25 MB ZIP of thousands
    # of tiny files meant thousands of embed + graph-extraction passes from
    # one request. Cap members (and skip the rest with an error entry).
    _members = z.infolist()
    if len(_members) > 200: raise RagosError("too_many_files", "ZIP has more than 200 members", 400)
    # Audit 4, P2: no AGGREGATE decompressed cap — 200 members x 20 MB
    # each is 4 GB of embed + graph work (under the global lock, pre-P1)
    # from a <=25 MB upload. Sum the members that would actually be
    # ingested and reject before any work when the total exceeds the
    # aggregate budget (default: 10x the single-file limit).
    _cap_total = cfg["security"].get("max_zip_total_bytes") or cfg["security"]["max_upload_bytes"] * 10
    _ingestible = []
    for info in _members:
        if info.is_dir() or info.file_size > cfg["security"]["max_upload_bytes"]: continue
        name = info.filename
        if name.startswith("/") or ".." in name.split("/"): continue
        fmt = name.rsplit(".", 1)[-1].lower() if "." in name else "txt"
        if fmt not in cfg["ingestion"].get("enabled_formats", []): continue
        _ingestible.append((info, name, fmt))
    if sum(i.file_size for i, _n, _f in _ingestible) > _cap_total:
        raise RagosError("too_large", f"ZIP decompressed total exceeds {_cap_total} bytes", 413)
    results=[]; _total_read = 0
    for info, name, fmt in _ingestible:
        try:
            _data = _read_member_capped(z, info, cfg["security"]["max_upload_bytes"], _cap_total - _total_read)
            _total_read += len(_data)
            res = ingest(store, cfg, embedder, artifacts_dir, ctx, name, fmt, _data, kb_id=kb_id, transform=transform)
            results.append({"file": name, **res})
        except Exception as e:
            results.append({"file": name, "error": str(e)[:200]})
    return {"files": results, "ingested": sum(1 for r in results if not r.get("error"))}
def tenant_bytes(store, tenant_id):
    row = store.query_one("SELECT COALESCE(SUM(size_bytes),0) s FROM documents WHERE tenant_id=?", (tenant_id,))
    return row["s"] if row else 0

def _same_source(incoming, candidate):
    """v1.21 no-conflict rule for VERSIONING (different content):
    a new version only chains onto a previous document from the
    SAME source (same connector_id + connector_key), or, for a
    manual ingest, onto a document with no connector owner. Without
    this, HubSpot "Acme" and Salesforce "Acme" would chain as
    versions of each other. Byte-identical content is NOT scoped
    here: UNIQUE(tenant_id, title, content_hash) makes it one row
    by schema design (see the dedup lookup below)."""
    if incoming.get("connector_id"):
        return (candidate.get("connector_id") == incoming.get("connector_id")
                and candidate.get("connector_key") == incoming.get("connector_key"))
    return not candidate.get("connector_id")


def ingest(store, cfg, embedder, artifacts_dir, ctx, title, fmt, data: bytes, metadata=None, acl_roles=None, acl_users=None, source_uri="", kb_id=None, chunk_method=None, delimiter=None, transform=None):
    # transform: {"profile": {"name": str, "version": int} | None,
    #           "options": dict | None} — already resolved by the
    # caller (server resolves a named profile + body overrides into
    # a complete option set). When None, the effective config's
    # cleaning section is used, exactly as before v1.18.
    # chunk_method: per-document override (RAGFlow-style per-doc chunk template);
    # falls back to cfg chunking.strategy, which itself may come from the KB config.
    ctx.check("upload")
    if fmt.lower() not in cfg["ingestion"].get("enabled_formats", ["txt"]): raise RagosError("format_disabled", f"format disabled in ingestion.enabled_formats: {fmt}", 400)
    if len(data) > cfg["security"]["max_upload_bytes"]: raise QuotaError("upload exceeds max_upload_bytes")
    if tenant_bytes(store, ctx.tenant_id) + len(data) > cfg["storage"]["per_tenant_bytes"]: raise QuotaError("tenant quota exceeded")
    raw_text = parse(fmt, data)
    _mm = None
    if fmt.lower() in ("png", "jpg", "jpeg", "webp", "gif"):
        from ingestion.multimodal import ocr_image, vision_describe
        if cfg.get("multimodal", {}).get("ocr_enabled"): _mm = ocr_image(data, cfg)
        elif cfg.get("multimodal", {}).get("vision_enabled"): _mm = vision_describe(data, fmt, cfg)
        else: _mm = {"status": "no_provider_configured"}
        if _mm.get("status") == "ok": raw_text = "[OCR/vision extraction]\n" + _mm["text"]
    elif fmt.lower() in ("mp3", "wav", "ogg", "mp4", "webm"):
        from ingestion.multimodal import transcribe_audio
        _mm = transcribe_audio(data, fmt, cfg)
        if _mm.get("status") == "ok": raw_text = "[Transcription]\n" + _mm["text"]
    # v1.18 transform stage: the staged ETL pipeline (normalize,
    # structure, boilerplate, filter, dedup, redact) + enrichment +
    # quality score. The effective config's cleaning section is the
    # base; a resolved transform (named profile + body overrides)
    # replaces it wholesale — the caller already merged profile
    # options over the defaults, so the set is always complete.
    # Stored-config keys are filtered to known options (a stale key
    # in an old tenant profile must not 400 a new ingest); API input
    # is validated strictly at the route instead.
    _copts = {k: v for k, v in (cfg.get("cleaning") or {}).items() if k in DEFAULT_CLEANING_OPTS}
    if cfg.get("ingestion", {}).get("redact_pii"): _copts["redact_pii"] = True
    _profile_info = None
    if transform:
        if transform.get("options") is not None:
            _copts = {k: v for k, v in transform["options"].items() if k in DEFAULT_CLEANING_OPTS}
        _profile_info = transform.get("profile")
    cleaned, transform_report = transform_document(raw_text, _copts, _profile_info)
    text = cleaned; ch = content_hash(text)
    # idempotent: same tenant+title+hash already present. This
    # lookup is deliberately NOT source-scoped: the documents table
    # carries UNIQUE(tenant_id, title, content_hash), so byte-
    # identical content is one row by schema design — scoping this
    # lookup by source 409s on the insert instead of reusing (caught
    # by test). Sources diverge on CHANGE (see the versioning scope
    # below and the sync layer's shared-row rule), not on identical
    # bytes, which are the same content no matter who delivered them.
    existing = store.query_one("SELECT * FROM documents WHERE tenant_id=? AND title=? AND content_hash=?", (ctx.tenant_id, title, ch))
    if existing:
        # Reused: report the STORED document's transform, not the
        # requested one — the chunks on disk came from the original
        # profile version, and claiming otherwise would misattribute
        # provenance.
        _em = {}
        try: _em = json.loads(existing["metadata_json"] or "{}")
        except Exception: _em = {}
        _old = _em.get("cleaning") or {}
        return {"doc_id": existing["id"], "reused": True, "chunks": 0, "version": existing["version"],
                "transform": compact_report(_old) if _old.get("quality") else None}
    # v1.20 document versioning (gated, off by default): same tenant +
    # KB + title with DIFFERENT content becomes version N+1 of the
    # previous live document instead of an unrelated row. Identical
    # content already returned reused above. The old version is
    # superseded (excluded from retrieval by the engine filter) but
    # still servable by id and listed by the versions endpoint.
    _prev = None; _prev_version = 1
    if cfg.get("ingestion", {}).get("doc_versioning_enabled"):
        for _c in store.query("SELECT * FROM documents WHERE tenant_id=? AND title=? AND (kb_id IS ? OR kb_id=?) ORDER BY created_at DESC, rowid DESC",
                              (ctx.tenant_id, title, kb_id, kb_id)):
            try: _cm = json.loads(_c["metadata_json"] or "{}")
            except Exception: _cm = {}
            if not _same_source(metadata or {}, _cm):
                continue
            if not _cm.get("superseded_by"):
                _prev = _c
                try: _prev_version = int(_cm.get("version", 1) or 1)
                except Exception: _prev_version = 1
                break
    doc_id = new_id("DOC"); now = now_iso()
    meta = dict(metadata or {}); meta["cleaning"] = transform_report
    if _prev:
        meta["version_of"] = _prev["id"]; meta["version"] = _prev_version + 1
    # The document's transform counter lives in metadata, not a new
    # column: a 16th documents column broke every positional INSERT
    # in the existing test suite (and any external tooling doing the
    # same). metadata_json is the versioned, backward-compatible home.
    meta["transform_version"] = 1
    meta["lineage"] = {"parser": fmt, "cleaning_version": transform_report["cleaning_version"],
                       "transform_version": transform_report["transform_version"],
                       "transform_profile": transform_report["profile"], "source_uri": source_uri}
    if _mm: meta["multimodal"] = {"status": _mm.get("status"), "error": _mm.get("error", "")}
    meta["chunk_method"] = chunk_method or cfg["chunking"].get("strategy", "paragraph")
    # Artifact path validation only (no I/O yet): the writes move after
    # commit, but a bad path must still fail BEFORE the document row
    # exists, never after it commits. Defense in depth (tenant_id is
    # validated at registration, but never trust a path component).
    ddir = os.path.realpath(os.path.join(artifacts_dir, ctx.tenant_id, doc_id))
    if os.path.commonpath([ddir, os.path.realpath(artifacts_dir)]) != os.path.realpath(artifacts_dir): raise RagosError("bad_tenant", "invalid tenant path", 400)
    # ---- compute phase: NO store lock held here (audit 4, P1) ----
    # Chunking, embedding and link scoring are pure compute over the
    # cleaned text. They used to run inside the transaction, so one
    # large ingest (or a slow remote embedder) serialized every other
    # request. Cost of the split: a dedup RACE (two concurrent ingests
    # of the same new document) now wastes one embedding pass before
    # the in-transaction UNIQUE check resolves it to reused; the
    # common re-ingest case still returns reused before any compute,
    # via the pre-transaction SELECT above.
    if cfg.get("advanced", {}).get("semantic_chunking"):
        from indexing.semantic import semantic_chunk_text
        chunks = semantic_chunk_text(text, embedder, max_chars=cfg["chunking"]["max_chars"])
    else:
        from indexing.chunking import CHUNK_METHODS as _CM
        _method = chunk_method or cfg["chunking"].get("strategy", "paragraph")
        if _method not in _CM: raise RagosError("validation", f"unknown chunk_method: {_method}", 400)
        chunks = chunk_text(text, cfg["chunking"]["max_chars"], cfg["chunking"]["overlap_chars"],
                            cfg["chunking"].get("min_chars", 50), _method,
                            delimiter if delimiter is not None else cfg["chunking"].get("delimiter"))
    # Embedding texts (shared helper: default title/section prefix, or
    # LLM per-chunk context when enabled) + optional late blend.
    texts, _ctxs = _embedding_texts(store, cfg, ctx, title, chunks)
    vecs = []
    for i in range(0, len(texts), 32): vecs.extend(embedder.embed(texts[i:i+32]))
    vecs = _apply_late_blend(embedder, vecs, text, cfg.get("advanced", {}).get("late_blend_weight", 0.0))
    meta["contextual_llm"] = {"enabled": bool(cfg.get("advanced", {}).get("contextual_llm_enabled")),
                              "chunks": len(_ctxs),
                              "capped": len(chunks) > cfg.get("advanced", {}).get("contextual_llm_max_chunks", 200)}
    meta["late_blend_weight"] = cfg.get("advanced", {}).get("late_blend_weight", 0.0)
    new_ids = [new_id("CHK") for _ in chunks]
    # Logical chunk-link scoring (pure compute; the INSERTs stay in the
    # transaction). Links are enrichment: a scoring failure degrades
    # to sequential links only, never blocks ingestion.
    _links_skipped = False; _scored = []
    try:
        thr = cfg.get("advanced", {}).get("chunk_link_threshold", 0.85); cap = cfg.get("advanced", {}).get("chunk_link_max_per_chunk", 5)
        existing = store.query("SELECT e.chunk_id, e.vec FROM embeddings e JOIN chunks c ON c.id=e.chunk_id WHERE c.tenant_id=? AND e.chunk_id NOT IN (SELECT id FROM chunks WHERE doc_id=?) ORDER BY c.rowid DESC LIMIT 2000", (ctx.tenant_id, doc_id))
        for cid, v in zip(new_ids, vecs):
            scored = []
            for row in existing:
                ov = unpack_vec(row["vec"]); s = sum(a*b for a, b in zip(v, ov))
                if s >= thr: scored.append((s, row["chunk_id"]))
            for s, other in sorted(scored, reverse=True)[:cap]:
                _scored.append((cid, other, round(s, 4)))
    except Exception:
        _links_skipped = True
    # ---- write phase: one transaction, inserts only ----
    _doc_conflict = False
    with store.transaction():
        # Audit 3, P2-6: the pre-transaction quota check was check-then-act
        # (two concurrent ingests could both pass and both commit over
        # quota). Re-checked here, inside the write lock, before inserting.
        if tenant_bytes(store, ctx.tenant_id) + len(data) > cfg["storage"]["per_tenant_bytes"]: raise QuotaError("tenant quota exceeded")
        try:
            store.execute("INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (doc_id, ctx.tenant_id, title, fmt, source_uri, ch, 1, len(data), now, now,
                 json.dumps(acl_roles or []), json.dumps(acl_users or []), json.dumps(meta), kb_id, ctx.user_id))
        except Exception as _ie:
            # Audit 3, P1-10/P1-15: the dedup guard was the pre-transaction
            # SELECT plus a per-route IntegrityError catch that existed
            # only on POST /documents, so ZIP/KB-import/job/MCP races
            # 500'd instead of returning reused. A UNIQUE violation on
            # the document insert is the dedup signal on EVERY path:
            # swallow it (nothing else was written yet in this tx) and
            # resolve to the existing document below.
            import sqlite3 as _sq
            if isinstance(_ie, _sq.IntegrityError): _doc_conflict = True
            else: raise
        if not _doc_conflict and _prev:
            # Supersede the previous version in the same transaction
            # as the new version's insert, so retrieval can never see
            # both versions live at once.
            try: _pm = json.loads(_prev["metadata_json"] or "{}")
            except Exception: _pm = {}
            _pm["superseded_by"] = doc_id
            store.execute("UPDATE documents SET metadata_json=? WHERE id=?", (json.dumps(_pm), _prev["id"]))
        if not _doc_conflict:
            # v1.18: transform version 1 for this document — the
            # audit trail for which profile version produced it.
            _prof = transform_report.get("profile") or {}
            record_history(store, doc_id, 1, _prof.get("name"), _prof.get("version"),
                           transform_report["options"], compact_report(transform_report), ctx.user_id)
            store.execute("INSERT INTO canonical_text VALUES(?,?)", (doc_id, text))
            for i, (c, v) in enumerate(zip(chunks, vecs)):
                cid = new_ids[i]
                store.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, doc_id, ctx.tenant_id, i, c["text"], c["section"], c["page"], c["char_start"], c["char_end"],
                     content_hash(c["text"]), embedder.name, embedder.version))
                store.execute("INSERT INTO embeddings VALUES(?,?,?,?,?)", (cid, embedder.name, embedder.version, len(v), pack_vec(v)))
                if i in _ctxs:
                    store.execute("INSERT OR REPLACE INTO chunk_contexts VALUES(?,?,?,?)",
                                  (cid, _ctxs[i][0], _ctxs[i][1], now_iso()))
            try:
                for i, cid in enumerate(new_ids):
                    if i: store.execute("INSERT OR IGNORE INTO chunk_links VALUES(?,?,?,?)", (new_ids[i-1], cid, "sequential", 1.0))
                for cid, other, s in _scored:
                    store.execute("INSERT OR IGNORE INTO chunk_links VALUES(?,?,?,?)", (cid, other, "semantic", s))
            except Exception:
                _links_skipped = True  # links are enrichment, never block ingestion
            # graph extraction (incremental, source-grounded)
            chunk_rows = store.query("SELECT * FROM chunks WHERE doc_id=?", (doc_id,))
            extract_facts(store, cfg, ctx.tenant_id, chunk_rows)
            store.audit(ctx.tenant_id, ctx.user_id, "ingest", doc_id, f"{len(chunks)} chunks")
    if _doc_conflict:
        _ex = store.query_one("SELECT * FROM documents WHERE tenant_id=? AND title=? AND content_hash=?", (ctx.tenant_id, title, ch))
        if _ex: return {"doc_id": _ex["id"], "reused": True, "chunks": 0, "version": _ex["version"]}
        raise RagosError("conflict", "document insert conflicted but no matching document found", 409)
    # ---- post-commit phase: mirrors and artifacts (audit 4, P2) ----
    # A mirror write inside the transaction could not be rolled back,
    # so a failed ingest left orphaned points (and a failed mirror
    # aborted an otherwise good ingest). Mirrors now run after commit:
    # SQLite is the source of truth for retrieval, the mirror is a
    # scale-out copy, a failure is flagged in the response + logged,
    # and Vector sync repairs the drift. Same for the artifact files:
    # the document is fully retrievable without them (canonical_text
    # holds the text); a failed artifact write is flagged, not silent.
    _mirror_failed = False
    if vecs:
        _vs = None
        try:
            from storage.vector import vector_store_for as _vsf; _vs = _vsf(cfg)
        except Exception: _vs = None
        if _vs is not None:
            try:
                _vs.ensure_collection(len(vecs[0]))
                _vs.upsert([(cid, list(v), ctx.tenant_id, doc_id) for cid, v in zip(new_ids, vecs)])
            except Exception as _ve:
                import sys as _sys; _sys.stderr.write(f"vector mirror failed for doc {doc_id}: {_ve}\n")
                _mirror_failed = True
    _artifact_failed = False
    try:
        os.makedirs(ddir, exist_ok=True)
        with open(os.path.join(ddir, "original.bin"), "wb") as f: f.write(data)
    except Exception as _ae:
        import sys as _sys; _sys.stderr.write(f"artifact write failed for doc {doc_id}: {_ae}\n")
        _artifact_failed = True
    try:
        from storage.object import s3_for as _s3f
        _s3 = _s3f(cfg)
        if _s3 is not None:
            _s3.put(f"{ctx.tenant_id}/{doc_id}/original.bin", data)
            with open(os.path.join(ddir, "original.s3"), "w") as _pf: _pf.write(f"{cfg['storage']['s3_endpoint']}/{cfg['storage']['s3_bucket']}/{ctx.tenant_id}/{doc_id}/original.bin")
    except Exception as _e:
        import sys as _sys; _sys.stderr.write(f"S3 artifact write failed for doc {doc_id}: {_e}\n")
        _artifact_failed = True
    store.metric_add("documents_ingested"); store.metric_add("chunks_created", len(chunks))
    # Cache invalidation: new content must not hide behind a cached retrieval.
    # Best effort (TTL bounds any failure); a flush error never fails ingest.
    try:
        from storage.cache import redis_for as _rf2
        _rc = _rf2(cfg)
        if _rc is not None: _rc.scan_delete(f"ragos:{ctx.tenant_id}:")
    except Exception: pass
    _out = {"doc_id": doc_id, "reused": False, "chunks": len(chunks), "version": 1,
            "transform": compact_report(transform_report)}
    if _prev:
        _out["version"] = meta.get("version", 1); _out["version_of"] = _prev["id"]
    if _links_skipped: _out["links_skipped"] = True
    if _mirror_failed: _out["vector_mirror_failed"] = True
    if _artifact_failed: _out["artifact_failed"] = True
    # Enterprise pack (v1.15): webhooks fire here — the single point
    # every ingest path (text, file, URL, ZIP, job, demo) flows through.
    # Best effort by design: dispatch never raises, so it can never
    # fail an ingest that already succeeded.
    try:
        from administration.enterprise import dispatch as _disp
        _disp(store, ctx.tenant_id, "document_ingested",
              {"doc_id": doc_id, "title": title, "format": fmt, "chunks": len(chunks)})
    except Exception: pass
    return _out


def retransform(store, cfg, embedder, artifacts_dir, ctx, doc_id, transform):
    """Re-run the transform stage for an existing document, in place
    (v1.18). The original artifact is the source of truth, so a
    retransform is repeatable; the previous chunks are replaced, the
    document's transform_version increments, and the run is appended
    to transform_history. Rollback is this same function run with a
    recorded history version's options — deterministic, so it
    reproduces the chunks; history is never rewritten.

    Refuses with 409 when user-generated content references the
    current chunks (feedback, annotations, curated citations, valid
    summaries): replacing chunk ids would orphan that content, and
    silently destroying it is worse than refusing. The response
    names the blockers so the caller can decide (delete the
    feedback/annotation first, or ingest a fresh copy instead).
    transform: {"profile": {"name","version"}|None, "options": dict}."""
    ctx.check("upload")
    doc = store.query_one("SELECT * FROM documents WHERE id=? AND tenant_id=?", (doc_id, ctx.tenant_id))
    if not doc:
        raise RagosError("not_found", "document not found", 404)
    old_ids = [r["id"] for r in store.query("SELECT id FROM chunks WHERE doc_id=?", (doc_id,))]
    blockers = {}
    if old_ids:
        for _i in range(0, len(old_ids), 500):
            _batch = old_ids[_i:_i + 500]; _ph = ",".join("?" * len(_batch))
            _fb = store.query_one(f"SELECT COUNT(*) c FROM feedback WHERE chunk_id IN ({_ph})", tuple(_batch))
            _an = store.query_one(f"SELECT COUNT(*) c FROM chunk_annotations WHERE chunk_id IN ({_ph})", tuple(_batch))
            blockers["feedback"] = blockers.get("feedback", 0) + (_fb["c"] if _fb else 0)
            blockers["annotations"] = blockers.get("annotations", 0) + (_an["c"] if _an else 0)
        _dead = {doc_id} | set(old_ids)
        _cur = 0
        for _ca in store.query("SELECT citations_json FROM curated_answers WHERE tenant_id=?", (ctx.tenant_id,)):
            if any(_d in (_ca["citations_json"] or "") for _d in _dead):
                _cur += 1
        blockers["curated_answers"] = _cur
        _sum = 0
        for s in store.query("SELECT source_chunk_ids FROM summaries WHERE tenant_id=? AND valid=1", (ctx.tenant_id,)):
            try: _ids = json.loads(s["source_chunk_ids"] or "[]")
            except Exception: _ids = []
            if _ids and set(_ids).intersection(old_ids):
                _sum += 1
        blockers["summaries"] = _sum
    blockers = {k: v for k, v in blockers.items() if v}
    if blockers:
        raise RagosError("conflict",
                         "document has user content bound to its current chunks; "
                         "retransform would orphan it: " + ", ".join(f"{k}={v}" for k, v in blockers.items()),
                         409)
    # Source text: the retained original artifact, re-parsed. Media
    # documents (OCR/transcription) cannot be re-parsed from bytes,
    # so fall back to the cleaned canonical text and say so.
    raw_text, source = "", "canonical_text"
    try:
        with open(os.path.join(os.path.realpath(os.path.join(artifacts_dir, ctx.tenant_id, doc_id)),
                                "original.bin"), "rb") as _f:
            _parsed = parse(doc["format"], _f.read())
        if _parsed and _parsed.strip():
            raw_text, source = _parsed, "artifact"
    except Exception:
        pass
    if not raw_text:
        _ct = store.query_one("SELECT text_content FROM canonical_text WHERE doc_id=?", (doc_id,))
        raw_text = _ct["text_content"] if _ct else ""
    if not raw_text.strip():
        raise RagosError("conflict", "nothing to retransform: no artifact and no canonical text", 409)
    _copts = {k: v for k, v in (transform.get("options") or {}).items() if k in DEFAULT_CLEANING_OPTS}
    cleaned, report = transform_document(raw_text, _copts, transform.get("profile"))
    meta = json.loads(doc["metadata_json"] or "{}")
    _method = meta.get("chunk_method") or cfg["chunking"].get("strategy", "paragraph")
    if cfg.get("advanced", {}).get("semantic_chunking"):
        from indexing.semantic import semantic_chunk_text
        chunks = semantic_chunk_text(cleaned, embedder, max_chars=cfg["chunking"]["max_chars"])
    else:
        from indexing.chunking import CHUNK_METHODS as _CM
        if _method not in _CM:
            raise RagosError("validation", f"unknown chunk_method: {_method}", 400)
        chunks = chunk_text(cleaned, cfg["chunking"]["max_chars"], cfg["chunking"]["overlap_chars"],
                            cfg["chunking"].get("min_chars", 50), _method, cfg["chunking"].get("delimiter"))
    texts, _ctxs = _embedding_texts(store, cfg, ctx, doc["title"], chunks)
    vecs = []
    for i in range(0, len(texts), 32):
        vecs.extend(embedder.embed(texts[i:i + 32]))
    vecs = _apply_late_blend(embedder, vecs, cleaned, cfg.get("advanced", {}).get("late_blend_weight", 0.0))
    new_ids = [new_id("CHK") for _ in chunks]
    # Semantic link scoring against OTHER documents (this doc's old
    # chunks are excluded by the doc_id subquery, as in ingest).
    _scored = []
    try:
        thr = cfg.get("advanced", {}).get("chunk_link_threshold", 0.85)
        cap = cfg.get("advanced", {}).get("chunk_link_max_per_chunk", 5)
        existing = store.query("SELECT e.chunk_id, e.vec FROM embeddings e JOIN chunks c ON c.id=e.chunk_id WHERE c.tenant_id=? AND e.chunk_id NOT IN (SELECT id FROM chunks WHERE doc_id=?) ORDER BY c.rowid DESC LIMIT 2000", (ctx.tenant_id, doc_id))
        for cid, v in zip(new_ids, vecs):
            scored = []
            for row in existing:
                ov = unpack_vec(row["vec"]); s = sum(a * b for a, b in zip(v, ov))
                if s >= thr:
                    scored.append((s, row["chunk_id"]))
            for s, other in sorted(scored, reverse=True)[:cap]:
                _scored.append((cid, other, round(s, 4)))
    except Exception:
        pass
    # The transform counter lives in metadata (see ingest): reading a
    # dedicated column would break positional INSERTs elsewhere.
    # NOTE: "transform_version" in sqlite3.Row checks VALUES, not
    # keys — never use `in` for column presence on Row objects.
    _doc_meta = json.loads(doc["metadata_json"] or "{}")
    old_version = _doc_meta.get("transform_version", 1) or 1
    new_version = old_version + 1
    with store.transaction():
        for _i in range(0, len(old_ids), 500):
            _batch = old_ids[_i:_i + 500]; _ph = ",".join("?" * len(_batch))
            store.execute(f"DELETE FROM embeddings WHERE chunk_id IN ({_ph})", tuple(_batch))
            store.execute(f"DELETE FROM fact_sources WHERE chunk_id IN ({_ph})", tuple(_batch))
            store.execute(f"DELETE FROM chunk_links WHERE chunk_a IN ({_ph}) OR chunk_b IN ({_ph})",
                          tuple(_batch) + tuple(_batch))
            store.execute(f"DELETE FROM chunk_contexts WHERE chunk_id IN ({_ph})", tuple(_batch))
            store.execute(f"DELETE FROM chunks WHERE id IN ({_ph})", tuple(_batch))
        store.execute("DELETE FROM facts WHERE tenant_id=? AND id NOT IN (SELECT fact_id FROM fact_sources)",
                      (ctx.tenant_id,))
        meta["cleaning"] = report
        meta["transform_version"] = new_version
        meta["lineage"] = {**(meta.get("lineage") or {}), "transform_version": report["transform_version"],
                           "transform_profile": report["profile"]}
        meta["chunk_method"] = _method
        meta["contextual_llm"] = {"enabled": bool(cfg.get("advanced", {}).get("contextual_llm_enabled")),
                                  "chunks": len(_ctxs),
                                  "capped": len(chunks) > cfg.get("advanced", {}).get("contextual_llm_max_chunks", 200)}
        meta["late_blend_weight"] = cfg.get("advanced", {}).get("late_blend_weight", 0.0)
        store.execute("UPDATE documents SET content_hash=?, updated_at=?, metadata_json=? WHERE id=?",
                      (content_hash(cleaned), now_iso(), json.dumps(meta), doc_id))
        store.execute("UPDATE canonical_text SET text_content=? WHERE doc_id=?", (cleaned, doc_id))
        for i, (c, v) in enumerate(zip(chunks, vecs)):
            cid = new_ids[i]
            store.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                          (cid, doc_id, ctx.tenant_id, i, c["text"], c["section"], c["page"], c["char_start"],
                           c["char_end"], content_hash(c["text"]), embedder.name, embedder.version))
            store.execute("INSERT INTO embeddings VALUES(?,?,?,?,?)",
                          (cid, embedder.name, embedder.version, len(v), pack_vec(v)))
            if i in _ctxs:
                store.execute("INSERT OR REPLACE INTO chunk_contexts VALUES(?,?,?,?)",
                              (cid, _ctxs[i][0], _ctxs[i][1], now_iso()))
        for i, cid in enumerate(new_ids):
            if i:
                store.execute("INSERT OR IGNORE INTO chunk_links VALUES(?,?,?,?)",
                              (new_ids[i - 1], cid, "sequential", 1.0))
        for cid, other, s in _scored:
            store.execute("INSERT OR IGNORE INTO chunk_links VALUES(?,?,?,?)", (cid, other, "semantic", s))
        chunk_rows = store.query("SELECT * FROM chunks WHERE doc_id=?", (doc_id,))
        extract_facts(store, cfg, ctx.tenant_id, chunk_rows)
        store.execute("DELETE FROM entities WHERE tenant_id=? AND id NOT IN (SELECT subject_id FROM facts UNION SELECT object_id FROM facts)",
                      (ctx.tenant_id,))
        _prof = report.get("profile") or {}
        record_history(store, doc_id, new_version, _prof.get("name"), _prof.get("version"),
                       report["options"], compact_report(report), ctx.user_id)
        store.audit(ctx.tenant_id, ctx.user_id, "retransform", doc_id,
                    f"transform v{new_version} ({len(chunks)} chunks)")
    # Post-commit: mirror the new vectors (delete old points first),
    # flush retrieval cache, best-effort like ingest.
    _mirror_failed = False
    try:
        from storage.vector import vector_store_for as _vsf, delete_mirror_for_doc as _dmf
        _dmf(cfg, ctx.tenant_id, doc_id)
        _vs = _vsf(cfg)
        if _vs is not None and vecs:
            _vs.ensure_collection(len(vecs[0]))
            _vs.upsert([(cid, list(v), ctx.tenant_id, doc_id) for cid, v in zip(new_ids, vecs)])
    except Exception as _ve:
        import sys as _sys
        _sys.stderr.write(f"vector mirror failed for retransform {doc_id}: {_ve}\n")
        _mirror_failed = True
    try:
        from storage.cache import redis_for as _rf2
        _rc = _rf2(cfg)
        if _rc is not None:
            _rc.scan_delete(f"ragos:{ctx.tenant_id}:")
    except Exception:
        pass
    out = {"doc_id": doc_id, "transform_version": new_version, "previous_version": old_version,
           "chunks": len(chunks), "source": source, "links_dropped": len(old_ids),
           "transform": compact_report(report)}
    if _mirror_failed:
        out["vector_mirror_failed"] = True
    return out
