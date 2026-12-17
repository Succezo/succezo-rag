"""Validated, versioned configuration — every vertical is configurable, no source edit
needed for routine changes. Precedence: global < tenant < project; per-request overrides
(see apply_overrides) sit above project but below the security floor.
Security policy always wins over convenience settings (enforced in administration/)."""
from __future__ import annotations
import json, os, copy

DEFAULTS = {
  "version": 3,
  # --- RETRIEVAL vertical ---
  "retrieval": {"strategy": "hybrid", "top_k": 8, "candidate_multiplier": 3, "rrf_k": 60,
    "fusion_method": "rrf_weighted", "lexical_weight": 0.5, "dense_weight": 0.5,
    "bm25_k1": 1.2, "bm25_b": 0.75, "rerank": True, "rerank_base_weight": 0.6,
    "rerank_coverage_weight": 0.35, "rerank_freshness_weight": 0.05, "freshness_half_life_days": 365,
    "dedup": True, "diversify": True, "max_per_doc": 2, "min_score": 0.0,
    "graph_enabled": True, "graph_max_hops": 2, "query_rewrite": True,
    "synonyms": {"revenue": "revenue income sales", "cost": "cost expense expenditure"},
    "decompose": True, "feedback_boost": 0.1, "temporal_ranking": True, "version_aware": True,
    "exact_first": True, "filters": {"doc_id": None, "section": None, "format": None, "date_from": None, "date_to": None},
    # v1.20, all off by default (no behaviour change unless enabled):
    # hyde_enabled / llm_rewrite_enabled need a routed LLM, else they
    # silently fall back to the deterministic path (never an error).
    "hyde_enabled": False, "hyde_max_tokens": 256, "llm_rewrite_enabled": False,
    "diversify_mode": "cap", "mmr_lambda": 0.5,
    "semantic_cache_enabled": False, "semantic_cache_threshold": 0.95, "semantic_cache_ttl_seconds": 86400},
  "profiles": {
    "general":   {"lexical_weight": 0.5, "dense_weight": 0.5, "freshness_weight": 0.05},
    "financial": {"lexical_weight": 0.65, "dense_weight": 0.35, "freshness_weight": 0.15},
    "technical": {"lexical_weight": 0.6, "dense_weight": 0.4, "freshness_weight": 0.05},
    "business":  {"lexical_weight": 0.55, "dense_weight": 0.45, "freshness_weight": 0.10},
    "legal":     {"lexical_weight": 0.75, "dense_weight": 0.25, "freshness_weight": 0.05},
    "medical":   {"lexical_weight": 0.6, "dense_weight": 0.4, "freshness_weight": 0.10},
    "code":      {"lexical_weight": 0.7, "dense_weight": 0.3, "freshness_weight": 0.05},
    "recall":    {"lexical_weight": 0.5, "dense_weight": 0.5, "freshness_weight": 0.0},
    "precision": {"lexical_weight": 0.6, "dense_weight": 0.4, "freshness_weight": 0.05},
  },
  # --- CHUNKING / INGESTION verticals ---
  "chunking": {"strategy": "paragraph", "max_chars": 1200, "overlap_chars": 150, "min_chars": 50,
    "preserve_headings": True, "page_size_chars": 3000, "split_tables": True, "delimiter": None},
  "ingestion": {"enabled_formats": ["txt", "md", "html", "json", "jsonl", "csv", "pdf", "docx", "xlsx", "pptx", "epub", "eml", "xml", "yaml", "yml", "sql", "py", "js", "ts", "java", "go", "rs", "sh", "log", "png", "jpg", "jpeg", "webp", "mp3", "wav", "mp4", "mov"],
    "ocr_enabled": False, "ocr_language": "eng", "retry_attempts": 3, "backoff_seconds": 2,
    "concurrency": 4, "preserve_original": True, "extract_metadata": True, "dedup_enabled": True,
    "versioning": "hash", "max_batch_chars": 100000, "redact_pii": False,
    # v1.20, off by default: same-title document versioning. When on, an
    # ingest whose title matches a live document in the same tenant and
    # KB (with different content — identical content still takes the
    # existing dedup/reused path) becomes version N+1 linked to it, and
    # the old version stops appearing in retrieval (detail by id still
    # serves it). When off, behaviour is exactly as before.
    "doc_versioning_enabled": False},
  # v1.20: estimated LLM cost attribution. Prices are per 1M tokens and
  # admin-editable; token counts are provider-reported where the adapter
  # returns usage, otherwise estimated as chars/4 and labelled estimated.
  "llm_pricing": {},
  # --- EMBEDDING vertical ---
  "embedding": {"provider": "deterministic", "model": "deterministic-hash-v1", "version": "1", "dim": 384,
    "precision": "fp32", "batch_size": 32, "normalize": True,
    "ollama_base_url": "", "openai_base_url": "", "truncate_dim": None},
  # --- GRAPH vertical ---
  "graph": {"ontology": ["Person", "Organization", "Product", "Location", "Concept", "Event"],
    "relation_types": ["CO_OCCURS_WITH", "ACQUIRED", "LAUNCHED", "REPORTED", "ANNOUNCED", "PART_OF", "WORKS_FOR"],
    "custom_patterns": [], "alias_map": {}, "neo4j_url": "", "neo4j_database": "neo4j", "max_hops": 2, "max_neighbors": 20, "min_confidence": 0.5,
    "cooccurrence_confidence": 0.6, "community_algorithm": "components", "community_min_size": 2,
    "summary_enabled": True, "summary_max_chars": 2000, "temporal_enabled": True, "stale_days": 365},
  # --- GENERATION vertical ---
  "generation": {"style": "concise", "max_tokens": 1024, "temperature": 0.2, "top_p": 0.9,
    "max_citations": 8, "citation_format": "bracket", "require_citations": True,
    "groundedness_threshold": 0.5, "answer_language": "en", "structured_json": False,
    "include_derived": True, "include_uncertainty": True,
    "insufficient_evidence_text": "Insufficient evidence in the authorized sources to answer this reliably.",
    # v1.20: sentence-level claim support vs cited sources (deterministic,
    # no LLM needed). faithfulness_threshold is the content-word overlap
    # a sentence needs with at least one cited chunk to count as supported.
    "faithfulness_threshold": 0.5},
  "styles": {"concise": "Answer briefly, citing each fact.",
    "detailed": "Answer thoroughly with context and citations.",
    "bulleted": "Answer as bullet points, each cited.",
    "executive": "Lead with the bottom line, then supporting evidence.",
    "technical": "Answer precisely with definitions and citations.",
    "json": "Return a JSON object with answer, facts and citations."},
  # --- ROUTING / PROVIDERS vertical ---
  "routing": {"mode": "local-first", "fallback_enabled": True, "max_fallbacks": 3,
    "circuit_breaker_failures": 3, "circuit_breaker_seconds": 60, "timeout_seconds": 60,
    "concurrency": 8, "cost_cap_per_query": None, "role_models": {},
    "role_modes": {}, "per_role_timeout": {}},
  "providers": {"allowlist": [], "denylist": [], "default_timeout_seconds": 30, "retries": 1,
    "health_check_interval_seconds": 300, "discovery_schedule": "manual"},
  "providers_allowlist": [], "providers_denylist": [],
  # --- SECURITY vertical ---
  "security": {"local_only_default": False, "allow_remote": True, "allow_mcp_stdio_commands": False, "max_upload_bytes": 20_000_000,
    "require_auth": True, "audit_enabled": True, "audit_retention_days": 365,
    "password_min_length": 8, "token_ttl_seconds": 86400, "ssrf_allowlist": None,
    "injection_strictness": "balanced", "rate_per_role": {"admin": 300, "contributor": 120, "viewer": 60},
    "session_expiry_seconds": 86400, "require_acl": False},
  # --- STORAGE vertical ---
  "storage": {"total_budget_bytes": 10_000_000_000, "per_tenant_bytes": 2_000_000_000,
    "cache_ttl_seconds": 3600, "cache_max_items": 1000, "retain_originals": True,
    "retention_days_originals": None, "retention_days_summaries": 365,
    "embedding_precision": "fp32", "index_concurrency": 4, "temp_limit_bytes": 500_000_000,
    "cleanup_policy": "orphans_only", "compression": False, "vector_store": "sqlite", "qdrant_url": "", "qdrant_collection": "ragos_chunks", "pg_dsn": "", "cache_enabled": False, "redis_url": "", "object_store": False, "s3_endpoint": "", "s3_bucket": "", "s3_region": "us-east-1"},
  "smtp": {"host": "", "port": 587, "tls": True, "username": "", "from": ""},
  "oidc": {"issuer": "", "client_id": "", "redirect_uri": "", "tenant": "default"},
  "limits": {"rate_per_minute": 120, "concurrency": 8, "timeout_seconds": 60,
    "max_query_chars": 4000, "max_results": 50, "max_ingest_batch": 20},
  # --- SESSIONS / REVIEW / WORKFLOWS verticals ---
  "sessions": {"memory_enabled_default": False, "memory_retention_days": 90, "history_max_messages": 50,
    "review_threshold": 0.5, "review_required_for": ["low_evidence"], "approval_stages": []},
  "workflows": {"default_pipeline": ["rewrite", "retrieve", "graph", "rerank", "generate"],
    "approval_required": False, "max_steps": 10, "custom_pipelines": {}},
  # --- JOBS vertical (audit 4, P1) ---
  # Wall-clock bound for one job execution. A job that exceeds it is
  # marked failed (guarded so a late completion cannot overwrite the
  # verdict); the worker thread itself cannot be killed, so its late
  # effects may still land — see jobs/worker.py. Non-positive values
  # fall back to the default at runtime.
  "jobs": {"max_job_seconds": 1800},
  # --- OBSERVABILITY / EVAL vertical ---
  "observability": {"metrics_enabled": True, "trace_enabled": True, "log_level": "INFO",
    "eval_thresholds": {"recall_at_5_min": 0.5, "mrr_min": 0.3, "ndcg_at_5_min": 0.4, "citation_correctness_min": 0.9},
    "alert_latency_ms": 5000, "alert_error_rate": 0.05},
  # --- UI vertical ---
  "ui": {"theme": "auto", "default_tab": "beginner", "show_scores": True, "show_trace": True,
    "density": "comfortable", "language": "en"},
  # --- v3: cleaning / advanced retrieval / multimodal / agents ---
  "cleaning": {"normalize_unicode": True, "normalize_whitespace": True, "strip_boilerplate": True,
    "remove_duplicate_paragraphs": True, "near_dup_threshold": 0.9, "preserve_code": True,
    "min_paragraph_chars": 0, "min_paragraph_words": 0, "group_table_rows": True,
    "extract_outline": True, "keyword_count": 10,
    "remove_control_chars": True, "decode_html_entities": True, "strip_html_tags": False,
    "normalize_quotes": False, "normalize_bullets": False, "fix_hyphenation": False,
    "collapse_repeated_punctuation": False, "strip_urls": False, "lowercase_text": False,
    "strip_accents": False, "strip_code_blocks": False, "strip_tables": False,
    "table_linearize": False, "strip_heading_markers": False, "remove_reference_section": False,
    "pii_kinds": ["email", "phone", "ssn", "card"], "pii_mode": "redact",
    "custom_boilerplate_patterns": [], "max_paragraph_chars": 0,
    "outline_max_headings": 50, "keyword_min_length": 3,
    "quality_weights": {"chars_removed": 30, "duplication": 20, "fragmentation": 10,
                        "redaction": 10, "structure": 5}},
  "advanced": {"contextual_enabled": True, "parent_enabled": False, "multi_query_enabled": False,
    "agentic_max_iterations": 3, "corrective_threshold": 0.3, "adaptive_enabled": True,
    "reranker_type": "deterministic", "cross_encoder_url": "", "cross_encoder_model": "", "raptor_method": "similarity", "semantic_chunking": False, "chunk_link_threshold": 0.85,
    "chunk_link_max_per_chunk": 5, "raptor_threshold": 0.5,
    # v1.20, all off by default: LLM contextual prefixes (Anthropic-style
    # per-chunk context, capped per document) and the document-context
    # blend (late-chunking approximation: chunk vector blended with the
    # whole-document vector; 0 = off). True token-level late chunking
    # needs a token-embedding model this stdlib runtime does not bundle.
    "contextual_llm_enabled": False, "contextual_llm_max_chunks": 200, "contextual_llm_max_tokens": 128,
    "late_blend_weight": 0.0},
  "multimodal": {"provider": "", "ocr_enabled": False, "transcription_enabled": False, "vision_enabled": False},
  "agents": {"max_steps": 8, "human_approval_required": False, "curated_first": True},
}
PROFILES = {"compact": {}, "balanced": {"retrieval": {"top_k": 10}}, "distributed": {"retrieval": {"top_k": 12}}}
# User-facing presets: each is a partial config merged over DEFAULTS.
PRESETS = {
  "beginner": {"retrieval": {"top_k": 5, "strategy": "hybrid", "graph_enabled": False},
               "generation": {"style": "concise"}, "routing": {"mode": "local-first"}, "ui": {"default_tab": "beginner"}},
  "power": {"retrieval": {"top_k": 10, "strategy": "hybrid", "graph_enabled": True, "rerank": True},
            "generation": {"style": "detailed"}, "routing": {"mode": "local-first"}, "ui": {"default_tab": "power"}},
  "developer": {"retrieval": {"top_k": 10}, "generation": {"style": "json", "structured_json": True},
                "observability": {"trace_enabled": True}, "ui": {"show_scores": True, "show_trace": True, "default_tab": "developer"}},
  "admin": {"retrieval": {"top_k": 12}, "security": {"audit_enabled": True},
            "observability": {"metrics_enabled": True, "trace_enabled": True}, "ui": {"default_tab": "admin"}},
  "precision": {"retrieval": {"strategy": "hybrid", "rerank": True, "min_score": 0.1, "max_per_doc": 1}},
  "recall": {"retrieval": {"strategy": "hybrid", "top_k": 20, "candidate_multiplier": 5, "dedup": False}},
  "speed": {"retrieval": {"strategy": "lexical", "top_k": 5, "rerank": False, "graph_enabled": False},
            "routing": {"mode": "low-latency"}},
  "privacy": {"routing": {"mode": "strict_local_only"}, "security": {"allow_remote": False, "local_only_default": True}},
  "quality": {"retrieval": {"top_k": 12, "rerank": True, "graph_enabled": True}, "routing": {"mode": "quality-first"},
              "generation": {"style": "detailed", "max_tokens": 2048}},
  "low_resource": {"retrieval": {"top_k": 5, "graph_enabled": False, "rerank": False},
                   "chunking": {"max_chars": 800}, "storage": {"cache_max_items": 100}},
}

def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict): out[k] = deep_merge(out[k], v)
        else: out[k] = copy.deepcopy(v)
    return out

def load_config(path=None):
    cfg = copy.deepcopy(DEFAULTS)
    for p in [path, os.environ.get("RAGOS_CONFIG")]:
        if p:
            # Audit pass 3, P2-6: a missing RAGOS_CONFIG file used to be
            # silently ignored, so a typo'd mount meant the server ran on
            # defaults while the operator believed prod config applied.
            if not os.path.exists(p): raise SystemExit(f"RAGOS_CONFIG file not found: {p}")
            with open(p) as f:
                _loaded = json.load(f)
                _unknown = [k for k in _loaded if k not in DEFAULTS]
                if _unknown: print(f"WARNING: unknown config keys ignored (check spelling): {sorted(_unknown)}", flush=True)
                cfg = deep_merge(cfg, _loaded)
    return cfg

def apply_overrides(cfg, overrides):
    """Per-request customization: only known sections/keys, validated afterwards.
    Unknown keys are dropped (never silently stored as config)."""
    out = copy.deepcopy(cfg)
    for section, patch in (overrides or {}).items():
        if section in DEFAULTS and isinstance(patch, dict):
            known = DEFAULTS[section] if isinstance(DEFAULTS[section], dict) else {}
            out[section] = deep_merge(out.get(section, {}), {k: v for k, v in patch.items() if k in known})
        elif section in ("strategy", "profile", "top_k"):
            pass  # handled by callers as query-level params
    return validate(out)

def preset(name):
    if name not in PRESETS: raise ValueError(f"unknown preset: {name} (choose from {sorted(PRESETS)})")
    return deep_merge(copy.deepcopy(DEFAULTS), PRESETS[name])

def validate(cfg):
    r, g, c, e = cfg["retrieval"], cfg["generation"], cfg["chunking"], cfg["embedding"]
    if not (r["strategy"] in ("hybrid", "lexical", "dense", "exact", "graph")): raise ValueError("bad retrieval strategy")
    if not (r["fusion_method"] in ("rrf", "weighted", "rrf_weighted")): raise ValueError("bad fusion_method")
    if not (1 <= r["top_k"] <= 50 and 0 <= r["min_score"] < 1): raise ValueError("top_k/min_score out of range")
    # Audit 4, P3: candidate_multiplier was unbounded — the fan-out is
    # top_k x multiplier, so an extreme value could blow up retrieval
    # memory before the tenant chunk count bound it in practice.
    if not (1 <= r.get("candidate_multiplier", 3) <= 50): raise ValueError("candidate_multiplier must be 1..50")
    # Audit 3, P2-26: cache TTL was unvalidated — an admin could set
    # ~10^9 (staleness effectively permanent) or <= 0 (every SETEX fails,
    # every query reports redis_unavailable). Upload limit likewise.
    _st = cfg.get("storage", {})
    if not (0 < _st.get("cache_ttl_seconds", 3600) <= 86400): raise ValueError("cache_ttl_seconds must be 1..86400")
    if not (cfg.get("security", {}).get("max_upload_bytes", 1) > 0): raise ValueError("max_upload_bytes must be positive")
    if not (0 <= g["temperature"] <= 2 and 0 < g["top_p"] <= 1): raise ValueError("generation params out of range")
    if not (g["style"] in ("concise", "detailed", "bulleted", "executive", "technical", "json")): raise ValueError("bad style")
    if not (g["citation_format"] in ("bracket", "footnote", "inline")): raise ValueError("bad citation_format")
    if not (c["strategy"] in ("paragraph", "heading", "sentence", "fixed", "recursive", "markdown", "html", "table", "qa", "one", "manual")): raise ValueError("bad chunking strategy")
    if not (c["max_chars"] > c["overlap_chars"] >= 0 and c["min_chars"] >= 0): raise ValueError("invalid configuration")
    if not (e["dim"] in (128, 256, 384, 512, 768, 1024, 1536)): raise ValueError("unsupported dim")
    if not (e["precision"] in ("fp32", "fp16")): raise ValueError("bad embedding precision")
    if not (cfg["graph"]["community_algorithm"] in ("components", "label_propagation", "leiden")): raise ValueError("bad community algorithm")
    if not (cfg["routing"]["mode"] in ("automatic", "local-first", "strict_local_only", "privacy_first", "low-resource", "low-latency", "quality-first", "cost-controlled", "multimodal", "manual")): raise ValueError("bad routing mode")
    if not (cfg["security"]["injection_strictness"] in ("off", "balanced", "strict")): raise ValueError("bad injection_strictness")
    if not (cfg["ui"]["theme"] in ("auto", "light", "dark")): raise ValueError("bad ui theme")
    if not (cfg["advanced"]["reranker_type"] in ("deterministic", "llm", "cross_encoder")): raise ValueError("bad reranker_type")
    # v1.20: new retrieval/advanced/generation/ingestion knobs, all
    # validated so a bad saved profile fails at load, not mid-query.
    if not (cfg["retrieval"].get("diversify_mode", "cap") in ("cap", "mmr")): raise ValueError("bad diversify_mode")
    if not (0 <= cfg["retrieval"].get("mmr_lambda", 0.5) <= 1): raise ValueError("mmr_lambda must be 0..1")
    if not (0 < cfg["retrieval"].get("semantic_cache_threshold", 0.95) <= 1): raise ValueError("semantic_cache_threshold must be 0..1")
    if not (0 < cfg["retrieval"].get("semantic_cache_ttl_seconds", 86400) <= 2592000): raise ValueError("semantic_cache_ttl_seconds must be 1..2592000")
    if not (0 <= cfg["retrieval"].get("hyde_max_tokens", 256) <= 4096): raise ValueError("hyde_max_tokens must be 0..4096")
    if not (0 <= cfg["advanced"].get("late_blend_weight", 0.0) <= 1): raise ValueError("late_blend_weight must be 0..1")
    if not (cfg["advanced"].get("contextual_llm_max_chunks", 200) >= 0): raise ValueError("contextual_llm_max_chunks must be >= 0")
    if not (0 <= cfg["generation"].get("faithfulness_threshold", 0.5) <= 1): raise ValueError("faithfulness_threshold must be 0..1")
    _lp = cfg.get("llm_pricing", {})
    if not (isinstance(_lp, dict) and all(isinstance(v, dict) and all(isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 for x in v.values()) for v in _lp.values())): raise ValueError("llm_pricing values must be non-negative numbers")
    if not (cfg["advanced"].get("raptor_method", "similarity") in ("similarity", "gmm")): raise ValueError("bad raptor_method")
    if not (cfg["storage"].get("vector_store", "sqlite") in ("sqlite", "qdrant", "pgvector")): raise ValueError("bad vector_store")
    if not (cfg["embedding"].get("provider", "deterministic") in ("deterministic", "ollama", "openai_compat")): raise ValueError("bad embedding provider")
    if not (0 <= cfg["advanced"]["corrective_threshold"] <= 1): raise ValueError("bad corrective threshold")
    # v1.18: cleaning section validated (ingest-time options are
    # validated strictly at the route; the stored config is checked
    # here so a bad saved profile fails at load, not mid-ingest).
    # v1.19: the full option set is checked the same way (types and
    # ranges only — regex compilation stays at the route, where a
    # bad pattern is a 400, not a load failure).
    _cl = cfg.get("cleaning", {})
    for _bk in ("normalize_unicode", "normalize_whitespace", "strip_boilerplate",
                "remove_duplicate_paragraphs", "preserve_code", "group_table_rows", "extract_outline",
                "remove_control_chars", "decode_html_entities", "strip_html_tags", "normalize_quotes",
                "normalize_bullets", "fix_hyphenation", "collapse_repeated_punctuation", "strip_urls",
                "lowercase_text", "strip_accents", "strip_code_blocks", "strip_tables",
                "table_linearize", "strip_heading_markers", "remove_reference_section"):
        if not (isinstance(_cl.get(_bk, True), bool), f"cleaning.{_bk} must be a boolean"): raise ValueError("invalid configuration")
    _ndt = _cl.get("near_dup_threshold", 0.9)
    if not (isinstance(_ndt, (int, float)) and not isinstance(_ndt, bool) and 0 <= _ndt <= 1): raise ValueError("cleaning.near_dup_threshold must be 0..1")
    for _ik in ("min_paragraph_chars", "min_paragraph_words", "keyword_count", "max_paragraph_chars"):
        _iv = _cl.get(_ik, 0)
        if not (isinstance(_iv, int) and not isinstance(_iv, bool) and _iv >= 0, f"cleaning.{_ik} must be an integer >= 0"): raise ValueError("invalid configuration")
    if not (_cl.get("keyword_count", 10) <= 50): raise ValueError("cleaning.keyword_count must be 0..50")
    _kml = _cl.get("keyword_min_length", 3)
    if not (isinstance(_kml, int) and not isinstance(_kml, bool) and 1 <= _kml <= 20): raise ValueError("cleaning.keyword_min_length must be 1..20")
    _omh = _cl.get("outline_max_headings", 50)
    if not (isinstance(_omh, int) and not isinstance(_omh, bool) and 0 <= _omh <= 200): raise ValueError("cleaning.outline_max_headings must be 0..200")
    if not (_cl.get("pii_mode", "redact") in ("redact", "remove")): raise ValueError("cleaning.pii_mode must be redact or remove")
    _pk = _cl.get("pii_kinds", ["email"])
    if not (isinstance(_pk, list) and _pk and all(isinstance(k, str) and k in ("email", "phone", "ssn", "card") for k in _pk)): raise ValueError("cleaning.pii_kinds must be a non-empty list of email/phone/ssn/card")
    _cb = _cl.get("custom_boilerplate_patterns", [])
    if not (isinstance(_cb, list) and len(_cb) <= 50 and all(isinstance(p, str) and len(p) <= 500 for p in _cb)): raise ValueError("cleaning.custom_boilerplate_patterns must be a list of at most 50 strings <= 500 chars")
    _qw = _cl.get("quality_weights", {})
    if not (isinstance(_qw, dict) and all(k in ("chars_removed", "duplication", "fragmentation", "redaction", "structure") and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 100 for k, v in _qw.items())): raise ValueError("cleaning.quality_weights values must be 0..100")
    return cfg
