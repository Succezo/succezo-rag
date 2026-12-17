"""HTTP API (stdlib only, ThreadingHTTPServer). Non-root Docker image in deploy/.
All retrieval, graph, source and session paths enforce tenant + ACL via AuthService.
Run:  python3 -m api.server  (from repo root)  or  python3 api/server.py
Env:  RAGOS_PORT (default 8890), RAGOS_DATA (default ./data), RAGOS_CONFIG (optional JSON)."""
from __future__ import annotations
import os, sys, json, base64, time, uuid, sqlite3
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from common.config import load_config, validate, apply_overrides, preset, deep_merge, PRESETS
from common.brand import BRAND, PRODUCT, VERSION as PRODUCT_VERSION, SERVER_HEADER, banner as brand_banner
from workflows.pipelines import validate_pipeline, run_pipeline
from knowledge_bases.kb import create_kb, list_kbs, get_kb, kb_config, create_assistant, list_assistants, get_assistant, export_kb
from llamaindex.indexes import create_index, list_indexes, query_index, run_query_engine, synthesize
from mcp.server import MCPHandler
from mcp.client import MCPClient
from ingestion.cleaning import preview_transform
from ingestion.pipeline import ingest_zip
from ingestion.transform import preview as preview_transform_v18, validate_cleaning_opts, DEFAULT_CLEANING_OPTS
from ingestion.transform_profiles import (
    ensure_builtin_profiles, list_profiles, get_profile, create_profile,
    profile_versions, rollback_profile, doc_history as transform_doc_history)
from ingestion.pipeline import retransform as retransform_doc
from retrieval.advanced import agentic_answer, corrective_retrieve, classify_query, multi_query_variants, fuse_variant_results, parent_expand, grade_evidence
from retrieval.engine import retrieve
from session.memory import summarize_excess, session_summary
from agents.agents import create_agent, list_agents, run_agent, curated_lookup, approve_review_as_curated, reject_review, annotations_for
from security.guards import check_url_allowed
from common.errors import RagosError
from common.util import new_id, now_iso
from storage.store import Store
from security.auth import AuthService
from security.guards import check_path
from ingestion.pipeline import ingest, tenant_bytes
from orchestration.pipeline import run_query
from orchestration.routing import resolve
from model_registry.registry import discover, list_models
from graph.query import neighbors, communities, consistency, cleanup_stale
from administration.config_api import effective_config, save_profile
from observability.metrics import prometheus, run_evals
from indexing.embedding import get_embedder

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.environ.get("RAGOS_DATA", os.path.join(ROOT, "data"))
CFG = validate(load_config())
STORE = Store(os.path.join(DATA, "ragos.db"))
# Audit pass 3, P2-7: token_ttl_seconds / password_min_length were dead
# knobs — AuthService was constructed with defaults and never read them.
AUTH = AuthService(STORE, token_ttl_seconds=int(CFG.get("security", {}).get("token_ttl_seconds", 86400)),
                   password_min_length=int(CFG.get("security", {}).get("password_min_length", 8)))
EMBEDDER = get_embedder(CFG)
ARTIFACTS = os.path.join(DATA, "artifacts")
RATE = {}
REGISTER_ATTEMPTS = {}
import threading as _th_mod
RATE_LOCK = _th_mod.Lock()
REGISTER_LOCK = _th_mod.Lock()
FORGOT_ATTEMPTS = {}
OIDC_STATE = {}  # state -> (nonce, expires); OIDC callback state, in-memory only
# --- Succezo brand identity (common/brand.py is the single source of
# truth): the UI lives in api/ui.html with static/succezo-logo.png.
# There is deliberately no branding configuration: the brand is fixed
# to Succezo; the Admin tab customizes behaviour, and the theme bar
# customizes mode/accent/density/motion — never the brand itself.
_UI_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html")
try:
    with open(_UI_PATH, encoding="utf-8") as _f: UI = _f.read()
except OSError:
    UI = "<!doctype html><html><body><h1>Succezo Enterprise RAG OS</h1><p>UI file missing.</p></body></html>"

def _require_global_admin(ctx):
    """Audit 4, P1 (F4): global-scope writes (global config, database
    settings) affect every tenant, but the system has no super-admin
    role — every tenant's admin satisfied `role == "admin"`. Default
    behaviour is unchanged (single-instance self-hosted deployments
    have one trusted admin). When the deployer sets
    RAGOS_GLOBAL_ADMIN_TENANT, only admins of that tenant may perform
    global writes; other tenant admins get 403. This gives
    multi-tenant deployments a deployer tier without inventing a new
    role or breaking single-tenant use. Reads are unaffected."""
    _gat = os.environ.get("RAGOS_GLOBAL_ADMIN_TENANT", "")
    if _gat and ctx.tenant_id != _gat:
        raise RagosError("forbidden", "global administration is restricted to the deployer tenant", 403)


class H(BaseHTTPRequestHandler):
    # Brand in the Server header: SuccezoRAG/1.13 (from common/brand.py).
    server_version = SERVER_HEADER
    sys_version = ""
    def log_message(self, format, *args):
        # Access log to stderr (never tokens or bodies); _send also logs status per request id.
        try: sys.stderr.write(f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {format % args}\n")
        except Exception: pass
    def _security_headers(self):
        # Audit 4, P3-2: this block used to be triplicated (_send,
        # _send_bytes, SSE path) and had already drifted — the SSE path
        # was missing HSTS. One helper for all three response paths.
        self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer"); self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'")
        if self.headers.get("X-Forwarded-Proto") == "https" or getattr(H, "HTTPS", False): self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.send_header("X-Request-ID", getattr(self, "_req_id", "unknown"))
    def _send(self, code, obj, content_type="application/json"):
        body = obj.encode() if isinstance(obj, str) else json.dumps(obj, default=str).encode()
        rid = getattr(self, "_req_id", "unknown")
        # v1.20 edge performance: gzip JSON responses over 1 KB when
        # the client asks for it. Identity otherwise — clients that
        # never send Accept-Encoding: gzip see byte-identical output.
        # (Keep-alive is deliberately NOT enabled: the streaming
        # endpoint relies on close-delimited bodies, and flipping the
        # handler to HTTP/1.1 would hang it.)
        _enc = None
        try:
            if len(body) >= 1024 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                import gzip as _gz
                body = _gz.compress(body, compresslevel=6); _enc = "gzip"
        except Exception:
            pass
        self.send_response(code); self.send_header("Content-Type", content_type)
        self._security_headers()
        if _enc: self.send_header("Content-Encoding", _enc)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        sys.stderr.write(f"req={rid} status={code} path={self.path}\n")
        # Enterprise pack (v1.15): query observability. The flag is set
        # once per /query request in do_POST; _send is the choke point
        # every engine branch returns through, so all engines are
        # logged exactly once (success or error) without touching any
        # engine branch. Logging never breaks a response.
        _lq = getattr(self, "_log_query", None)
        if _lq:
            self._log_query = None
            try:
                from administration.enterprise import log_query as _lqfn
                _ans = obj.get("answer", obj) if isinstance(obj, dict) else {}
                _cits = _ans.get("citations", []) if isinstance(_ans, dict) else []
                _ret = obj.get("retrieval", {}) if isinstance(obj, dict) else {}
                _res = _ret.get("results", obj.get("results", [])) if isinstance(_ret, dict) else []
                _ev = len(_res) if isinstance(_res, list) else 0
                _nc = len(_cits) if isinstance(_cits, list) else 0
                _lqfn(STORE, _lq["tenant"], _lq["user"], _lq["question"],
                      obj.get("engine") if isinstance(obj, dict) else None,
                      _ev, _nc, (_nc / _ev if _ev else None),
                      round((time.time() - _lq["t0"]) * 1000, 1),
                      "error" if (isinstance(obj, dict) and "error" in obj) else "ok")
            except Exception: pass
    def _send_bytes(self, code, data, content_type):
        # Same security headers as _send (audit pass 3, P3-1: the logo
        # route previously missed CSP/nosniff/frame/request-ID).
        self.send_response(code); self.send_header("Content-Type", content_type)
        self._security_headers()
        self.send_header("Cache-Control", "public, max-age=86400"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def _body(self):
        # Audit 3, P2-33: chunked bodies were silently read as empty
        # (Content-Length absent -> n=0 -> "{}"), so a client sending a
        # chunked POST got a confusing "missing field" error instead of a
        # clear rejection. The stdlib handler has no de-chunker; reject
        # explicitly. The socket read is time-bounded so a stalled client
        # cannot hold a worker thread forever (P2-34).
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            raise RagosError("bad_request", "chunked transfer encoding is not supported; send Content-Length", 400)
        raw_len = self.headers.get("Content-Length")
        try: n = int(raw_len or 0)
        except ValueError: raise RagosError("bad_request", "invalid Content-Length", 400)
        # Audit 4, P3-15: the body cap (25MB) and the configured
        # max_upload_bytes (default 20MB) were two unrelated limits —
        # and a 20MB file base64-encoded in JSON is ~26.7MB, so a
        # max-size upload could 413 despite being within the upload
        # limit. One rule now: the body cap covers the configured
        # upload limit plus base64 overhead plus 1MB of JSON slack,
        # with the old 25MB as the floor.
        _cap = max(25_000_000, int(CFG.get("security", {}).get("max_upload_bytes", 0)) * 4 // 3 + 1_000_000)
        if n > _cap: raise RagosError("too_large", f"request body exceeds {_cap // 1_000_000}MB limit", 413)
        if n < 0: raise RagosError("bad_request", "invalid Content-Length", 400)
        _old_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(120)
            raw = self.rfile.read(n) if n else b"{}"
        finally:
            try: self.connection.settimeout(_old_timeout)
            except Exception: pass
        try: parsed = json.loads(raw or b"{}")
        except Exception: raise RagosError("bad_json", "request body is not valid JSON", 400)
        if not isinstance(parsed, dict): raise RagosError("bad_json", "request body must be a JSON object", 400)
        return parsed
    def _auth(self):
        return AUTH.authenticate(self.headers.get("Authorization"))
    def _client_ip(self):
        """Audit 4, P2 (F10): throttle buckets keyed on client_address
        collapse behind the documented TLS reverse proxy — every client
        then shares the proxy IP, so 5 failed logins lock ANY account
        and the forgot/register buckets become deployment-wide. Honor
        X-Forwarded-For ONLY when the direct peer is a deployer-trusted
        proxy (RAGOS_TRUSTED_PROXIES, comma-separated IPs); otherwise
        the header is untrusted input and ignored."""
        _ip = self.client_address[0] if self.client_address else "unknown"
        _xff = self.headers.get("X-Forwarded-For")
        if _xff:
            _trusted = [t.strip() for t in os.environ.get("RAGOS_TRUSTED_PROXIES", "").split(",") if t.strip()]
            if _ip in _trusted:
                return _xff.split(",")[0].strip() or _ip
        return _ip
    def _rate(self, ctx):
        limit = CFG["security"].get("rate_per_role", {}).get(ctx.role, CFG["limits"]["rate_per_minute"])
        now = int(time.time()//60)
        # Prune old minute buckets so the in-memory rate table cannot grow unboundedly.
        with RATE_LOCK:
            for k in list(RATE.keys()):
                if k[1] < now - 2: del RATE[k]
            key = (ctx.user_id, now); RATE[key] = RATE.get(key, 0)+1
            if RATE[key] > limit: raise RagosError("rate_limited", f"rate limit exceeded ({limit}/min for {ctx.role})", 429)
    def _audit(self, ctx, action, target, detail=""):
        try:
            _ip = self.client_address[0] if self.client_address else ""
            STORE.audit(ctx.tenant_id if ctx else "default", ctx.user_id if ctx else "", action, target, detail, ip=_ip, request_id=getattr(self, "_req_id", ""))
        except Exception as _e:
            # Audit 4, P3: audit loss was fully silent. The request
            # still succeeds (an audit-write failure must not break
            # user operations), but the loss is now visible to the
            # operator instead of vanishing.
            import sys as _sys; _sys.stderr.write(f"audit write failed action={action} target={target}: {_e}\n")
    def _access(self, ctx, agent_id=None):
        # Effective data access for this request: role + user + (agent)
        # policies, intersected. Stored on the context so EVERY retrieval
        # path (query engines, agents, assistants, MCP, graph) enforces
        # the same policy without per-route surgery.
        # Audit 4, P1 (F6): a lookup failure used to log and continue
        # UNRESTRICTED — the wrong default for a security control.
        # Fail closed: install a deny-all sentinel (empty KB allowlist,
        # which authorized_chunks turns into zero results, with a
        # cache key distinct from unrestricted). Non-retrieval routes
        # do not consult ctx.access, so they keep working; the data
        # plane returns nothing rather than everything. "No policies
        # exist" still yields the unrestricted effective access — only
        # an actual lookup ERROR lands here.
        try:
            from access.policy import effective_access as _ea
            ctx.access = _ea(STORE, ctx, agent_id=agent_id)
            if agent_id: ctx.agent_id = agent_id
        except Exception as _ae:
            sys.stderr.write(f"access policy lookup failed, denying retrieval: {_ae}\n")
            ctx.access = {"kb_ids": [], "date_from": None, "date_to": None,
                          "policies": [], "restricted": True, "error": "policy_lookup_failed"}
        return ctx.access
    def _require(self, b, *fields):
        for f in fields:
            if f not in b or b[f] in (None, ""): raise RagosError("validation", f"missing required field: {f}", 400)
    def _paginate(self, rows, q):
        try: limit = max(1, min(int(q.get("limit", ["50"])[0]), 100))
        except ValueError: raise RagosError("validation", "limit must be an integer", 400)
        try: offset = max(int(q.get("offset", ["0"])[0]), 0)
        except ValueError: raise RagosError("validation", "offset must be an integer", 400)
        return {"items": rows[offset:offset+limit], "total": len(rows), "limit": limit, "offset": offset}
    def _check_question(self, b):
        # Audit 3, P2-30: several question routes (graph/global, drift,
        # evals/judge, agent run, query-engines, index query, assistant
        # chat, workflow run) took body["question"] without validation.
        # Empty/overlong questions reached retrieval as 500s or worse.
        _q = b.get("question")
        if not isinstance(_q, str) or not _q.strip(): raise RagosError("validation", "question must be a non-empty string", 400)
        _maxq = CFG.get("limits", {}).get("max_query_chars", 4000)
        if len(_q) > _maxq: raise RagosError("too_long", "question exceeds max_query_chars", 400)
        return _q
    def _filters(self, b):
        # Audit 3, P2-31: filters="abc" became dict("abc") -> 500.
        _f = b.get("filters")
        if _f is None: return {}
        if not isinstance(_f, dict): raise RagosError("validation", "filters must be an object", 400)
        return _f
    def _flush(self, ctx):
        # Audit 3, P1-3: ingest/delete flush the tenant's cached
        # retrievals; feedback, KB delete, graph cleanup and restore did
        # not, so stale results survived mutations. Best effort: a flush
        # failure is logged, never fails the mutation (TTL bounds it).
        # Audit 4, P2-1: the old code flushed against the FILE config,
        # but the engine caches against the EFFECTIVE config — so Redis
        # enabled via the Admin Providers card (a global config profile)
        # was never flushed by restore/feedback/cleanup/demo/KB-unlink
        # and stale results survived until the 3600s TTL. Use the
        # effective config, like the delete and ACL-change paths do.
        try:
            from storage.cache import redis_for as _rf
            _rc = _rf(effective_config(STORE, CFG, ctx.tenant_id))
            if _rc is not None: _rc.scan_delete(f"ragos:{ctx.tenant_id}:")
        except Exception as _e:
            import sys as _sys; _sys.stderr.write(f"cache flush failed for tenant {ctx.tenant_id}: {_e}\n")
    def _paginate_sql(self, table, where, params, q, order="created_at DESC"):
        # Audit 5: table/where/order are interpolated into SQL, and
        # every current caller passes literals — but a future caller
        # passing user input would be an injection. The allowlist
        # lives in api/pagination.py (unit-tested without booting
        # the server) so safety does not depend on every call site
        # staying literal.
        from api.pagination import validate_paginate as _vp
        _vp(table, order)
        # Audit 3, P2-35: jobs/sessions/workflow runs/reviews/audit/
        # feedback loaded every tenant row then sliced in Python.
        _total = STORE.query_one(f"SELECT COUNT(*) c FROM {table} WHERE {where}", params)["c"]
        try: limit = max(1, min(int(q.get("limit", ["50"])[0]), 100))
        except ValueError: raise RagosError("validation", "limit must be an integer", 400)
        try: offset = max(int(q.get("offset", ["0"])[0]), 0)
        except ValueError: raise RagosError("validation", "offset must be an integer", 400)
        _rows = [dict(r) for r in STORE.query(f"SELECT * FROM {table} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?", (*params, limit, offset))]
        return {"items": _rows, "total": _total, "limit": limit, "offset": offset}
    def _cfg_for(self, ctx, body):
        """Effective config for this request: global<tenant<project, then preset, then per-request overrides."""
        cfg_eff = effective_config(STORE, CFG, ctx.tenant_id)
        if body.get("preset"):
            # Audit 4, P3: an unhashable preset (e.g. a list) crashed
            # the `in PRESETS` check with a 500. Non-string presets
            # are a client error; unknown string presets keep the
            # existing ignore behaviour.
            if not isinstance(body["preset"], str): raise RagosError("validation", "preset must be a string", 400)
            cfg_eff = deep_merge(cfg_eff, PRESETS[body["preset"]]) if body["preset"] in PRESETS else cfg_eff
        # flat query-level params -> retrieval/generation/routing sections
        # SECURITY (audit pass 3, P1-1): per-request "config" used to pass
        # wholesale into apply_overrides, so any authenticated user could
        # override security/storage/routing/embedding/providers for one
        # request — e.g. flip a strict-local tenant to quality-first routing
        # or point the S3/Redis mirror at an attacker endpoint. Only
        # query-behaviour sections are overridable per request; storage,
        # security, embedding, providers and limits are admin config only.
        # Routing mode may be narrowed per request but never widened past a
        # strict_local_only / privacy_first tenant policy.
        ov = {}
        if isinstance(body.get("config"), dict):
            _bc = body["config"]
            for _sec in ("retrieval", "generation", "profiles"):
                if isinstance(_bc.get(_sec), dict): ov[_sec] = _bc[_sec]
            if isinstance(_bc.get("graph"), dict):
                ov["graph"] = {k: v for k, v in _bc["graph"].items() if k in ("max_hops", "max_neighbors", "min_confidence", "ontology", "custom_patterns", "alias_map", "community_algorithm")}
            if isinstance(_bc.get("chunking"), dict):
                ov["chunking"] = {k: v for k, v in _bc["chunking"].items() if k in ("strategy", "max_chars", "overlap_chars", "min_chars", "delimiter")}
            if isinstance(_bc.get("routing"), dict) and cfg_eff.get("routing", {}).get("mode") not in ("strict_local_only", "privacy_first"):
                if "mode" in _bc["routing"]: ov["routing"] = {"mode": _bc["routing"]["mode"]}
        # Type-coerce numeric overrides; a string top_k previously crashed validation with a 500.
        for _k in ("top_k", "max_per_doc", "graph_max_hops"):
            if _k in body:
                try: body[_k] = int(body[_k])
                except (TypeError, ValueError): raise RagosError("validation", f"{_k} must be an integer", 400)
        # Audit 3 live-probe find: a flat top_k of 999 reached
        # apply_overrides, whose validate() asserts 1..50, and surfaced
        # as a 500 instead of the clamped value retrieval() would use.
        # Clamp here (same bounds as retrieve()) so per-request top_k
        # can never fail validation; nested config top_k likewise.
        if "top_k" in body: body["top_k"] = max(1, min(body["top_k"], 50))
        # Audit 4, P3: graph_max_hops was int-coerced but never
        # range-checked (unlike the neighbours route, which clamps
        # 1..10). Clamp it the same way.
        if "graph_max_hops" in body: body["graph_max_hops"] = max(1, min(body["graph_max_hops"], 10))
        if isinstance(body.get("config"), dict) and isinstance(body["config"].get("retrieval"), dict) and "top_k" in body["config"]["retrieval"]:
            try: body["config"]["retrieval"]["top_k"] = max(1, min(int(body["config"]["retrieval"]["top_k"]), 50))
            except (TypeError, ValueError): raise RagosError("validation", "top_k must be an integer", 400)
        for _k in ("lexical_weight", "dense_weight", "bm25_k1", "bm25_b", "min_score", "temperature", "top_p"):
            if _k in body:
                try: body[_k] = float(body[_k])
                except (TypeError, ValueError): raise RagosError("validation", f"{_k} must be a number", 400)
        flat_r = {k: body[k] for k in ("strategy","top_k","fusion_method","lexical_weight","dense_weight","bm25_k1","bm25_b","rerank","max_per_doc","min_score","graph_enabled","graph_max_hops","query_rewrite") if k in body}
        if flat_r: ov.setdefault("retrieval", {}).update(flat_r)
        # RAGFlow-style hybrid knob: w_vec is the dense weight; lexical = 1 - w_vec.
        # Applied to the profile actually used for this request, fusion forced to weighted.
        if "w_vec" in body:
            try: _wv = float(body["w_vec"])
            except (TypeError, ValueError): raise RagosError("validation", "w_vec must be a number", 400)
            if not (0 <= _wv <= 1): raise RagosError("validation", "w_vec must be between 0 and 1", 400)
            _prof = body.get("profile", "general")
            ov.setdefault("retrieval", {}).update({"fusion_method": "weighted"})
            ov.setdefault("profiles", {}).update({_prof: {"lexical_weight": 1 - _wv, "dense_weight": _wv}})
        flat_g = {k: body[k] for k in ("style","temperature","top_p","max_tokens","max_citations","citation_format","structured_json") if k in body}
        if flat_g: ov.setdefault("generation", {}).update(flat_g)
        if isinstance(body.get("graph"), dict): ov.setdefault("graph", {}).update({k: v for k, v in body["graph"].items() if k in ("max_hops","max_neighbors","min_confidence","ontology","custom_patterns","alias_map","community_algorithm")})
        elif body.get("graph") is not None: raise RagosError("validation", "graph must be an object", 400)
        if isinstance(body.get("chunking"), dict): ov.setdefault("chunking", {}).update({k: v for k, v in body["chunking"].items() if k in ("strategy","max_chars","overlap_chars","min_chars","delimiter")})
        elif body.get("chunking") is not None: raise RagosError("validation", "chunking must be an object", 400)
        # Any other merged-config validation failure is a client error
        # (bad override values), not a server error.
        try: _out = apply_overrides(cfg_eff, ov) if ov else cfg_eff
        except (AssertionError, ValueError) as _ae: raise RagosError("validation", f"invalid config override: {_ae}", 400)
        # Re-impose the security floor after overrides (defense in depth:
        # effective_config already applied it, but overrides must never be
        # able to move these keys even if a future section is allowlisted).
        for _k in ("allow_remote", "audit_enabled", "max_upload_bytes"):
            if _k in cfg_eff.get("security", {}): _out.setdefault("security", {})[_k] = cfg_eff["security"][_k]
        return _out
    def _resolve_transform(self, ctx, cfg_eff, b):
        """Resolve a request's transform: named profile + body
        overrides -> {"profile": {"name","version"}|None, "options": dict}.
        Resolution order: effective-config cleaning section, then the
        named profile's full option set (built-ins seeded on first
        use, so 'balanced' always resolves), then the body's
        "cleaning" dict, then the legacy "redact_pii" flag. Unknown
        profile -> 404; bad option -> 400 (strict, via
        validate_cleaning_opts). A body with neither key returns
        profile None and the config options — the pre-v1.18 path."""
        opts = dict(cfg_eff.get("cleaning") or {})
        profile = None
        if b.get("transform_profile") is not None:
            if not isinstance(b["transform_profile"], str):
                raise RagosError("validation", "transform_profile must be a string", 400)
            row = get_profile(STORE, ctx.tenant_id, b["transform_profile"], ctx.user_id)
            if not row:
                raise RagosError("not_found", f"unknown transform profile: {b['transform_profile']}", 404)
            opts = dict(row["options"])
            profile = {"name": row["name"], "version": row["version"]}
        if b.get("cleaning") is not None:
            opts.update(validate_cleaning_opts(b["cleaning"]))
        if b.get("redact_pii"):
            opts["redact_pii"] = True
        return {"profile": profile, "options": opts}
    def do_GET(self):
        self._req_id = uuid.uuid4().hex[:12]
        try:
            u = urlparse(self.path); q = parse_qs(u.query)
            if u.path == "/": return self._send(200, UI, "text/html")
            if u.path == "/assets/succezo-logo.png":
                _logo = os.path.join(ROOT, "static", "succezo-logo.png")
                with open(_logo, "rb") as _f: return self._send_bytes(200, _f.read(), "image/png")
            if u.path == "/api/v1/health":
                # Audit pass 3, P2-4: health used to claim ok without ever
                # touching the database. A cheap SELECT 1 makes it honest.
                try: STORE.query_one("SELECT 1"); _db = "ok"
                except Exception: _db = "error"
                return self._send(200 if _db == "ok" else 503, {"status": _db, "embedding": EMBEDDER.name, "version": CFG["version"], "db": _db,
                                                                "brand": BRAND, "product": PRODUCT, "product_version": PRODUCT_VERSION})
            if u.path == "/api/v1/ready":
                # Audit 4, P3-8: readiness used to report only the
                # database, so a scale-out deployment could report
                # ready while its vector backend was down. The DB gate
                # is deliberately unchanged — cache is optional by
                # design (retrieval falls back to uncached) and vector
                # degradation is partial (BM25 still serves) — so a
                # down optional backend must not take the server out of
                # rotation. But /ready now names every configured
                # backend and where its live health lives, so an
                # operator (or orchestrator) can check the aggregate.
                _st = CFG.get("storage", {})
                _backends = {"vector_store": _st.get("vector_store", "sqlite"),
                             "cache": "redis" if _st.get("cache_enabled") else "none",
                             "object_store": "s3" if _st.get("object_store") else "local",
                             "live_health": ["/api/v1/vector/health", "/api/v1/storage/object/health",
                                             "/api/v1/admin/provider-status"]}
                try: STORE.query_one("SELECT 1"); return self._send(200, {"ready": True, "db": "ok", "backends": _backends})
                except Exception: return self._send(503, {"ready": False, "db": "error", "backends": _backends})
            if u.path.startswith("/help/"):
                # Public product docs for the UI Help viewer. The slug
                # maps through a fixed whitelist (guidance.py) — never a
                # user-supplied path — and docs are served as plain text
                # (never HTML), so a doc can never execute in a browser.
                # No tenant data is involved; the docs contain no secrets.
                from administration.guidance import resolve_help as _rh
                try: _title, _text = _rh(u.path[len("/help/"):])
                except (ValueError, FileNotFoundError): raise RagosError("not_found", "help topic not found", 404)
                return self._send(200, _text, "text/plain; charset=utf-8")
            if u.path == "/api/v1/metrics":
                _mctx = self._auth()
                if not _mctx.is_admin(): raise RagosError("forbidden", "metrics are admin-only", 403)
                self._rate(_mctx); return self._send(200, prometheus(STORE), "text/plain")
            if u.path == "/api/v1/storage":
                ctx = self._auth(); self._rate(ctx); art = 0
                for dp, _, fs in os.walk(ARTIFACTS):
                    for f in fs: art += os.path.getsize(os.path.join(dp, f))
                return self._send(200, {"db_bytes": STORE.storage_bytes(), "artifact_bytes": art,
                                        "tenant_bytes": tenant_bytes(STORE, ctx.tenant_id), "budget_bytes": CFG["storage"]["total_budget_bytes"]})
            ctx = self._auth(); self._rate(ctx)
            self._access(ctx)
            if u.path == "/api/v1/admin/provider-status":
                if not ctx.is_admin(): raise RagosError("forbidden", "admin only", 403)
                import os as _os, socket as _sock
                _cfg = effective_config(STORE, CFG, ctx.tenant_id)
                def _check(name, fn):
                    try: return {"configured": True, **fn()}
                    except Exception as _e: return {"configured": True, "status": "unreachable", "error": str(_e)[:150]}
                _out = {}
                _emb = _cfg.get("embedding", {})
                _out["embedding"] = {"provider": _emb.get("provider"), "model": _emb.get("model"),
                                     "configured": bool(_emb.get("provider") not in ("", "deterministic") and (_emb.get("base_url") or _emb.get("ollama_base_url") or _emb.get("openai_base_url"))),
                                     "api_key_set": bool(_os.environ.get("RAGOS_EMBEDDING_API_KEY"))}
                _adv = _cfg.get("advanced", {})
                _out["cross_encoder"] = {"configured": bool(_adv.get("cross_encoder_url")), "model": _adv.get("cross_encoder_model"), "api_key_set": bool(_os.environ.get("RAGOS_RERANKER_API_KEY"))}
                _st = _cfg.get("storage", {})
                if _st.get("vector_store") == "qdrant" and _st.get("qdrant_url"):
                    from storage.vector import vector_store_for as _vsfS
                    _out["vector_store"] = _check("qdrant", lambda: {"status": "ok", **{}} ) if False else {"configured": True, "backend": "qdrant", "url": _st.get("qdrant_url")}
                    try:
                        _vsfS(_cfg).health(); _out["vector_store"]["status"] = "ok"
                    except Exception as _e: _out["vector_store"]["status"] = "unreachable"; _out["vector_store"]["error"] = str(_e)[:150]
                elif _st.get("vector_store") == "pgvector":
                    _out["vector_store"] = {"configured": bool(_st.get("pg_dsn") or _os.environ.get("RAGOS_PG_DSN")), "backend": "pgvector", "dsn_set": bool(_st.get("pg_dsn") or _os.environ.get("RAGOS_PG_DSN"))}
                    try:
                        from storage.vector import vector_store_for as _vsfP
                        _vs = _vsfP(_cfg)
                        _out["vector_store"]["status"] = "ok" if _vs else "not_configured"
                        if _vs: _out["vector_store"].update(_vs.health())
                    except Exception as _e: _out["vector_store"]["status"] = "unreachable"; _out["vector_store"]["error"] = str(_e)[:150]
                else: _out["vector_store"] = {"configured": False, "backend": "sqlite", "status": "ok"}
                _out["cache"] = {"configured": bool(_st.get("cache_enabled") and _st.get("redis_url")), "backend": "redis" if _st.get("cache_enabled") else "none"}
                if _out["cache"]["configured"]:
                    try:
                        from storage.cache import redis_for as _rcf
                        _out["cache"]["status"] = "ok" if _rcf(_cfg).ping() else "unreachable"
                    except Exception as _e: _out["cache"]["status"] = "unreachable"; _out["cache"]["error"] = str(_e)[:150]
                _out["object_store"] = {"configured": bool(_st.get("object_store") and _st.get("s3_endpoint")), "bucket": _st.get("s3_bucket")}
                if _out["object_store"]["configured"]:
                    try:
                        from storage.object import s3_for as _s3fS
                        _out["object_store"].update(_s3fS(_cfg).health())
                    except Exception as _e: _out["object_store"]["status"] = "unreachable"; _out["object_store"]["error"] = str(_e)[:150]
                _g = _cfg.get("graph", {})
                _out["neo4j"] = {"configured": bool(_g.get("neo4j_url")), "url": _g.get("neo4j_url")}
                if _out["neo4j"]["configured"]:
                    try:
                        from graph.neo4j import client_for as _ncfS
                        _ncfS(_cfg).health(); _out["neo4j"]["status"] = "ok"
                    except Exception as _e: _out["neo4j"]["status"] = "unreachable"; _out["neo4j"]["error"] = str(_e)[:150]
                _mm = _cfg.get("multimodal", {})
                import shutil as _sh
                _out["ocr"] = {"enabled": bool(_mm.get("ocr_enabled")), "tesseract_installed": bool(_sh.which("tesseract"))}
                _out["vision"] = {"enabled": bool(_mm.get("vision_enabled")), "provider_configured": bool(_mm.get("provider")), "api_key_set": bool(_os.environ.get("RAGOS_MULTIMODAL_API_KEY"))}
                _sm = _cfg.get("smtp", {})
                _out["smtp"] = {"configured": bool(_sm.get("host")), "host": _sm.get("host"), "user_set": bool(_sm.get("username")), "password_set": bool(_os.environ.get("RAGOS_SMTP_PASSWORD"))}
                _oid = _cfg.get("oidc", {})
                _out["oidc"] = {"configured": bool(_oid.get("issuer")), "issuer": _oid.get("issuer"), "client_secret_set": bool(_os.environ.get("RAGOS_OIDC_CLIENT_SECRET"))}
                return self._send(200, {"providers": _out})
            if u.path == "/api/v1/auth/totp/status":
                from security.mfa import totp_enabled as _teG
                return self._send(200, {"totp_enabled": _teG(STORE, ctx.user_id)})
            if u.path == "/api/v1/documents":
                rows = [dict(r) for r in STORE.query("SELECT * FROM documents WHERE tenant_id=? ORDER BY created_at DESC", (ctx.tenant_id,))]
                # v1.20: connector-soft-deleted docs are gone from the
                # list (same rule as retrieval); detail by id still
                # serves them for audit.
                def _not_conn_deleted(r):
                    try: return not json.loads(r.get("metadata_json") or "{}").get("connector_deleted")
                    except Exception: return True
                vis = [r for r in rows if AUTH.doc_visible(ctx, r) and _not_conn_deleted(r)]
                if q.get("search"):
                    _term = q["search"][0].lower()
                    # Only this tenant's visible documents' texts are loaded (never all tenants').
                    _ids = [r["id"] for r in vis]
                    _texts = {}
                    for _i in range(0, len(_ids), 500):
                        _batch = _ids[_i:_i+500]; _ph = ",".join("?" * len(_batch))
                        _texts.update({r["doc_id"]: (r["text_content"] or "").lower() for r in STORE.query(f"SELECT doc_id, text_content FROM canonical_text WHERE doc_id IN ({_ph})", tuple(_batch))})
                    # Audit 4, P2: str() so a legacy wrong-typed title
                    # (stored before the POST type checks) cannot 500
                    # the whole tenant's list again.
                    vis = [r for r in vis if _term in str(r["title"]).lower() or _term in _texts.get(r["id"], "")]
                _sort = q.get("sort", ["created_at"])[0]; _order = q.get("order", ["desc"])[0]
                if _sort not in ("created_at", "title", "size_bytes"): raise RagosError("validation", "sort must be created_at, title or size_bytes", 400)
                vis.sort(key=lambda r: (str(r[_sort]) if _sort == "title" else (r[_sort] or "")), reverse=(_order != "asc"))
                if q.get("format"): vis = [r for r in vis if r["format"] == q["format"][0]]
                pg = self._paginate([{k: r[k] for k in ("id","title","format","version","size_bytes","created_at","updated_at")} for r in vis], q)
                return self._send(200, {"documents": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path == "/api/v1/documents/export":
                import csv as _csv, io as _io
                rows = [dict(r) for r in STORE.query("SELECT * FROM documents WHERE tenant_id=? ORDER BY created_at DESC", (ctx.tenant_id,))]
                vis = [r for r in rows if AUTH.doc_visible(ctx, r)]
                buf = _io.StringIO(); w = _csv.writer(buf); w.writerow(["id", "title", "format", "version", "size_bytes", "created_at", "kb_id"])
                for r in vis: w.writerow([r["id"], r["title"], r["format"], r["version"], r["size_bytes"], r["created_at"], r["kb_id"]])
                self._audit(ctx, "export_csv", "documents", f"rows={len(vis)}")
                return self._send(200, buf.getvalue(), "text/csv")
            if u.path == "/api/v1/transform/profiles":
                ensure_builtin_profiles(STORE, ctx.tenant_id, ctx.user_id)
                return self._send(200, {"profiles": list_profiles(STORE, ctx.tenant_id, ctx.user_id)})
            if u.path.startswith("/api/v1/transform/profiles/") and u.path.endswith("/versions"):
                _pname = u.path.split("/")[5]
                return self._send(200, {"profile": _pname, "versions": profile_versions(STORE, ctx.tenant_id, _pname)})
            if u.path.startswith("/api/v1/documents/") and u.path.endswith("/transform") and len(u.path.split("/")) == 6:
                _did = u.path.split("/")[4]
                _drow = STORE.query_one("SELECT * FROM documents WHERE id=?", (_did,))
                if not _drow or not AUTH.doc_visible(ctx, _drow):
                    raise RagosError("not_found", "document not found", 404)
                import json as _js2
                _meta = _js2.loads(_drow["metadata_json"] or "{}")
                # Transform counter lives in metadata (a documents
                # column would break positional INSERTs elsewhere).
                _tv = _meta.get("transform_version", 1) or 1
                return self._send(200, {"doc_id": _did, "transform_version": _tv,
                                        "report": _meta.get("cleaning"),
                                        "history": transform_doc_history(STORE, ctx.tenant_id, _did)})
            if u.path.startswith("/api/v1/documents/") and u.path.endswith("/raptor") and len(u.path.split("/")) == 6:
                _did = u.path.split("/")[4]
                _drow = STORE.query_one("SELECT * FROM documents WHERE id=?", (_did,))
                # Audit 3, P1-6: RAPTOR summaries are first sentences of
                # chunks; the old route checked tenant only, not ACL.
                if not _drow or not AUTH.doc_visible(ctx, _drow): raise RagosError("not_found", "document not found", 404)
                from indexing.raptor import list_raptor as _lra2
                return self._send(200, {"doc_id": _did, "summaries": _lra2(STORE, ctx, _did)})
            if u.path.startswith("/api/v1/documents/") and len(u.path.split("/")) == 5:
                # Audit 4, P3: the old startswith match returned the
                # document for ANY suffix (/abc/def served abc). The
                # document route is exactly 5 segments.
                doc_id = u.path.split("/")[4]; row = STORE.query_one("SELECT * FROM documents WHERE id=?", (doc_id,))
                if not row or not AUTH.doc_visible(ctx, row): raise RagosError("not_found", "document not found", 404)
                txt = STORE.query_one("SELECT text_content FROM canonical_text WHERE doc_id=?", (doc_id,))
                nch = STORE.query_one("SELECT COUNT(*) c FROM chunks WHERE doc_id=?", (doc_id,))
                import json as _js
                return self._send(200, {"id": row["id"], "title": row["title"], "format": row["format"], "version": row["version"], "size_bytes": row["size_bytes"], "created_at": row["created_at"], "kb_id": row["kb_id"], "chunks": nch["c"], "metadata": _js.loads(row["metadata_json"] or "{}"), "text": txt["text_content"] if txt else ""})
            if u.path == "/api/v1/providers":
                if not ctx.is_admin(): raise RagosError("forbidden", "providers are admin-only", 403)
                return self._send(200, {"providers": [dict(r) for r in STORE.query("SELECT * FROM providers")]})
            if u.path == "/api/v1/models":
                models = list_models(STORE)
                if not ctx.is_admin():
                    for m in models: m.pop("base_url", None)
                return self._send(200, {"models": models})
            if u.path == "/api/v1/kbs":
                pg = self._paginate(list_kbs(STORE, ctx), q); return self._send(200, {"knowledge_bases": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path.startswith("/api/v1/kbs/") and u.path.endswith("/export"):
                kb_id = u.path.split("/")[4]; ex = export_kb(STORE, ctx, kb_id)
                if not ex: raise RagosError("not_found", "kb not found", 404)
                self._audit(ctx, "export_kb", kb_id)
                return self._send(200, ex)
            if u.path == "/api/v1/assistants":
                pg = self._paginate(list_assistants(STORE, ctx), q); return self._send(200, {"assistants": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path == "/api/v1/indexes":
                pg = self._paginate(list_indexes(STORE, ctx), q); return self._send(200, {"indexes": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path == "/api/v1/mcp/clients":
                if not ctx.is_admin(): raise RagosError("forbidden", "MCP clients are admin-only", 403)
                pg = self._paginate([dict(r) for r in STORE.query("SELECT * FROM mcp_clients WHERE tenant_id=?", (ctx.tenant_id,))], q)
                return self._send(200, {"mcp_clients": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path == "/api/v1/agents":
                pg = self._paginate(list_agents(STORE, ctx), q); return self._send(200, {"agents": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path == "/api/v1/curated":
                pg = self._paginate([dict(r) for r in STORE.query("SELECT id,pattern,answer,approved_by FROM curated_answers WHERE tenant_id=?", (ctx.tenant_id,))], q); return self._send(200, {"curated": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path.startswith("/api/v1/chunks/") and u.path.endswith("/links"):
                cid = u.path.split("/")[4]
                crow = STORE.query_one("SELECT * FROM chunks WHERE id=?", (cid,))
                if not crow or crow["tenant_id"] != ctx.tenant_id: raise RagosError("not_found", "chunk not found", 404)
                # Audit 4, P2 (F13): tenancy alone is not enough — links
                # are derived from the chunk's document, so resolve it
                # and require document visibility like annotate/feedback.
                _drow = STORE.query_one("SELECT * FROM documents WHERE id=?", (crow["doc_id"],))
                if not _drow or not AUTH.doc_visible(ctx, _drow): raise RagosError("not_found", "chunk not found", 404)
                return self._send(200, {"links": [dict(r) for r in STORE.query("SELECT * FROM chunk_links WHERE chunk_a=? OR chunk_b=?", (cid, cid))]})
            if u.path == "/api/v1/admin/presets":
                return self._send(200, {"presets": sorted(PRESETS), "detail": PRESETS})
            if u.path == "/api/v1/jobs":
                # Audit 3, P1-19: non-admins saw every tenant user's jobs
                # including their params. Non-admins see only their own.
                # Detail may contain queued content (base64/text) in
                # pending rows, so strip those keys from list output.
                if ctx.is_admin(): pg = self._paginate_sql("jobs", "tenant_id=?", (ctx.tenant_id,), q, order="created_at DESC")
                else: pg = self._paginate_sql("jobs", "tenant_id=? AND user_id=?", (ctx.tenant_id, ctx.user_id), q, order="created_at DESC")
                for _d in pg["items"]:
                    # Audit 4, P2: detail was stripped but params was
                    # returned verbatim — and for pending/retry ingest
                    # jobs params carries the full content_b64/
                    # content_text. Strip the same keys from both.
                    for _col in ("detail", "params"):
                        try:
                            _parsed = json.loads(_d.get(_col) or "{}")
                            if isinstance(_parsed, dict):
                                _parsed = {k: v for k, v in _parsed.items() if k not in ("content_b64", "content_text")}
                                _d[_col] = json.dumps(_parsed)
                        except Exception: pass
                return self._send(200, {"jobs": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path.startswith("/api/v1/jobs/") and u.path.endswith("/result"):
                jid = u.path.split("/")[4]
                _j = STORE.query_one("SELECT * FROM jobs WHERE id=? AND tenant_id=?", (jid, ctx.tenant_id))
                if not _j or (_j["user_id"] != ctx.user_id and not ctx.is_admin()): raise RagosError("not_found", "job not found", 404)
                if _j["status"] != "done": raise RagosError("invalid_state", f"job is {_j['status']}, not done", 409)
                try: _det = json.loads(_j["detail"] or "{}")
                except Exception: _det = {}
                _ref = _det.get("result_ref")
                if not _ref: raise RagosError("not_found", "this job has no stored result artifact", 404)
                _af = os.path.join(ARTIFACTS, ctx.tenant_id, _ref)
                if not _ref.startswith("job_") or ".." in _ref or not os.path.exists(_af): raise RagosError("not_found", "result artifact not found", 404)
                return self._send(200, json.load(open(_af)))
            if u.path == "/api/v1/sessions":
                pg = self._paginate_sql("sessions", "tenant_id=? AND user_id=?", (ctx.tenant_id, ctx.user_id), q, order="created_at DESC")
                return self._send(200, {"sessions": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path.startswith("/api/v1/sessions/") and u.path.endswith("/messages"):
                sid = u.path.split("/")[4]; srow = STORE.query_one("SELECT * FROM sessions WHERE id=? AND tenant_id=?", (sid, ctx.tenant_id))
                if not srow or (srow["user_id"] != ctx.user_id and not ctx.is_admin()): raise RagosError("not_found", "session not found", 404)
                return self._send(200, {"session_id": sid, "messages": [dict(r) for r in STORE.query("SELECT * FROM messages WHERE session_id=? ORDER BY id", (sid,))]})
            if u.path.startswith("/api/v1/workflows/") and u.path.endswith("/runs"):
                wid = u.path.split("/")[4]
                if not STORE.query_one("SELECT id FROM custom_workflows WHERE id=? AND tenant_id=?", (wid, ctx.tenant_id)): raise RagosError("not_found", "workflow not found", 404)
                pg = self._paginate_sql("workflow_runs", "tenant_id=? AND workflow_id=?", (ctx.tenant_id, wid), q, order="created_at DESC")
                pg["items"] = [{k: r[k] for k in ("id", "workflow_id", "question", "status", "created_at") if k in r} for r in pg["items"]]
                return self._send(200, {"runs": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path == "/api/v1/workflows":
                pg = self._paginate([dict(r) for r in STORE.query("SELECT * FROM custom_workflows WHERE tenant_id=?", (ctx.tenant_id,))], q)
                return self._send(200, {"workflows": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"],
                                        "default_pipeline": CFG["workflows"]["default_pipeline"]})
            if u.path == "/api/v1/feedback":
                # Audit 4, P3: feedback was tenant-wide to any user
                # (other users' comments visible). Admins still see all;
                # others see only their own — same own-or-admin rule as
                # jobs/sessions.
                if ctx.is_admin():
                    pg = self._paginate_sql("feedback", "tenant_id=?", (ctx.tenant_id,), q, order="id DESC")
                else:
                    pg = self._paginate_sql("feedback", "tenant_id=? AND user_id=?", (ctx.tenant_id, ctx.user_id), q, order="id DESC")
                return self._send(200, {"feedback": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path == "/api/v1/graph/reports":
                # Audit 4, P1 (F5): list_reports was tenant-only, so a
                # viewer barred from a document by ACL could still read
                # its community report (report text is source-chunk
                # sentences). Filter through visible_reports, the same
                # rule global/drift already use.
                from graph.reports import list_reports as _lr, visible_reports as _vr
                return self._send(200, {"reports": _vr(STORE, ctx, _lr(STORE, ctx.tenant_id))})
            if u.path == "/api/v1/graph/visualisation":
                # Audit 3, P2-37: an unbounded node/edge dump for a large
                # tenant (graph UI). Cap at 5000 each and say so.
                # Audit 4, P1 (F5): the dump was tenant-only — filter
                # to entities/facts visible via a visible source chunk.
                from graph.query import visible_graph as _vg
                _vg_ents, _vg_facts = _vg(STORE, ctx)
                _ents = [dict(r) for r in STORE.query("SELECT id, name, type FROM entities WHERE tenant_id=? LIMIT 5001", (ctx.tenant_id,)) if r["id"] in _vg_ents]
                _facts = [dict(r) for r in STORE.query("SELECT id, subject_id, predicate, object_id FROM facts WHERE tenant_id=? LIMIT 5001", (ctx.tenant_id,)) if r["id"] in _vg_facts]
                _trunc = len(_ents) > 5000 or len(_facts) > 5000
                return self._send(200, {"nodes": _ents[:5000], "edges": [{"subject_id": f["subject_id"], "predicate": f["predicate"], "object_id": f["object_id"]} for f in _facts[:5000]], "truncated": _trunc})
            if u.path.startswith("/api/v1/sessions/") and u.path.endswith("/summary"):
                _sid = u.path.split("/")[4]
                _srow = STORE.query_one("SELECT * FROM sessions WHERE id=? AND tenant_id=?", (_sid, ctx.tenant_id))
                if not _srow or (_srow["user_id"] != ctx.user_id and not ctx.is_admin()): raise RagosError("not_found", "session not found", 404)
                return self._send(200, {"session_id": _sid, "summary": session_summary(STORE, ctx.tenant_id, _sid)})
            if u.path == "/api/v1/graph/communities":
                # Audit 4, P1 (F5): communities were tenant-wide; group
                # only over entities visible via a visible source chunk.
                from graph.query import visible_graph as _vg2
                _vg_ents2, _vg_facts2 = _vg2(STORE, ctx)
                cfg_eff = effective_config(STORE, CFG, ctx.tenant_id)
                return self._send(200, {"communities": communities(STORE, ctx.tenant_id, cfg_eff["graph"].get("community_algorithm", "components"), entity_ids=_vg_ents2),
                                        "algorithm": cfg_eff["graph"].get("community_algorithm", "components")})
            if u.path == "/api/v1/graph/consistency":
                return self._send(200, consistency(STORE, ctx.tenant_id))
            if u.path == "/api/v1/graph/neighbors":
                try: hops = int(q.get("hops", ["2"])[0])
                except ValueError: raise RagosError("validation", "hops must be an integer", 400)
                if hops < 1 or hops > 10: raise RagosError("validation", "hops must be between 1 and 10", 400)
                from retrieval.engine import authorized_chunks as _ac2
                _vis = {c["id"] for c in _ac2(STORE, ctx)[0]}
                return self._send(200, neighbors(STORE, ctx, q.get("entity", [""])[0], hops, visible_chunk_ids=_vis))
            if u.path == "/api/v1/reviews":
                ctx.check("review"); pg = self._paginate_sql("reviews", "tenant_id=?", (ctx.tenant_id,), q, order="id DESC")
                return self._send(200, {"reviews": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path == "/api/v1/audit":
                if not ctx.is_admin(): raise RagosError("forbidden", "audit is admin-only", 403)
                pg = self._paginate_sql("audit", "tenant_id=?", (ctx.tenant_id,), q, order="id DESC")
                return self._send(200, {"audit": pg["items"], "total": pg["total"], "limit": pg["limit"], "offset": pg["offset"]})
            if u.path == "/api/v1/admin/config":
                # Audit pass 3, P1-2: this GET had NO admin check while the
                # POST branch did — any authenticated user could read the
                # effective config, including pg_dsn / redis_url credentials.
                if not ctx.is_admin(): raise RagosError("forbidden", "configuration is admin-only", 403)
                _ec = effective_config(STORE, CFG, ctx.tenant_id)
                # Redact secret-bearing values even for admins: DSNs/URLs
                # belong in environment variables, and a config read must
                # never echo a password back (mask any userinfo in URLs).
                import re as _re
                def _mask_url(_u):
                    if not isinstance(_u, str) or "://" not in _u: return _u
                    return _re.sub(r"(://)[^/@]+@", r"\1***@", _u)
                _st = _ec.get("storage", {})
                if _st.get("pg_dsn"): _st["pg_dsn"] = "***set***"
                if _st.get("redis_url"): _st["redis_url"] = _mask_url(_st["redis_url"])
                if _ec.get("graph", {}).get("neo4j_url"): _ec["graph"]["neo4j_url"] = _mask_url(_ec["graph"]["neo4j_url"])
                if _st.get("qdrant_url"): _st["qdrant_url"] = _mask_url(_st["qdrant_url"])
                return self._send(200, _ec)
            # ---- v1.20 reads: document versions, LLM usage, eval drift
            if u.path.startswith("/api/v1/documents/") and u.path.endswith("/versions") and len(u.path.split("/")) == 6:
                _did = u.path.split("/")[4]
                _row = STORE.query_one("SELECT * FROM documents WHERE id=?", (_did,))
                if not _row or not AUTH.doc_visible(ctx, _row): raise RagosError("not_found", "document not found", 404)
                # Walk back to the chain root via version_of, then
                # forward via superseded_by (bounded: a corrupt cycle
                # must not loop forever).
                _cur = _row; _guard = 0
                while _guard < 1000:
                    _guard += 1
                    try: _m = json.loads(_cur["metadata_json"] or "{}")
                    except Exception: _m = {}
                    _parent = _m.get("version_of")
                    if not _parent: break
                    _next = STORE.query_one("SELECT * FROM documents WHERE id=? AND tenant_id=?", (_parent, ctx.tenant_id))
                    if not _next: break
                    _cur = _next
                _root_id = _cur["id"]
                _chain = []; _cid = _root_id; _guard = 0
                while _cid and _guard < 1000:
                    _guard += 1
                    _r = STORE.query_one("SELECT * FROM documents WHERE id=? AND tenant_id=?", (_cid, ctx.tenant_id))
                    if not _r: break
                    try: _rm = json.loads(_r["metadata_json"] or "{}")
                    except Exception: _rm = {}
                    _chain.append({"id": _r["id"], "title": _r["title"],
                                   "version": _rm.get("version", _r["version"]),
                                   "created_at": _r["created_at"],
                                   "superseded_by": _rm.get("superseded_by"),
                                   "current": not _rm.get("superseded_by")})
                    # Forward step: the next version is the document
                    # whose version_of points at the current one (the
                    # old document's superseded_by points forward, but
                    # it is the NEW document that carries version_of).
                    _nxt = STORE.query_one("SELECT id FROM documents WHERE tenant_id=? AND json_extract(metadata_json, '$.version_of')=?", (ctx.tenant_id, _cid))
                    _cid = _nxt["id"] if _nxt else None
                return self._send(200, {"doc_id": _did, "versions": _chain})
            if u.path == "/api/v1/connectors/presets":
                # Before the detail route below ("/connectors/presets"
                # would otherwise match it as an id): the public
                # preset catalogue for the Admin UI — endpoint shapes
                # and hints only, no secrets are part of a preset.
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                from connectors.presets import preset_metadata as _pm
                return self._send(200, {"presets": _pm()})
            if u.path == "/api/v1/connectors":
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                from connectors.sync import secret_status as _ss, pending_next_runs as _pnr
                from connectors.schedule import schedule_summary as _sched_sum
                _rows = [dict(r) for r in STORE.query("SELECT * FROM connectors WHERE tenant_id=? ORDER BY created_at DESC", (ctx.tenant_id,))]
                _next_runs = _pnr(STORE, ctx.tenant_id)
                _trig = {r["connector_id"] for r in STORE.query(
                    "SELECT t.connector_id AS connector_id FROM connector_triggers t JOIN connectors c ON c.id=t.connector_id WHERE c.tenant_id=?", (ctx.tenant_id,))}
                return self._send(200, {"connectors": [{**r, "config": json.loads(r["config_json"] or "{}"), "last_state": json.loads(r["last_state_json"] or "{}"), "schedule": _sched_sum(json.loads(r["config_json"] or "{}"), r["interval_seconds"]), "next_run_at": _next_runs.get(r["id"]), "trigger_enabled": r["id"] in _trig, **_ss(r["kind"], json.loads(r["config_json"] or "{}"))} for r in _rows]})
            if u.path.startswith("/api/v1/connectors/") and u.path.endswith("/next-runs") and len(u.path.split("/")) == 6:
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _cid = u.path.split("/")[4]
                _conn = STORE.query_one("SELECT * FROM connectors WHERE id=? AND tenant_id=?", (_cid, ctx.tenant_id))
                if not _conn: raise RagosError("not_found", "connector not found", 404)
                from connectors.schedule import schedule_summary as _sched_sum2, next_runs_for_schedule as _nrs2
                import datetime as _dt2
                _cfg = json.loads(_conn["config_json"] or "{}")
                return self._send(200, {"connector_id": _cid, "schedule": _sched_sum2(_cfg, _conn["interval_seconds"]),
                                        "next_runs": _nrs2(_cfg, _conn["interval_seconds"], _dt2.datetime.now(_dt2.timezone.utc), 3)})
            if u.path.startswith("/api/v1/connectors/") and u.path.endswith("/trigger") and len(u.path.split("/")) == 6:
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _cid = u.path.split("/")[4]
                _conn = STORE.query_one("SELECT * FROM connectors WHERE id=? AND tenant_id=?", (_cid, ctx.tenant_id))
                if not _conn: raise RagosError("not_found", "connector not found", 404)
                from connectors.triggers import trigger_status as _tstat
                _st = _tstat(STORE, _cid); _st["connector_id"] = _cid; _st["trigger_url"] = f"/api/v1/connectors/{_cid}/trigger"
                return self._send(200, _st)
            if u.path.startswith("/api/v1/connectors/") and len(u.path.split("/")) == 5:
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _cid = u.path.split("/")[4]
                _conn = STORE.query_one("SELECT * FROM connectors WHERE id=? AND tenant_id=?", (_cid, ctx.tenant_id))
                if not _conn: raise RagosError("not_found", "connector not found", 404)
                from connectors.sync import secret_status as _ss2, pending_next_runs as _pnr2
                from connectors.schedule import schedule_summary as _sched_sum3
                from connectors.triggers import trigger_status as _tstat2
                _d = dict(_conn); _d["config"] = json.loads(_conn["config_json"] or "{}"); _d["last_state"] = json.loads(_conn["last_state_json"] or "{}")
                _d["schedule"] = _sched_sum3(_d["config"], _conn["interval_seconds"])
                _d["next_run_at"] = _pnr2(STORE, ctx.tenant_id).get(_cid)
                _d.update(_tstat2(STORE, _cid))
                _d.update(_ss2(_conn["kind"], _d["config"]))
                return self._send(200, _d)
            if u.path == "/api/v1/admin/usage":
                if not ctx.is_admin(): raise RagosError("forbidden", "usage is admin-only", 403)
                try: _days = int(q.get("days", ["30"])[0])
                except (TypeError, ValueError): raise RagosError("validation", "days must be an integer", 400)
                _days = max(1, min(_days, 365))
                from observability.cost import usage_summary as _us
                return self._send(200, _us(STORE, ctx.tenant_id, _days))
            if u.path == "/api/v1/evals/drift":
                # Compare the last two completed eval jobs' aggregates
                # (tenant-scoped). No stored trend table: the job rows
                # already hold each run's result, so drift is derived.
                _jobs = STORE.query("SELECT detail FROM jobs WHERE tenant_id=? AND kind='evals' AND status='done' ORDER BY updated_at DESC, rowid DESC LIMIT 2", (ctx.tenant_id,))
                _aggs = []
                for _j in _jobs:
                    try: _aggs.append(json.loads(_j["detail"] or "{}").get("result", {}).get("aggregate", {}))
                    except Exception: pass
                if len(_aggs) < 2:
                    return self._send(200, {"drift": None, "note": "need at least two completed eval runs"})
                _new, _old = _aggs[0], _aggs[1]
                _drift = {}
                for _k in sorted(set(_new) | set(_old)):
                    if isinstance(_new.get(_k), (int, float)) and isinstance(_old.get(_k), (int, float)):
                        _drift[_k] = {"from": _old[_k], "to": _new[_k], "delta": round(_new[_k] - _old[_k], 4)}
                return self._send(200, {"drift": _drift, "runs_compared": 2})
            # ---- Enterprise pack (v1.15) reads
            if u.path == "/api/v1/admin/users":
                if not ctx.is_admin(): raise RagosError("forbidden", "user management is admin-only", 403)
                from administration.enterprise import list_users as _lus
                return self._send(200, {"users": _lus(STORE, ctx)})
            if u.path == "/api/v1/admin/api-keys":
                from administration.enterprise import list_api_keys as _lak
                return self._send(200, {"keys": _lak(STORE, ctx)})
            if u.path == "/api/v1/admin/query-log":
                if not ctx.is_admin(): raise RagosError("forbidden", "query log is admin-only", 403)
                from administration.enterprise import list_query_log as _lql
                try: _entries = _lql(STORE, ctx, q.get("limit", ["50"])[0],
                                     q.get("user_id", [None])[0], q.get("status", [None])[0])
                except ValueError as _e: raise RagosError("validation", str(_e), 400)
                return self._send(200, {"entries": _entries})
            if u.path == "/api/v1/admin/analytics":
                if not ctx.is_admin(): raise RagosError("forbidden", "analytics are admin-only", 403)
                from administration.enterprise import analytics as _ana
                try: return self._send(200, _ana(STORE, ctx, q.get("window_days", ["30"])[0]))
                except ValueError as _e: raise RagosError("validation", str(_e), 400)
            if u.path == "/api/v1/admin/eval-datasets":
                if not ctx.is_admin(): raise RagosError("forbidden", "eval datasets are admin-only", 403)
                from administration.enterprise import list_datasets as _lds
                return self._send(200, {"datasets": _lds(STORE, ctx)})
            if u.path == "/api/v1/admin/eval-runs":
                if not ctx.is_admin(): raise RagosError("forbidden", "eval runs are admin-only", 403)
                from administration.enterprise import list_runs as _lrs
                try: return self._send(200, {"runs": _lrs(STORE, ctx, q.get("limit", ["50"])[0])})
                except ValueError as _e: raise RagosError("validation", str(_e), 400)
            if u.path == "/api/v1/admin/webhooks":
                if not ctx.is_admin(): raise RagosError("forbidden", "webhooks are admin-only", 403)
                from administration.enterprise import list_webhooks as _lwh
                return self._send(200, {"webhooks": _lwh(STORE, ctx)})
            if u.path == "/api/v1/admin/webhook-deliveries":
                if not ctx.is_admin(): raise RagosError("forbidden", "webhook deliveries are admin-only", 403)
                from administration.enterprise import list_deliveries as _ldl
                try: return self._send(200, {"deliveries": _ldl(STORE, ctx, q.get("webhook_id", [None])[0], q.get("limit", ["50"])[0])})
                except ValueError as _e: raise RagosError("validation", str(_e), 400)
            if u.path == "/api/v1/admin/database":
                # Database card (admin-only): which backend this deployment
                # uses, and which source won (config beats RAGOS_PG_DSN).
                # The response is redacted by construction: it never
                # contains a secret or a full DSN, only parts safe to show.
                if not ctx.is_admin(): raise RagosError("forbidden", "database settings are admin-only", 403)
                from storage.database import database_status as _dbstat
                return self._send(200, _dbstat(effective_config(STORE, CFG, ctx.tenant_id)))
            if u.path == "/api/v1/access/policies":
                if not ctx.is_admin(): raise RagosError("forbidden", "access policies are admin-only", 403)
                from access.policy import list_policies as _lp
                return self._send(200, {"policies": _lp(STORE, ctx.tenant_id,
                    subject_type=(q.get("subject_type", [None])[0] or None),
                    subject_id=(q.get("subject_id", [None])[0] or None))})
            if u.path == "/api/v1/access/effective":
                # "What can this user / agent / role actually retrieve?"
                # Admins may view anyone; anyone else may only view their
                # own user access (never another user's, never a role's).
                from access.policy import access_summary as _asum
                from security.auth import AuthContext as _AC2, ROLES as _ROLES2
                _stype = (q.get("subject_type", ["user"])[0] or "user")
                _sid = (q.get("subject_id", [""])[0] or "")
                _agent = (q.get("agent_id", [""])[0] or None)
                if not ctx.is_admin():
                    if _stype != "user" or _sid != ctx.user_id or _agent:
                        raise RagosError("forbidden", "non-admins may only view their own access", 403)
                    _view = ctx
                else:
                    if _stype == "role":
                        if _sid not in _ROLES2: raise RagosError("validation", f"unknown role: {_sid}", 400)
                        _view = _AC2("role-view", "role-view", _sid, ctx.tenant_id)
                    elif _stype == "user":
                        if not _sid: raise RagosError("validation", "subject_id is required", 400)
                        _urow = STORE.query_one("SELECT * FROM users WHERE id=? AND tenant_id=?", (_sid, ctx.tenant_id))
                        if not _urow: raise RagosError("not_found", "user not found", 404)
                        _view = _AC2(_urow["id"], _urow["username"], _urow["role"], ctx.tenant_id)
                    elif _stype == "agent":
                        _view = ctx; _agent = _sid
                    else: raise RagosError("validation", "subject_type must be user, agent or role", 400)
                    if _agent and not STORE.query_one("SELECT id FROM agents WHERE id=? AND tenant_id=?", (_agent, ctx.tenant_id)):
                        raise RagosError("not_found", "agent not found", 404)
                return self._send(200, _asum(STORE, _view, _agent))
            if u.path == "/api/v1/retrieval/efficiency":
                if not ctx.is_admin(): raise RagosError("forbidden", "retrieval efficiency is admin-only", 403)
                from access.efficiency import efficiency_report as _er
                try: _wd = int(q.get("window_days", ["30"])[0])
                except ValueError: raise RagosError("validation", "window_days must be an integer", 400)
                return self._send(200, _er(STORE, ctx.tenant_id, _wd))
            if u.path == "/api/v1/retrieval/tuning":
                if not ctx.is_admin(): raise RagosError("forbidden", "retrieval tuning is admin-only", 403)
                from access.efficiency import list_tuning as _lt
                return self._send(200, {"runs": _lt(STORE, ctx.tenant_id)})
            raise RagosError("not_found", "route not found", 404)
        except RagosError as e: self._send(e.status, {"error": e.code, "message": e.message})
        except sqlite3.IntegrityError as e:
            # Audit 3, P1-15 follow-through: a UNIQUE race (duplicate
            # tenant+name, concurrent registration, concurrent dedup)
            # is a client conflict, not a server error.
            sys.stderr.write(f"req={getattr(self, '_req_id', '?')} conflict={e}\n"); self._send(409, {"error": "conflict", "message": "a record with the same unique key already exists"})
        except Exception as e: sys.stderr.write(f"req={getattr(self, '_req_id', '?')} error={type(e).__name__}: {e}\n"); self._send(500, {"error": "internal", "message": "internal error", "request_id": getattr(self, "_req_id", "unknown")})
    def do_POST(self):
        self._req_id = uuid.uuid4().hex[:12]
        try:
            u = urlparse(self.path)
            # Audit 4, P3: the PUT guard ran AFTER body parsing, so an
            # unsupported PUT path with malformed JSON got 400 before
            # the correct 405. The guard needs only the path — check
            # it first, parse the body second.
            if self.command == "PUT":
                _parts = u.path.strip("/").split("/")
                if not ((len(_parts) == 4 and _parts[0] == "api" and _parts[1] == "v1" and _parts[2] in ("kbs", "assistants", "agents", "documents"))
                        or (len(_parts) == 5 and _parts[0] == "api" and _parts[1] == "v1" and _parts[2] == "admin" and _parts[3] == "users")):
                    raise RagosError("method_not_allowed", "PUT is only supported for kbs, assistants, agents, documents and admin users", 405)
            b = self._body()
            if u.path == "/mcp":
                # MCP OUT over HTTP: initialize/ping are unauthenticated; tools require Bearer
                if b.get("method") not in ("initialize", "ping"):
                    ctx_mcp = self._auth(); self._rate(ctx_mcp)
                else:
                    try: ctx_mcp = self._auth()
                    except Exception:
                        from security.auth import AuthContext as _AC
                        ctx_mcp = _AC("system", "mcp-anon", "viewer", "default")
                try: self._access(ctx_mcp)
                except Exception: pass
                handler = MCPHandler(STORE, CFG, EMBEDDER, ctx_mcp, ARTIFACTS)
                resp = handler.handle(b)
                if resp is None: return self._send(200, {"ok": True})
                return self._send(200, resp)
            if u.path == "/api/v1/auth/register":
                self._require(b, "username", "password")
                _ip = self._client_ip(); _now = int(time.time() // 3600)
                with REGISTER_LOCK:
                    _key = (_ip, _now); REGISTER_ATTEMPTS[_key] = REGISTER_ATTEMPTS.get(_key, 0) + 1
                    for _k in list(REGISTER_ATTEMPTS.keys()):
                        if _k[1] < _now: del REGISTER_ATTEMPTS[_k]
                    if REGISTER_ATTEMPTS[_key] > 20: raise RagosError("rate_limited", "too many registrations from this address", 429)
                # P0 fix: self-registration cannot grant admin. First-ever user is the bootstrap
                # admin; later registrations are contributors unless an existing admin creates them.
                by_admin = False; caller = None
                try:
                    caller = AUTH.authenticate(self.headers.get("Authorization")); by_admin = caller.is_admin()
                except Exception: pass
                if AUTH.user_count() == 0: role = b.get("role", "admin")
                elif by_admin: role = b.get("role", "contributor")
                else: role = "contributor"
                # Audit 4, P0 (F1/F2): tenant membership is a privileged
                # grant, not a free-form request field. An authenticated
                # caller can only create users inside their OWN tenant,
                # and only if they are an admin there (an admin of A
                # minting an admin of B was possible; a contributor
                # minting same-tenant accounts is not a supported flow —
                # admins create accounts via /admin/users). An
                # unauthenticated caller may only found a NEW tenant
                # (naming an existing tenant joined it and exposed its
                # documents). Bootstrap (zero users) keeps the old rule.
                if caller is not None and not by_admin: raise RagosError("forbidden", "only an admin may create accounts for an existing tenant", 403)
                _req_tenant = b.get("tenant_id", "default")
                if AUTH.user_count() > 0 and caller is not None:
                    _tenant = caller.tenant_id
                elif AUTH.user_count() > 0:
                    _trow = STORE.query_one("SELECT 1 FROM tenants WHERE id=?", (_req_tenant,))
                    _urow = None if _trow else STORE.query_one("SELECT 1 FROM users WHERE tenant_id=? LIMIT 1", (_req_tenant,))
                    if _trow or _urow: raise RagosError("forbidden", "tenant already exists; ask an admin of that tenant to create your account", 403)
                    _tenant = _req_tenant
                else:
                    _tenant = _req_tenant
                uid = AUTH.register(b["username"], b["password"], _tenant, role, by_admin=by_admin)
                STORE.audit(_tenant, uid, "register", b["username"], f"role={role}", ip=self.client_address[0] if self.client_address else "", request_id=self._req_id)
                return self._send(200, {"user_id": uid, "role": role})
            if u.path == "/api/v1/auth/login":
                self._require(b, "username", "password")
                _ip = self._client_ip()
                tok, ctx, pend = AUTH.login_step1(b["username"], b["password"], ip=_ip)
                if pend: return self._send(200, {"need_2fa": True, "pending_token": pend})
                self._audit(ctx, "login", ctx.username)
                return self._send(200, {"token": tok, "role": ctx.role, "tenant_id": ctx.tenant_id})
            if u.path == "/api/v1/auth/2fa/verify":
                self._require(b, "pending_token", "code")
                tok, ctx = AUTH.verify_2fa(b["pending_token"], b["code"]); return self._send(200, {"token": tok, "role": ctx.role, "tenant_id": ctx.tenant_id})
            if u.path == "/api/v1/auth/forgot-password":
                self._require(b, "username")
                # Audit pass 3, P2-2: forgot-password was unthrottled, so an
                # attacker could flood a victim's mailbox and keep
                # invalidating their legitimate reset token. 10/IP/hour.
                _fip = self._client_ip(); _fnow = int(time.time() // 3600)
                FORGOT_ATTEMPTS[(_fip, _fnow)] = FORGOT_ATTEMPTS.get((_fip, _fnow), 0) + 1
                for _k in list(FORGOT_ATTEMPTS.keys()):
                    if _k[1] < _fnow: del FORGOT_ATTEMPTS[_k]
                if FORGOT_ATTEMPTS[(_fip, _fnow)] > 10: raise RagosError("rate_limited", "too many password-reset requests from this address", 429)
                _row = STORE.query_one("SELECT id FROM users WHERE username=?", (b["username"],))
                if _row:
                    from security.mfa import create_reset_token as _crt, send_reset_email as _sre
                    _tok = _crt(STORE, _row["id"])
                    _em = STORE.query_one("SELECT email FROM user_security WHERE user_id=?", (_row["id"],))
                    try: _sre(CFG, (_em or {}).get("email") if _em else None, _tok)
                    except Exception as _se: sys.stderr.write(f"password-reset email failed for user {_row['id']}: {_se}\n")
                return self._send(200, {"ok": True, "note": "If the account exists and SMTP is configured, a reset token was emailed; otherwise ask an admin to reset it."})
            if u.path == "/api/v1/auth/reset-password/self":
                self._require(b, "username", "token", "new_password")
                from security.mfa import consume_reset_token as _cons
                from security.auth import hash_pw as _hp
                _uid = _cons(STORE, b["username"], b["token"], b["new_password"])
                # Audit 4: non-string new_password crashed len() with a
                # 500; validate the type before the length, as elsewhere.
                if not isinstance(b["new_password"], str) or len(b["new_password"]) < AUTH.password_min_length: raise RagosError("weak_password", "password too short", 400)
                import secrets as _sec
                _salt = _sec.token_hex(16); STORE.execute("UPDATE users SET pw_hash=?, salt=? WHERE id=?", (_hp(b["new_password"], _salt), _salt, _uid))
                STORE.execute("UPDATE user_security SET reset_token_hash=NULL, reset_expires=NULL WHERE user_id=?", (_uid,)); AUTH.revoke_user(_uid)
                return self._send(200, {"reset": True})
            if u.path == "/api/v1/auth/oidc/login":
                if not (CFG.get("oidc", {}) or {}).get("issuer"): raise RagosError("oidc_not_configured", "OIDC issuer is not configured", 400)
                from security.oidc import authorize_url as _au
                _state = __import__("secrets").token_urlsafe(16); _nonce = __import__("secrets").token_urlsafe(16)
                # Audit 4, P3: sweep expired OIDC states (they were
                # never pruned; single-use pop only removes used ones).
                for _s in list(OIDC_STATE):
                    if time.time() > OIDC_STATE[_s][1]: del OIDC_STATE[_s]
                OIDC_STATE[_state] = (_nonce, time.time() + 600)
                _url, _disc = _au(CFG, _state, _nonce); return self._send(200, {"authorize_url": _url, "state": _state})
            if u.path == "/api/v1/auth/oidc/callback":
                self._require(b, "code", "state")
                _st = OIDC_STATE.pop(b["state"], None)
                if not _st or time.time() > _st[1]: raise RagosError("bad_state", "OIDC state expired or unknown", 400)
                from security.oidc import exchange_and_verify as _ev
                _claims = _ev(CFG, b["code"], nonce=_st[0])
                _email = _claims.get("email") or _claims.get("sub")
                _row = STORE.query_one("SELECT * FROM users WHERE username=?", (_email,))
                if not _row:
                    _tenant = (CFG.get("oidc", {}) or {}).get("tenant", "default")
                    AUTH.register(_email, __import__("secrets").token_urlsafe(24), _tenant, "contributor", by_admin=True)
                    _row = STORE.query_one("SELECT * FROM users WHERE username=?", (_email,))
                # Audit 4, P2 (F14): a disabled account must not get a
                # session from the OIDC callback either.
                try:
                    _dis = _row["disabled"]
                except Exception:
                    _dis = 0
                if _dis: raise RagosError("forbidden", "account disabled", 403)
                tok, ctx = AUTH._issue(_row); return self._send(200, {"token": tok, "role": ctx.role, "tenant_id": ctx.tenant_id, "oidc_sub": _claims.get("sub")})
            if u.path == "/api/v1/auth/refresh":
                tok2, ctx2 = AUTH.refresh(self.headers.get("Authorization")); return self._send(200, {"token": tok2, "role": ctx2.role, "tenant_id": ctx2.tenant_id})
            if u.path == "/api/v1/auth/change-password":
                ctx0 = self._auth(); self._require(b, "current_password", "new_password")
                AUTH.change_password(ctx0.username, b["current_password"], b["new_password"]); self._audit(ctx0, "change_password", ctx0.username); return self._send(200, {"changed": True, "note": "All sessions for this user were revoked; sign in again."})
            if u.path == "/api/v1/auth/reset-password":
                ctx0 = self._auth()
                if not ctx0.is_admin(): raise RagosError("forbidden", "password reset is admin-only", 403)
                self._require(b, "username", "new_password")
                # Audit pass 3, P1-7: reset was looked up by globally-unique
                # username with no tenant check, so a tenant admin could
                # take over another tenant's account. Target must be in the
                # caller's tenant (cross-tenant reset needs a super-admin,
                # which this deployment model does not have).
                _trow = STORE.query_one("SELECT tenant_id FROM users WHERE username=?", (b["username"],))
                if not _trow: raise RagosError("not_found", "user not found", 404)
                if _trow["tenant_id"] != ctx0.tenant_id: raise RagosError("forbidden", "cannot reset a user from another tenant", 403)
                AUTH.admin_reset_password(b["username"], b["new_password"]); self._audit(ctx0, "admin_reset_password", b["username"]); return self._send(200, {"reset": True})
            if u.path == "/api/v1/auth/logout":
                ctx = self._auth()
                # Audit 4, P2 (F8): logout used to delete only session
                # tokens, so logging out with an API key reported
                # success while the key stayed live. Revoke the
                # presented key when the caller authenticated with one
                # (UI logout uses session tokens and is unaffected).
                _auth_h = self.headers.get("Authorization") or ""
                _raw = _auth_h[7:].strip() if _auth_h.startswith("Bearer ") else ""
                _key_revoked = False
                if _raw:
                    from administration.enterprise import revoke_api_key_by_raw as _rkr
                    _key_revoked = _rkr(STORE, ctx, _raw)
                AUTH.logout(self.headers.get("Authorization")); self._audit(ctx, "logout", ctx.username)
                return self._send(200, {"logged_out": True, "credential_revoked": "api_key" if _key_revoked else "session"})
            if u.path.startswith("/api/v1/connectors/") and u.path.endswith("/trigger") and len(u.path.split("/")) == 6:
                # v1.22: webhook trigger — the ONLY unauthenticated
                # connector route. Authorization is the per-connector
                # token in X-Connector-Trigger (256-bit, hashed at
                # rest, constant-time compared); the connector id in
                # the path authorizes nothing by itself. The trigger
                # only enqueues a job (deduped, cooldown-gated) — it
                # never executes inline, and the job runs under the
                # connector creator's role, so a disabled creator's
                # triggered syncs fail like any other job.
                _cid = u.path.split("/")[4]
                _conn = STORE.query_one("SELECT * FROM connectors WHERE id=?", (_cid,))
                if not _conn: raise RagosError("not_found", "connector not found", 404)
                if not _conn["enabled"]: raise RagosError("validation", "connector is disabled", 400)
                from connectors.triggers import verify_trigger as _vt, mark_triggered as _mt
                _vt(STORE, _cid, self.headers.get("X-Connector-Trigger"))
                from connectors.sync import enqueue_connector_sync as _ecs2
                _jid, _created = _ecs2(STORE, _conn["tenant_id"], _cid, _conn["created_by"])
                _mt(STORE, _cid)
                STORE.audit(_conn["tenant_id"], _conn["created_by"], "connector_trigger", _cid, "via webhook trigger token",
                            ip=self.client_address[0] if self.client_address else "", request_id=self._req_id)
                return self._send(201 if _created else 200, {"job_id": _jid, "connector_id": _cid, "status": "pending" if _created else "already_pending"})
            ctx = self._auth(); self._rate(ctx)
            self._access(ctx)
            if u.path == "/api/v1/query" and isinstance(b, dict):
                # Observability flag for _send (see there): question +
                # start time + caller, so the response can be logged.
                # Audit 4: (b.get("question") or "")[:500] crashed with a
                # 500 when question was a non-string (e.g. a number),
                # before the route's own validation could return a 400.
                # Coerce for logging only; validation still rejects it.
                _lq = b.get("question")
                self._log_query = {"question": (str(_lq) if isinstance(_lq, str) else "")[:500], "t0": time.time(),
                                   "tenant": ctx.tenant_id, "user": ctx.user_id}
            if u.path == "/api/v1/auth/totp/setup":
                # Audit pass 3, P2-11: setup previously needed only a
                # session, so a hijacked session could rotate the victim's
                # TOTP secret and persist access. Require the current
                # password (or, when TOTP is already enabled, a valid code).
                from security.mfa import setup_totp as _st2, totp_enabled as _te3, verify_code as _vc3
                _u = STORE.query_one("SELECT pw_hash, salt FROM users WHERE id=?", (ctx.user_id,))
                _ok = False
                if b.get("current_password") and _u:
                    from security.auth import hash_pw as _hp3
                    import hmac as _hm3
                    _ok = _hm3.compare_digest(_hp3(b["current_password"], _u["salt"]), _u["pw_hash"])
                if not _ok and _te3(STORE, ctx.user_id):
                    _sr = STORE.query_one("SELECT totp_secret FROM user_security WHERE user_id=?", (ctx.user_id,))
                    if _sr and b.get("code") and _vc3(_sr["totp_secret"], b["code"]): _ok = True
                if not _ok: raise RagosError("forbidden", "totp setup requires your current password (or a valid totp code if already enabled)", 403)
                return self._send(200, _st2(STORE, ctx.user_id, ctx.username))
            if u.path == "/api/v1/auth/totp/enable":
                self._require(b, "code")
                from security.mfa import enable_totp as _et2
                return self._send(200, _et2(STORE, ctx.user_id, b["code"]))
            if u.path == "/api/v1/auth/totp/disable":
                self._require(b, "code")
                from security.mfa import verify_code as _vc2
                _srow = STORE.query_one("SELECT totp_secret FROM user_security WHERE user_id=?", (ctx.user_id,))
                if not _srow or not _vc2(_srow["totp_secret"], b["code"]): raise RagosError("bad_totp", "invalid totp code", 401)
                STORE.execute("UPDATE user_security SET totp_enabled=0 WHERE user_id=?", (ctx.user_id,)); return self._send(200, {"totp_enabled": False})
            if u.path == "/api/v1/auth/totp/status":
                from security.mfa import totp_enabled as _te2
                return self._send(200, {"totp_enabled": _te2(STORE, ctx.user_id)})
            if u.path == "/api/v1/embedding/probe":
                _v = EMBEDDER.embed(["probe"]); return self._send(200, {"provider": getattr(EMBEDDER, "name", "unknown"), "dim": len(_v[0]), "status": "ok"})
            if u.path == "/api/v1/vector/health":
                from storage.vector import vector_store_for as _vsf3
                _ecfg = effective_config(STORE, CFG, ctx.tenant_id)
                _vs3 = _vsf3(_ecfg)
                if not _vs3:
                    _vs_name = _ecfg.get("storage", {}).get("vector_store", "sqlite")
                    return self._send(200, {"vector_store": _vs_name, "status": "ok" if _vs_name == "sqlite" else "unknown_backend"})
                _backend = _ecfg.get("storage", {}).get("vector_store", "qdrant")
                try:
                    _h = _vs3.health()
                    return self._send(200, {"vector_store": _backend, "status": "ok", **(_h if isinstance(_h, dict) else {})})
                except Exception as _e: return self._send(200, {"vector_store": _backend, "status": "unreachable", "error": str(_e)[:200]})
            if u.path == "/api/v1/vector/sync":
                if not ctx.is_admin(): raise RagosError("forbidden", "vector sync is admin-only", 403)
                from storage.vector import vector_store_for as _vsf4
                _vs4 = _vsf4(effective_config(STORE, CFG, ctx.tenant_id))
                if not _vs4: return self._send(200, {"vector_store": "sqlite", "synced": 0})
                # Audit 4, P2: the old code materialised the tenant's
                # entire embedding set in memory, then upserted in
                # batches. Page by chunk_id keyset (stable under
                # concurrent inserts; OFFSET would skip/double rows).
                from storage.store import unpack_vec as _uv
                _synced = 0; _last = None; _dim = None
                while True:
                    if _last is None:
                        _page = STORE.query("SELECT e.chunk_id, e.vec, c.tenant_id, c.doc_id FROM embeddings e JOIN chunks c ON c.id=e.chunk_id WHERE c.tenant_id=? ORDER BY e.chunk_id LIMIT 256", (ctx.tenant_id,))
                    else:
                        _page = STORE.query("SELECT e.chunk_id, e.vec, c.tenant_id, c.doc_id FROM embeddings e JOIN chunks c ON c.id=e.chunk_id WHERE c.tenant_id=? AND e.chunk_id > ? ORDER BY e.chunk_id LIMIT 256", (ctx.tenant_id, _last))
                    if not _page: break
                    if _dim is None:
                        _dim = len(_uv(_page[0]["vec"])); _vs4.ensure_collection(_dim)
                    _vs4.upsert([(_r["chunk_id"], _uv(_r["vec"]), _r["tenant_id"], _r["doc_id"]) for _r in _page])
                    _synced += len(_page); _last = _page[-1]["chunk_id"]
                    if len(_page) < 256: break
                if _dim is None: _vs4.ensure_collection(CFG["embedding"]["dim"])
                return self._send(200, {"vector_store": effective_config(STORE, CFG, ctx.tenant_id).get("storage", {}).get("vector_store", "qdrant"), "synced": _synced})
            if u.path == "/api/v1/documents":
                self._require(b, "title")
                # Audit 4, P2: wrong-typed fields 500'd downstream (an
                # int title was stored, then the document list crashed
                # on title.lower() for the whole tenant; an int format
                # crashed fmt.lower() in ingest; a non-list acl_roles
                # crashed set()). Validate types here, up front.
                if not isinstance(b["title"], str): raise RagosError("validation", "title must be a string", 400)
                if b.get("format") is not None and not isinstance(b["format"], str): raise RagosError("validation", "format must be a string", 400)
                if b.get("content_b64") is not None and not isinstance(b["content_b64"], str): raise RagosError("validation", "content_b64 must be a string", 400)
                if b.get("content_text") is not None and not isinstance(b["content_text"], str): raise RagosError("validation", "content_text must be a string", 400)
                if b.get("metadata") is not None and not isinstance(b["metadata"], dict): raise RagosError("validation", "metadata must be an object", 400)
                if b.get("acl_roles") is not None and not isinstance(b["acl_roles"], list): raise RagosError("validation", "acl_roles must be a list", 400)
                try: data = base64.b64decode(b["content_b64"], validate=True) if b.get("content_b64") else b.get("content_text", "").encode()
                except Exception: raise RagosError("validation", "content_b64 is not valid base64", 400)
                if not data: raise RagosError("validation", "document content is empty", 400)
                from security.auth import ROLES as _ROLES
                if b.get("acl_roles") and not set(b["acl_roles"]).issubset(set(_ROLES)): raise RagosError("validation", "acl_roles must be known roles", 400)
                if b.get("acl_users") and not isinstance(b["acl_users"], list): raise RagosError("validation", "acl_users must be a list", 400)
                cfg_eff = self._cfg_for(ctx, b)
                if b.get("kb_id"):
                    if not STORE.query_one("SELECT id FROM kbs WHERE id=? AND tenant_id=?", (b["kb_id"], ctx.tenant_id)): raise RagosError("not_found", "kb not found", 404)
                    cfg_eff = kb_config(STORE, cfg_eff, ctx, b["kb_id"])
                    # RAGFlow invariant: one embedding model per KB. A KB whose
                    # config names a different model cannot accept documents
                    # embedded with this server's model (else retrieval mixes spaces).
                    _kbrow = get_kb(STORE, ctx, b["kb_id"])
                    _kbmodel = (_kbrow.get("config") or {}).get("embedding", {}).get("model") if isinstance((_kbrow.get("config") or {}).get("embedding"), dict) else None
                    if _kbmodel and _kbmodel != EMBEDDER.name: raise RagosError("validation", f"kb embedding model ({_kbmodel}) does not match this server's embedding model ({EMBEDDER.name}); re-indexing would be required", 400)
                # Audit 3, P2-5: ingest() now resolves dedup races
                # itself (IntegrityError -> reused); the old route catch
                # looked up by title only (wrong row for same-title
                # different-content docs) and returned doc_id None with
                # 200 when the lookup missed. Backstop only, with the
                # correct identity key and 409 when truly unresolvable.
                try:
                    res = ingest(STORE, cfg_eff, EMBEDDER, ARTIFACTS, ctx, b["title"], b.get("format", "txt"), data,
                                 b.get("metadata"), b.get("acl_roles"), b.get("acl_users"),
                                 chunk_method=b.get("chunk_method"), delimiter=b.get("delimiter"),
                                 transform=self._resolve_transform(ctx, cfg_eff, b))
                except sqlite3.IntegrityError:
                    from common.util import content_hash as _ch2
                    row = STORE.query_one("SELECT * FROM documents WHERE tenant_id=? AND title=? AND content_hash=?", (ctx.tenant_id, b["title"], _ch2(data)))
                    if not row: raise RagosError("conflict", "document insert conflicted but no matching document found", 409)
                    res = {"doc_id": row["id"], "reused": True, "chunks": 0, "version": row["version"]}
                # No-steal: a reused document keeps its original KB.
                if b.get("kb_id") and not res.get("reused"): STORE.execute("UPDATE documents SET kb_id=? WHERE id=?", (b["kb_id"], res["doc_id"]))
                return self._send(200 if res.get("reused") else 201, res)
            if u.path == "/api/v1/query/stream":
                self._check_question(b); cfg_eff = self._cfg_for(ctx, b)
                filters = self._filters(b)
                if b.get("kb_id"): filters["kb_id"] = b["kb_id"]
                _t0 = time.time()
                _ret = retrieve(STORE, cfg_eff, EMBEDDER, ctx, b["question"], filters=filters)
                from generation.grounded import build_citations as _bcS, deterministic_answer as _daS
                _cites = _bcS(_ret["results"][:cfg_eff["generation"]["max_citations"]])
                _ans = _daS(b["question"], _ret["results"][:cfg_eff["generation"]["max_citations"]], _cites, cfg_eff)
                self.send_response(200); self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache"); self._security_headers(); self.end_headers()
                try:
                    for _ev in ({"event": "retrieval", "results": _ret["results"]},
                                {"event": "answer", "answer": _ans},
                                {"event": "done"}):
                        self.wfile.write(f"data: {json.dumps(_ev, default=str)}\n\n".encode()); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # Audit 4, P3: a client disconnect mid-stream used
                    # to escape to the generic handler after headers
                    # were sent (noisy, no response possible). A
                    # disconnect is not an error worth logging loudly,
                    # and nothing is logged for it either.
                    return None
                # Audit 4, P3: the stream route bypassed observability
                # (logging lives in _send, which SSE never uses), so
                # streamed queries were invisible in analytics. Log
                # directly, with the same field semantics as _send.
                try:
                    from administration.enterprise import log_query as _lqS
                    _evn = len(_ret["results"]); _ncn = len(_cites)
                    _lqS(STORE, ctx.tenant_id, ctx.user_id, b["question"], None,
                         _evn, _ncn, (_ncn / _evn if _evn else None),
                         round((time.time() - _t0) * 1000, 1), "ok")
                except Exception: pass
                return None
            if u.path == "/api/v1/query":
                ctx.check("query")
                self._check_question(b)
                cfg_eff = self._cfg_for(ctx, b)
                filters = self._filters(b)
                if b.get("kb_id"): filters["kb_id"] = b["kb_id"]
                if cfg_eff.get("agents", {}).get("curated_first", True):
                    cur = curated_lookup(STORE, ctx, b["question"])
                    if cur: return self._send(200, {"question": b["question"], "curated": cur, "source": "human_curated"})
                if b.get("engine") in ("global", "drift"):
                    from graph.reports import global_query as _gq2, drift_query as _dq2
                    _fn = _gq2 if b["engine"] == "global" else _dq2
                    return self._send(200, _fn(STORE, cfg_eff, EMBEDDER, ctx, b["question"]))
                if b.get("engine") in ("naive", "local", "hybrid", "mix"):
                    from retrieval.dual import dual_retrieve as _dr2
                    from generation.grounded import build_citations as _bcD, deterministic_answer as _daD
                    _d = _dr2(STORE, cfg_eff, EMBEDDER, ctx, b["question"], mode=b["engine"])
                    _c = _bcD(_d["results"][:cfg_eff["generation"]["max_citations"]])
                    return self._send(200, {**_d, "answer": _daD(b["question"], _d["results"][:cfg_eff["generation"]["max_citations"]], _c, cfg_eff)})
                if b.get("engine") == "raptor":
                    from indexing.raptor import raptor_query as _rq
                    from generation.grounded import build_citations as _bcR, deterministic_answer as _daR
                    _r = _rq(STORE, cfg_eff, EMBEDDER, ctx, b["question"])
                    _c = _bcR(_r["results"][:cfg_eff["generation"]["max_citations"]])
                    return self._send(200, {**_r, "answer": _daR(b["question"], _r["results"][:cfg_eff["generation"]["max_citations"]], _c, cfg_eff)})
                if b.get("engine") in ("subquestion", "router", "summary", "multi_step", "fusion"):
                    return self._send(200, run_query_engine(STORE, cfg_eff, EMBEDDER, ctx, b["engine"], b["question"]))
                if b.get("engine") == "agentic":
                    return self._send(200, agentic_answer(STORE, cfg_eff, EMBEDDER, ctx, b["question"], filters=filters))
                if b.get("engine") == "corrective":
                    ret = corrective_retrieve(STORE, cfg_eff, EMBEDDER, ctx, b["question"], filters=filters)
                    from generation.grounded import build_citations as _bc, deterministic_answer as _da
                    cites = _bc(ret["results"][:cfg_eff["generation"]["max_citations"]])
                    return self._send(200, {"retrieval": ret, "answer": _da(b["question"], ret["results"][:cfg_eff["generation"]["max_citations"]], cites, cfg_eff)})
                if b.get("engine") == "adaptive":
                    complexity = classify_query(b["question"])
                    if complexity == "simple":
                        cfg2 = dict(cfg_eff); cfg2["retrieval"] = {**cfg_eff["retrieval"], "strategy": "lexical", "top_k": 5, "graph_enabled": False}
                        return self._send(200, {"complexity": complexity, **run_query(STORE, cfg2, EMBEDDER, ctx, b["question"], filters=filters)})
                    if complexity == "complex":
                        return self._send(200, {"complexity": complexity, **agentic_answer(STORE, cfg_eff, EMBEDDER, ctx, b["question"], filters=filters)})
                    return self._send(200, {"complexity": complexity, **run_query(STORE, cfg_eff, EMBEDDER, ctx, b["question"], filters=filters)})
                if b.get("engine") in ("multi_query", "parent"):
                    variants = multi_query_variants(b["question"], cfg_eff) if b.get("engine") == "multi_query" else [b["question"]]
                    vrets = [__import__("retrieval.engine", fromlist=["retrieve"]).retrieve(STORE, cfg_eff, EMBEDDER, ctx, v, filters=filters) for v in variants]
                    fused = fuse_variant_results(vrets, cfg_eff["retrieval"]["top_k"]) if b.get("engine") == "multi_query" else vrets[0]["results"]
                    if b.get("engine") == "parent": fused = parent_expand(STORE, ctx, fused)
                    from generation.grounded import build_citations as _bc2, deterministic_answer as _da2
                    cites = _bc2(fused[:cfg_eff["generation"]["max_citations"]])
                    return self._send(200, {"engine": b["engine"], "variants": variants, "results": fused, "answer": _da2(b["question"], fused[:cfg_eff["generation"]["max_citations"]], cites, cfg_eff)})
                if b.get("postprocessor") in ("mmr", "lost_in_the_middle", "long_context_reorder"):
                    from ranking.post import mmr_select as _mmr, lost_in_the_middle as _litm
                    _ret = retrieve(STORE, cfg_eff, EMBEDDER, ctx, b["question"], filters=filters)
                    if b["postprocessor"] == "mmr":
                        # Audit 4, P2: unguarded float() 500'd on a
                        # non-numeric mmr_lambda. Type-validate only
                        # (mmr_select owns the range semantics).
                        try: _ml = float(b.get("mmr_lambda", 0.5))
                        except (TypeError, ValueError): raise RagosError("validation", "mmr_lambda must be a number", 400)
                        _res = _mmr(STORE, _ret["results"], lambda_param=_ml, top_k=cfg_eff["retrieval"]["top_k"])
                    else:
                        _res = _litm(_ret["results"])[:cfg_eff["retrieval"]["top_k"]]
                    from generation.grounded import build_citations as _bcP, deterministic_answer as _daP
                    _c = _bcP(_res[:cfg_eff["generation"]["max_citations"]])
                    return self._send(200, {"postprocessor": b["postprocessor"], "results": _res, "answer": _daP(b["question"], _res[:cfg_eff["generation"]["max_citations"]], _c, cfg_eff)})
                # Audit 4, P3: an unknown engine silently fell through
                # to the default pipeline, so a typo'd engine looked
                # like a successful standard query. Every known engine
                # is dispatched above; anything else named here is a
                # client error (absent engine still means default).
                if b.get("engine") is not None: raise RagosError("validation", f"unknown engine: {b['engine']}", 400)
                import copy as _copy
                _q = b["question"]; _cfg_q = cfg_eff; _sqinfo = None; _idx_mode = None
                if b.get("self_query"):
                    from retrieval.selfquery import parse_self_query as _psq2
                    _sqinfo = _psq2(b["question"]); _q = _sqinfo["remaining_question"]; filters = {**_sqinfo["filters"], **filters}
                _kb_for_mode = filters.get("kb_id") or b.get("kb_id")
                if _kb_for_mode:
                    _kbrow = get_kb(STORE, ctx, _kb_for_mode)
                    if _kbrow:
                        _idx_mode = (_kbrow.get("config") or {}).get("indexing_mode")
                        if _idx_mode == "economy":
                            _cfg_q = _copy.deepcopy(cfg_eff); _cfg_q["retrieval"].update({"strategy": "lexical", "rerank": False, "graph_enabled": False})
                        elif _idx_mode == "high_quality":
                            _cfg_q = _copy.deepcopy(cfg_eff); _cfg_q["retrieval"].update({"strategy": "hybrid", "rerank": True, "graph_enabled": True})
                out = run_query(STORE, _cfg_q, EMBEDDER, ctx, _q, profile=b.get("profile", "general"),
                                  mode=b.get("mode"), manual=b.get("model"), confidential=b.get("confidential", False),
                                  use_graph=b.get("use_graph", _cfg_q["retrieval"]["graph_enabled"]),
                                  filters=filters)
                if _sqinfo: out["self_query"] = _sqinfo
                if _idx_mode: out["indexing_mode"] = _idx_mode
                if b.get("synthesis") in ("simple", "refine", "compact", "tree_summarize", "accumulate"):
                    from llamaindex.indexes import synthesize as _syn
                    out["synthesis"] = _syn(b["question"], out["retrieval"]["results"], b["synthesis"])
                    out["synthesis_mode"] = b["synthesis"]
                out["annotations"] = annotations_for(STORE, ctx.tenant_id, [r["chunk_id"] for r in out["retrieval"]["results"]])
                return self._send(200, out)
            if u.path == "/api/v1/graph/reports/generate":
                ctx.check("upload"); from graph.reports import generate_community_reports as _gcr
                _cfg = effective_config(STORE, CFG, ctx.tenant_id)
                _summ = None
                if b.get("use_llm"):
                    # LLM-written reports only when a routed model actually exists;
                    # otherwise summarise_fn returns None and reports stay deterministic.
                    def _summ(entities, fact_lines, texts):
                        from orchestration.routing import resolve as _res, CB as _CB
                        from providers.adapters import adapter_for as _ad
                        _routed = _res(STORE, _cfg, "answer")
                        for _cand in ([_routed["model"]] + _routed["fallback"]) if _routed["model"] else []:
                            if not _cand: continue
                            try:
                                _prompt = ("Summarise this knowledge-graph community in 3-5 sentences, using ONLY the facts and evidence below. Do not invent facts.\nEntities: " + ", ".join(entities) + "\nFacts: " + "; ".join(fact_lines) + "\nEvidence: " + " ".join(texts))
                                return _ad(_cand["kind"], _cand["base_url"]).generate(_cand["model_id"], _prompt, _cfg["generation"])
                            except Exception: _CB.record_failure(_cand["model_id"]); continue
                        return None
                return self._send(200, {"reports": _gcr(STORE, ctx.tenant_id, _cfg["graph"].get("community_algorithm", "components"), summarise_fn=_summ)})
            if u.path == "/api/v1/graph/neo4j/sync":
                ctx.check("upload"); from graph.neo4j import client_for as _ncf
                _nc = _ncf(effective_config(STORE, CFG, ctx.tenant_id))
                if not _nc: return self._send(200, {"status": "not_configured"})
                return self._send(200, {"status": "ok", **_nc.sync(STORE, ctx.tenant_id)})
            if u.path == "/api/v1/graph/neo4j/neighbours":
                # Audit 4, P2 (F12): this route had no permission check
                # and the Neo4j mirror carries no per-document ACL, while
                # the REST neighbours endpoint filters through visible
                # chunks. Gate on query, then name-filter the mirror's
                # output to entities that appear in a fact sourced from
                # a chunk visible to the caller — output names are then
                # a subset of names the caller can already see, never a
                # new leak. (Name-level filtering is the sound
                # approximation here: the mirror stores names, not
                # chunk provenance.)
                ctx.check("query")
                self._require(b, "name")
                # Audit 4, P2: unguarded int(hops) 500'd on non-numeric
                # input, and a numeric hops was unbounded (the REST
                # neighbours route clamps 1..10). Validate up front,
                # before the client call, so the check holds even when
                # no Neo4j mirror is configured.
                try: _hops3 = int(b.get("hops", 1))
                except (TypeError, ValueError): raise RagosError("validation", "hops must be an integer", 400)
                if not 1 <= _hops3 <= 10: raise RagosError("validation", "hops must be 1..10", 400)
                from graph.neo4j import client_for as _ncf2
                _nc2 = _ncf2(effective_config(STORE, CFG, ctx.tenant_id))
                if not _nc2: return self._send(200, {"status": "not_configured", "neighbours": []})
                from retrieval.engine import authorized_chunks as _ac3
                _vis3 = {c["id"] for c in _ac3(STORE, ctx)[0]}
                _src3 = {}
                for _r3 in STORE.query("SELECT fs.fact_id, fs.chunk_id FROM fact_sources fs JOIN facts f ON f.id=fs.fact_id WHERE f.tenant_id=?", (ctx.tenant_id,)):
                    _src3.setdefault(_r3["fact_id"], []).append(_r3["chunk_id"])
                _vis_fact_ids3 = {fid for fid, cids in _src3.items() if set(cids) & _vis3}
                _vis_ent_ids3 = set()
                for _fr3 in STORE.query("SELECT id, subject_id, object_id FROM facts WHERE tenant_id=?", (ctx.tenant_id,)):
                    if _fr3["id"] in _vis_fact_ids3:
                        _vis_ent_ids3.add(_fr3["subject_id"]); _vis_ent_ids3.add(_fr3["object_id"])
                _vis_names3 = {r["name"] for r in STORE.query("SELECT id, name FROM entities WHERE tenant_id=?", (ctx.tenant_id,)) if r["id"] in _vis_ent_ids3}
                _neigh3 = _nc2.neighbours(b["name"], _hops3)
                return self._send(200, {"status": "ok", "neighbours": [n for n in _neigh3 if n.get("name") in _vis_names3]})
            if u.path == "/api/v1/storage/object/health":
                from storage.object import s3_for as _s3h
                _s3h2 = _s3h(effective_config(STORE, CFG, ctx.tenant_id))
                if not _s3h2: return self._send(200, {"object_store": "local", "status": "ok"})
                return self._send(200, {"object_store": "s3", **_s3h2.health()})
            if u.path == "/api/v1/graph/global":
                ctx.check("query")
                self._check_question(b); cfg_eff = self._cfg_for(ctx, b)
                from graph.reports import global_query as _gq
                return self._send(200, _gq(STORE, cfg_eff, EMBEDDER, ctx, b["question"]))
            if u.path == "/api/v1/graph/drift":
                ctx.check("query")
                self._check_question(b); cfg_eff = self._cfg_for(ctx, b)
                from graph.reports import drift_query as _dq
                return self._send(200, _dq(STORE, cfg_eff, EMBEDDER, ctx, b["question"]))
            if u.path == "/api/v1/retrieval/dual":
                self._check_question(b); cfg_eff = self._cfg_for(ctx, b)
                if b.get("mode") not in (None, "naive", "local", "global", "hybrid", "mix"): raise RagosError("validation", "mode must be naive, local, global, hybrid or mix", 400)
                from retrieval.dual import dual_retrieve as _dr
                return self._send(200, _dr(STORE, cfg_eff, EMBEDDER, ctx, b["question"], mode=b.get("mode", "mix")))
            if u.path == "/api/v1/retrieval/self-query":
                self._check_question(b); cfg_eff = self._cfg_for(ctx, b)
                from retrieval.selfquery import parse_self_query as _psq
                _sq = _psq(b["question"])
                _ret = retrieve(STORE, cfg_eff, EMBEDDER, ctx, _sq["remaining_question"], filters=_sq["filters"], use_graph=False)
                return self._send(200, {"question": b["question"], "self_query": _sq, "results": _ret["results"]})
            if u.path.startswith("/api/v1/documents/") and u.path.endswith("/raptor") and len(u.path.split("/")) == 6:
                _did = u.path.split("/")[4]; ctx.check("upload")
                _drow2 = STORE.query_one("SELECT * FROM documents WHERE id=?", (_did,))
                if not _drow2 or not AUTH.doc_visible(ctx, _drow2): raise RagosError("not_found", "document not found", 404)
                from indexing.raptor import build_raptor as _br
                return self._send(200, _br(STORE, CFG, EMBEDDER, ctx, _did))
            if u.path == "/api/v1/evals/judge":
                # Audit 4, P2 (F11): judge calls spend external-model
                # budget; the equivalent surfaces (evals/run, MCP
                # evaluate) require admin_read. This route had no check.
                ctx.check("admin_read")
                self._check_question(b); self._require(b, "answer"); cfg_eff = self._cfg_for(ctx, b)
                from observability.judge import judge as _judge
                return self._send(200, _judge(STORE, cfg_eff, ctx, b["question"], b["answer"], b.get("evidence") or [], model=b.get("model"), confidential=b.get("confidential", False)))
            if u.path == "/api/v1/admin/backup":
                if not ctx.is_admin(): raise RagosError("forbidden", "backup is admin-only", 403)
                from administration.backup import backup_tenant as _bk
                self._audit(ctx, "backup", ctx.tenant_id)
                return self._send(200, _bk(STORE, ctx.tenant_id))
            if u.path == "/api/v1/admin/restore":
                if not ctx.is_admin(): raise RagosError("forbidden", "restore is admin-only", 403)
                self._require(b, "backup")
                from administration.backup import restore_tenant as _rs
                # Audit 4, P3: restore_tenant raises ValueError ONLY for
                # a tenant mismatch (403 is right for that); a malformed
                # backup (non-dict, missing keys) used to 500 via
                # AttributeError/KeyError/TypeError. Those are 400s.
                if not isinstance(b["backup"], dict): raise RagosError("validation", "backup must be an object", 400)
                try: _counts = _rs(STORE, ctx.tenant_id, b["backup"])
                except ValueError as _e: raise RagosError("forbidden", str(_e), 403)
                except (KeyError, TypeError, AttributeError) as _e: raise RagosError("validation", f"invalid backup: {_e}", 400)
                self._audit(ctx, "restore", ctx.tenant_id)
                self._flush(ctx)  # restored content must not hide behind stale cached retrievals
                # Audit 4, P2-2: restore writes SQLite rows only — with a
                # scale-out vector backend the restored chunks are
                # invisible to dense search until Vector sync runs.
                # Default SQLite deployments are unaffected. Say so
                # in the response instead of silently leaving the gap.
                _vs = effective_config(STORE, CFG, ctx.tenant_id).get("storage", {}).get("vector_store", "sqlite")
                return self._send(200, {"restored": _counts, "vector_store": _vs,
                                        "needs_vector_sync": _vs != "sqlite"})
            if u.path == "/api/v1/retrieval/test":
                ctx.check("query")
                # RAGFlow-style retrieval testing: inspect chunks/scores and the
                # exact config used, without generating an answer.
                self._check_question(b); cfg_eff = self._cfg_for(ctx, b)
                filters = self._filters(b)
                if b.get("kb_id"): filters["kb_id"] = b["kb_id"]
                ret = retrieve(STORE, cfg_eff, EMBEDDER, ctx, b["question"], top_k=b.get("top_k"), filters=filters, use_graph=b.get("use_graph", False))
                # Audit 3, P2-30: config_used used to report the CONFIG
                # top_k even when retrieve() clamped the requested one.
                return self._send(200, {"question": b["question"], "config_used": {"strategy": ret["strategy"], "fusion": ret["fusion"], "top_k": ret["top_k"], "min_score": cfg_eff["retrieval"]["min_score"], "rerank": cfg_eff["retrieval"]["rerank"]}, "results": ret["results"], "count": len(ret["results"])})
            if u.path == "/api/v1/feedback":
                ctx.check("query")
                self._require(b, "chunk_id")
                _frow = STORE.query_one("SELECT c.tenant_id, c.doc_id FROM chunks c WHERE c.id=?", (b["chunk_id"],))
                # Audit 3, P1-7: feedback used to accept any chunk id in
                # the tenant, even from an ACL-barred document. Resolve
                # chunk -> document and require document visibility.
                _drow = STORE.query_one("SELECT * FROM documents WHERE id=?", (_frow["doc_id"],)) if _frow else None
                if not _frow or not _drow or not AUTH.doc_visible(ctx, _drow): raise RagosError("not_found", "chunk not found", 404)
                # Audit 4, P3: same unbounded-comment class as
                # /answers/feedback above.
                if b.get("comment") is not None and (not isinstance(b["comment"], str) or len(b["comment"]) > 100_000): raise RagosError("validation", "comment must be a string of at most 100,000 characters", 400)
                STORE.execute("INSERT INTO feedback(tenant_id,user_id,chunk_id,relevant,comment,created_at) VALUES(?,?,?,?,?,?)",
                              (ctx.tenant_id, ctx.user_id, b["chunk_id"], 1 if b.get("relevant", True) else 0, b.get("comment", ""), now_iso()))
                row = STORE.query_one("SELECT COALESCE(SUM(CASE WHEN relevant=1 THEN 1 ELSE -1 END),0) s FROM feedback WHERE tenant_id=? AND chunk_id=?", (ctx.tenant_id, b["chunk_id"]))
                self._flush(ctx)  # feedback changes retrieval ranking; cached results must not hide it
                return self._send(200, {"chunk_id": b["chunk_id"], "net_feedback": row["s"], "note": "Future retrievals boost this chunk by retrieval.feedback_boost per net point."})
            if u.path.startswith("/api/v1/workflows/") and u.path.endswith("/run"):
                ctx.check("query")
                wid = u.path.split("/")[4]; wrow = STORE.query_one("SELECT * FROM custom_workflows WHERE id=? AND tenant_id=?", (wid, ctx.tenant_id))
                if not wrow: raise RagosError("not_found", "workflow not found", 404)
                self._check_question(b); cfg_eff = self._cfg_for(ctx, b)
                filters = self._filters(b)
                if b.get("kb_id"): filters["kb_id"] = b["kb_id"]
                _res = run_pipeline(STORE, cfg_eff, EMBEDDER, ctx, dict(wrow), b["question"], filters=filters)
                # Audit 3, P2-22: a failed run must not masquerade as a
                # 200 success. The run row exists; surface run_id + error.
                # Audit 4, P3: the status was 500, but a failed workflow
                # stage is not a server error — 422 keeps "not success"
                # while putting it in the right class.
                if _res.get("status") == "failed": raise RagosError("workflow_failed", f"workflow failed: {_res.get('error', 'unknown')}", 422)
                return self._send(200, _res)
            if u.path == "/api/v1/workflows":
                ctx.check("upload"); self._require(b, "name")
                spec = validate_pipeline({"stages": b.get("stages", CFG["workflows"]["default_pipeline"])})
                wid = new_id("WFL"); STORE.execute("INSERT INTO custom_workflows VALUES(?,?,?,?,?,?)",
                    (wid, ctx.tenant_id, b.get("name", wid), json.dumps(spec["stages"]), 1 if b.get("approval_required") else 0, now_iso()))
                return self._send(201, {"workflow_id": wid, "stages": spec["stages"], "approval_required": bool(b.get("approval_required"))})
            if u.path == "/api/v1/admin/apply-preset":
                if not ctx.is_admin(): raise RagosError("forbidden", "apply-preset is admin-only", 403)
                self._require(b, "preset")
                if b.get("preset") not in PRESETS: raise RagosError("bad_preset", f"unknown preset {b.get('preset')}", 400)
                # Audit pass 3, P1-3: the old code trusted caller scope_id,
                # so a tenant admin could overwrite another tenant's config
                # or apply a preset globally. Presets apply to the caller's
                # tenant only, and the merged result is validated first
                # (same pre-write validation as POST /admin/config).
                from common.config import deep_merge as _dm2, validate as _val2
                try: _val2(_dm2(effective_config(STORE, CFG, ctx.tenant_id), PRESETS[b["preset"]]))
                except (AssertionError, ValueError) as _ae: raise RagosError("validation", f"invalid config: {_ae}", 400)
                _pr = save_profile(STORE, "tenant", ctx.tenant_id, PRESETS[b["preset"]], ctx.role); self._audit(ctx, "apply_preset", b["preset"]); return self._send(200, _pr)
            if u.path == "/api/v1/providers/discover":
                if not ctx.is_admin(): raise RagosError("forbidden", "discovery is admin-only", 403)
                return self._send(200, discover(STORE, b.get("providers", [])))
            if u.path == "/api/v1/routing/resolve":
                # Audit 3, P2-41: resolve() ran twice per request and
                # the fallback list leaked provider base_urls to non-admins.
                _res = resolve(STORE, CFG, b.get("role", "answer"), b.get("mode"), b.get("model"), b.get("confidential", False))
                if not ctx.is_admin() and isinstance(_res.get("fallback"), list):
                    _res = {**_res, "fallback": [{k: v for k, v in fb.items() if k != "base_url"} if isinstance(fb, dict) else fb for fb in _res["fallback"]]}
                _m = _res.get("model")
                try: _mid = _m["model_id"] if _m else None
                except Exception: _mid = None
                return self._send(200, {**_res, "model": _mid})
            if u.path == "/api/v1/graph/cleanup":
                if not ctx.is_admin(): raise RagosError("forbidden", "graph cleanup is admin-only", 403)
                _cl = cleanup_stale(STORE, ctx.tenant_id); self._flush(ctx)
                return self._send(200, _cl)
            if u.path == "/api/v1/evals/run":
                ctx.check("admin_read")
                golden = json.load(open(os.path.join(ROOT, "evals", "golden.json"))) if os.path.exists(os.path.join(ROOT, "evals", "golden.json")) else []
                return self._send(200, run_evals(STORE, CFG, EMBEDDER, ctx, golden))
            if u.path == "/api/v1/jobs":
                self._require(b, "kind")
                if b["kind"] not in ("kb_export", "evals", "graph_cleanup", "ingest", "graph_reports", "raptor", "retrieval_tune"): raise RagosError("validation", "kind must be kb_export, evals, graph_cleanup, ingest, graph_reports, raptor or retrieval_tune", 400)
                # Audit 3, P1-18/P2-24: the old route accepted any kind for
                # any caller with 'upload' — a contributor could queue an
                # admin-only graph_cleanup, and params were never validated
                # (a bad job failed asynchronously instead of 400 now).
                from jobs.worker import KIND_PERMS as _KP
                _perm = _KP[b["kind"]]
                if _perm is None:
                    if not ctx.is_admin(): raise RagosError("forbidden", f"{b['kind']} jobs are admin-only", 403)
                else: ctx.check(_perm)
                _params = b.get("params") or {}
                if not isinstance(_params, dict): raise RagosError("validation", "params must be an object", 400)
                if b["kind"] == "ingest":
                    if not _params.get("title") or not isinstance(_params.get("title"), str): raise RagosError("validation", "ingest jobs need a title", 400)
                    # Audit 4, P2: a non-string content_text crashed
                    # .encode() with a 500 instead of a 400.
                    if _params.get("content_b64") is not None and not isinstance(_params.get("content_b64"), str): raise RagosError("validation", "content_b64 must be a string", 400)
                    if _params.get("content_text") is not None and not isinstance(_params.get("content_text"), str): raise RagosError("validation", "content_text must be a string", 400)
                    # Audit 4, P3: an ingest job for a nonexistent KB
                    # failed asynchronously; kb_export already checked
                    # existence up front — do the same here.
                    if _params.get("kb_id") and not STORE.query_one("SELECT id FROM kbs WHERE id=? AND tenant_id=?", (_params["kb_id"], ctx.tenant_id)): raise RagosError("not_found", "kb not found", 404)
                    if _params.get("content_b64"):
                        try: _dec = __import__("base64").b64decode(_params["content_b64"], validate=True)
                        except Exception: raise RagosError("validation", "content_b64 is not valid base64", 400)
                        if len(_dec) > CFG["security"]["max_upload_bytes"]: raise RagosError("too_large", "ingest content exceeds max_upload_bytes", 413)
                    elif _params.get("content_text"):
                        if len(_params["content_text"].encode()) > CFG["security"]["max_upload_bytes"]: raise RagosError("too_large", "ingest content exceeds max_upload_bytes", 413)
                    else: raise RagosError("validation", "ingest jobs need content_b64 or content_text", 400)
                    # v1.18: transform profile/options validated up
                    # front too — a bad profile must 400/404 now, not
                    # fail the job asynchronously.
                    if _params.get("transform_profile") is not None:
                        if not isinstance(_params["transform_profile"], str):
                            raise RagosError("validation", "transform_profile must be a string", 400)
                        if not get_profile(STORE, ctx.tenant_id, _params["transform_profile"], ctx.user_id):
                            raise RagosError("not_found", f"unknown transform profile: {_params['transform_profile']}", 404)
                    if _params.get("cleaning") is not None:
                        validate_cleaning_opts(_params["cleaning"])
                if b["kind"] == "raptor":
                    if not _params.get("doc_id"): raise RagosError("validation", "raptor jobs need doc_id", 400)
                    # Audit 4, P3: same async-failure gap as ingest/KB
                    # above — check the document exists up front.
                    if not STORE.query_one("SELECT id FROM documents WHERE id=? AND tenant_id=?", (_params["doc_id"], ctx.tenant_id)): raise RagosError("not_found", "document not found", 404)
                if b["kind"] == "retrieval_tune":
                    # Audit 4, P3: window/min_events reached run_tuning
                    # unvalidated (negative values are meaningless).
                    try:
                        _wd = int(_params.get("window_days", 30)); _me = int(_params.get("min_events", 30))
                    except (TypeError, ValueError): raise RagosError("validation", "window_days and min_events must be integers", 400)
                    if _wd < 1 or _me < 1: raise RagosError("validation", "window_days and min_events must be positive", 400)
                if b["kind"] == "kb_export":
                    if not _params.get("kb_id"): raise RagosError("validation", "kb_export jobs need kb_id", 400)
                    if not STORE.query_one("SELECT id FROM kbs WHERE id=? AND tenant_id=?", (_params["kb_id"], ctx.tenant_id)): raise RagosError("not_found", "kb not found", 404)
                jid = new_id("JOB")
                STORE.execute("INSERT INTO jobs(id, tenant_id, kind, status, detail, params, created_at, updated_at, user_id, attempts) VALUES(?,?,?,?,?,?,?,?,?,0)",
                              (jid, ctx.tenant_id, b["kind"], "pending", json.dumps(_params), json.dumps(_params), now_iso(), now_iso(), ctx.user_id))
                # Persistent queue: the row is the queue entry. A worker thread
                # claims it atomically (jobs/worker.py); the startup poller
                # re-claims anything left pending after a restart.
                from jobs.worker import try_claim as _claim, run_job as _runj
                import threading as _th
                def _do(jid=jid):
                    if _claim(STORE, jid): _runj(STORE, CFG, EMBEDDER, ARTIFACTS, ROOT, jid)
                _th.Thread(target=_do, daemon=True).start()
                # Audit 3, P2-18: the old response hardcoded "pending"
                # even when the job had already run to done/failed. Re-read.
                _row = STORE.query_one("SELECT status FROM jobs WHERE id=?", (jid,))
                return self._send(201, {"job_id": jid, "kind": b["kind"], "status": _row["status"] if _row else "pending"})
            if u.path.startswith("/api/v1/jobs/") and u.path.endswith("/cancel"):
                jid = u.path.split("/")[4]
                _j = STORE.query_one("SELECT * FROM jobs WHERE id=? AND tenant_id=?", (jid, ctx.tenant_id))
                if not _j or (_j["user_id"] != ctx.user_id and not ctx.is_admin()): raise RagosError("not_found", "job not found", 404)
                # Audit 4, P1: only pending jobs could be cancelled, so
                # a stuck running job's only recourse was direct DB
                # surgery. A running job can now be force-cancelled:
                # the verdict is final because every terminal write in
                # run_job is guarded with AND status='running' (a late
                # completion cannot overwrite it); the orphaned worker
                # thread may still finish its work — see worker.py.
                _was_running = _j["status"] == "running"
                _cur = STORE.execute("UPDATE jobs SET status='cancelled', updated_at=? WHERE id=? AND status IN ('pending','running')", (now_iso(), jid))
                if _cur.rowcount != 1: raise RagosError("invalid_state", f"job is {_j['status']}, only pending or running jobs can be cancelled", 409)
                return self._send(200, {"job_id": jid, "status": "cancelled", "was_running": _was_running})
            if u.path.startswith("/api/v1/jobs/") and u.path.endswith("/retry"):
                jid = u.path.split("/")[4]
                _j = STORE.query_one("SELECT * FROM jobs WHERE id=? AND tenant_id=?", (jid, ctx.tenant_id))
                if not _j or (_j["user_id"] != ctx.user_id and not ctx.is_admin()): raise RagosError("not_found", "job not found", 404)
                _params = _j["params"] or _j["detail"]
                _cur = STORE.execute("UPDATE jobs SET status='pending', detail=?, attempts=0, next_run_at=NULL, updated_at=? WHERE id=? AND status='failed'",
                                     (_params, now_iso(), jid))
                if _cur.rowcount != 1: raise RagosError("invalid_state", f"job is {_j['status']}, only failed jobs can be retried", 409)
                return self._send(200, {"job_id": jid, "status": "pending"})
            if u.path == "/api/v1/sessions":
                sid = new_id("SES"); STORE.execute("INSERT INTO sessions VALUES(?,?,?,?,?)", (sid, ctx.tenant_id, ctx.user_id, 1 if b.get("memory_enabled") else 0, now_iso()))
                return self._send(201, {"session_id": sid})
            if u.path.startswith("/api/v1/sessions/") and u.path.endswith("/messages"):
                sid = u.path.split("/")[4]; srow = STORE.query_one("SELECT * FROM sessions WHERE id=? AND tenant_id=?", (sid, ctx.tenant_id))
                if not srow or (srow["user_id"] != ctx.user_id and not ctx.is_admin()): raise RagosError("not_found", "session not found", 404)
                self._require(b, "role", "text")
                if b["role"] not in ("user", "assistant"): raise RagosError("validation", "role must be user or assistant", 400)
                # Audit 4, P3: a message text was bounded only by the
                # 25 MB body cap — one 25 MB message row is absurd for
                # a chat turn and bloats session reads/summaries. A
                # non-string text also crashed the insert path.
                if not isinstance(b["text"], str): raise RagosError("validation", "text must be a string", 400)
                if len(b["text"]) > 1_000_000: raise RagosError("too_long", "message text exceeds 1,000,000 characters", 400)
                cur = STORE.execute("INSERT INTO messages(session_id,role,text_content,created_at) VALUES(?,?,?,?)", (sid, b["role"], b["text"], now_iso()))
                # Memory: excess messages are summarised into a stored session
                # summary before removal, not silently deleted.
                _max = CFG["sessions"].get("history_max_messages", 50)
                _sum = summarize_excess(STORE, ctx.tenant_id, sid, _max)
                return self._send(200, {"message_id": cur.lastrowid, "session_id": sid, "summarised": bool(_sum)})
            if u.path == "/api/v1/kbs":
                self._require(b, "name"); return self._send(201, create_kb(STORE, ctx, b["name"], b.get("description", ""), b.get("config")))
            if u.path == "/api/v1/kbs/import":
                # Audit 4 (F3 hardening): the service layer already
                # enforces upload (ingest()/create_kb), but fail fast
                # here so an unauthorized caller cannot even trigger a
                # fetch, a ZIP parse, or a re-ingest.
                ctx.check("upload")
                # import a KB export (see export_kb): creates KB, re-ingests texts (embeddings re-derived)
                if not isinstance(b.get("kb"), dict) or not b["kb"].get("name"): raise RagosError("validation", "kb.name is required", 400)
                if not isinstance(b.get("documents", []), list): raise RagosError("validation", "documents must be a list", 400)
                for _d in b.get("documents", []):
                    if not isinstance(_d, dict) or not _d.get("title") or not isinstance(_d.get("text"), str): raise RagosError("validation", "each imported document needs title and text", 400)
                _cfg = dict(b["kb"].get("config") or {})
                # Import re-derives embeddings with this server's model; a
                # foreign embedding.model in the export must not be carried
                # over (it would trip the KB embedding-model invariant).
                if isinstance(_cfg.get("embedding"), dict) and _cfg["embedding"].get("model") != EMBEDDER.name: _cfg.pop("embedding", None)
                kb = create_kb(STORE, ctx, b["kb"]["name"], b["kb"].get("description", ""), _cfg)
                # Audit 3, P2-40: import used the GLOBAL config, ignoring
                # the caller's tenant presets; and one bad document aborted
                # the whole import with a partial KB. Effective config +
                # per-document results (imported count kept separate from
                # the requested total for backward compatibility).
                _cfg_eff = self._cfg_for(ctx, {})
                _tf = self._resolve_transform(ctx, _cfg_eff, b)
                _results = []
                for d in b.get("documents", []):
                    _cm = d.get("chunk_method") or (d.get("metadata") or {}).get("chunk_method")
                    try:
                        res = ingest(STORE, _cfg_eff, EMBEDDER, ARTIFACTS, ctx, d["title"], d.get("format", "txt"), d["text"].encode(), d.get("metadata"), d.get("acl_roles"), d.get("acl_users"), chunk_method=_cm, transform=_tf)
                        # No-steal: a reused document keeps its original KB.
                        if not res.get("reused"): STORE.execute("UPDATE documents SET kb_id=? WHERE id=?", (kb["kb_id"], res["doc_id"]))
                        _results.append({"title": d["title"], "doc_id": res["doc_id"], "reused": bool(res.get("reused")), "chunks": res.get("chunks", 0)})
                    except Exception as _ie:
                        _results.append({"title": d["title"], "error": str(_ie)[:200]})
                _imported = sum(1 for _r in _results if "error" not in _r)
                return self._send(201, {"imported_kb": kb, "documents": len(b.get("documents", [])), "imported": _imported, "results": _results})
            if u.path == "/api/v1/assistants":
                self._require(b, "name")
                for _kb in (b.get("kb_ids") or []):
                    if not STORE.query_one("SELECT id FROM kbs WHERE id=? AND tenant_id=?", (_kb, ctx.tenant_id)): raise RagosError("not_found", f"kb not found: {_kb}", 404)
                return self._send(201, create_assistant(STORE, ctx, b["name"], b.get("description", ""), b.get("system_prompt", ""), b.get("kb_ids"), b.get("config")))
            if u.path.startswith("/api/v1/assistants/") and u.path.endswith("/chat"):
                ctx.check("query")
                aid = u.path.split("/")[4]; ast = get_assistant(STORE, ctx, aid)
                if not ast: raise RagosError("not_found", "assistant not found", 404)
                self._check_question(b)
                cfg_eff = self._cfg_for(ctx, b)  # assistant's own config is applied when the assistant is created; per-chat overrides come from b
                # assistant KBs: run once per KB and merge, citations stay per-KB
                if ast["kb_ids"]:
                    from retrieval.engine import retrieve as _ret
                    merged=[]
                    for kb_id in ast["kb_ids"]:
                        r = _ret(STORE, cfg_eff, EMBEDDER, ctx, b["question"], filters={"kb_id": kb_id}, use_graph=False)
                        merged.extend(r["results"])
                    from generation.grounded import build_citations as _bc, deterministic_answer as _da
                    cites = _bc(merged[:cfg_eff["generation"]["max_citations"]])
                    ans = _da(b["question"], merged[:cfg_eff["generation"]["max_citations"]], cites, cfg_eff)
                    if ast["system_prompt"]: ans["system_prompt"] = ast["system_prompt"]
                    return self._send(200, {"assistant": ast["name"], "answer": ans, "results": merged})
                return self._send(200, run_query(STORE, cfg_eff, EMBEDDER, ctx, b["question"]))
            if u.path == "/api/v1/indexes":
                ctx.check("upload"); self._require(b, "name", "index_type")
                if b.get("kb_id") and not STORE.query_one("SELECT id FROM kbs WHERE id=? AND tenant_id=?", (b["kb_id"], ctx.tenant_id)): raise RagosError("not_found", "kb not found", 404)
                return self._send(201, create_index(STORE, ctx, b["name"], b["index_type"], b.get("kb_id"), b.get("description", "")))
            if u.path.startswith("/api/v1/indexes/") and u.path.endswith("/query"):
                ctx.check("query")
                iid = u.path.split("/")[4]; row = STORE.query_one("SELECT * FROM indexes WHERE id=? AND tenant_id=?", (iid, ctx.tenant_id))
                if not row: raise RagosError("not_found", "index not found", 404)
                self._check_question(b)
                cfg_eff = self._cfg_for(ctx, b)
                return self._send(200, query_index(STORE, cfg_eff, EMBEDDER, ctx, dict(row), b["question"], b.get("top_k")))
            if u.path == "/api/v1/query-engines":
                ctx.check("query")
                self._check_question(b)
                if b.get("engine") not in (None, "retriever", "subquestion", "router", "summary"): raise RagosError("validation", f"unknown query engine: {b.get('engine')}", 400)
                cfg_eff = self._cfg_for(ctx, b)
                idx = None
                if b.get("index_id"):
                    row = STORE.query_one("SELECT * FROM indexes WHERE id=? AND tenant_id=?", (b["index_id"], ctx.tenant_id))
                    idx = dict(row) if row else None
                return self._send(200, run_query_engine(STORE, cfg_eff, EMBEDDER, ctx, b.get("engine", "retriever"), b["question"], index=idx, kb_ids=b.get("kb_ids")))
            if u.path == "/api/v1/mcp/clients":
                if not ctx.is_admin(): raise RagosError("forbidden", "MCP clients are admin-only: registering a command executes local processes", 403)
                # Audit pass 3, P1-4: in a multi-tenant deployment a tenant
                # admin registering a stdio command is host code execution.
                # Stdio transport is gated by the deployer-controlled
                # security.allow_mcp_stdio_commands flag (default off; the
                # file config floor cannot be overridden by tenant admins).
                if b.get("transport", "stdio") == "stdio" and not effective_config(STORE, CFG, ctx.tenant_id).get("security", {}).get("allow_mcp_stdio_commands", False):
                    raise RagosError("forbidden", "stdio MCP commands are disabled by the deployer (security.allow_mcp_stdio_commands); use an HTTP MCP server instead", 403)
                self._require(b, "name")
                mid = new_id("MCP"); STORE.execute("INSERT INTO mcp_clients VALUES(?,?,?,?,?,?,?)",
                    (mid, ctx.tenant_id, b["name"], b.get("transport", "stdio"), json.dumps(b.get("command") or []), b.get("url", ""), now_iso()))
                self._audit(ctx, "mcp_client_register", mid, f"transport={b.get('transport', 'stdio')}")
                return self._send(201, {"mcp_client_id": mid, "name": b["name"], "transport": b.get("transport", "stdio")})
            if u.path.startswith("/api/v1/mcp/clients/") and u.path.endswith("/tools"):
                if not ctx.is_admin(): raise RagosError("forbidden", "MCP client execution is admin-only", 403)
                mid = u.path.split("/")[4]; row = STORE.query_one("SELECT * FROM mcp_clients WHERE id=? AND tenant_id=?", (mid, ctx.tenant_id))
                if not row: raise RagosError("not_found", "mcp client not found", 404)
                if row["transport"] == "stdio" and not effective_config(STORE, CFG, ctx.tenant_id).get("security", {}).get("allow_mcp_stdio_commands", False):
                    raise RagosError("forbidden", "stdio MCP commands are disabled by the deployer", 403)
                cmd = json.loads(row["command_json"] or "[]")
                client = MCPClient(transport=row["transport"], command=cmd[0] if cmd else None, args=cmd[1:] if len(cmd) > 1 else [], url=row["url"])
                try:
                    if row["transport"] == "stdio": client.connect_stdio()
                    tools = client.list_tools()
                finally: client.close()
                return self._send(200, {"tools": tools})
            if u.path.startswith("/api/v1/mcp/clients/") and u.path.endswith("/call"):
                if not ctx.is_admin(): raise RagosError("forbidden", "MCP client execution is admin-only", 403)
                mid = u.path.split("/")[4]; row = STORE.query_one("SELECT * FROM mcp_clients WHERE id=? AND tenant_id=?", (mid, ctx.tenant_id))
                if not row: raise RagosError("not_found", "mcp client not found", 404)
                if row["transport"] == "stdio" and not effective_config(STORE, CFG, ctx.tenant_id).get("security", {}).get("allow_mcp_stdio_commands", False):
                    raise RagosError("forbidden", "stdio MCP commands are disabled by the deployer", 403)
                self._require(b, "tool")
                cmd = json.loads(row["command_json"] or "[]")
                client = MCPClient(transport=row["transport"], command=cmd[0] if cmd else None, args=cmd[1:] if len(cmd) > 1 else [], url=row["url"])
                try:
                    if row["transport"] == "stdio": client.connect_stdio()
                    result = client.call_tool(b["tool"], b.get("arguments") or {})
                finally: client.close()
                return self._send(200, {"tool": b["tool"], "source": f"mcp:{row['name']}:{b['tool']}", "result": result,
                                        "note": "External tool output is untrusted data, labelled by source, not a document citation."})
            if u.path == "/api/v1/transform/preview":
                # v1.18: the preview runs the real transform engine
                # (same stages, stats, enrichment, quality as ingest)
                # with the caller's resolved profile + overrides.
                if not isinstance(b.get("text", ""), str):
                    raise RagosError("validation", "text must be a string", 400)
                _tf = self._resolve_transform(ctx, self._cfg_for(ctx, b), b)
                return self._send(200, preview_transform_v18(b.get("text", ""), _tf["options"], _tf["profile"]))
            if u.path == "/api/v1/transform/profiles":
                ensure_builtin_profiles(STORE, ctx.tenant_id, ctx.user_id)
                return self._send(200, {"profiles": list_profiles(STORE, ctx.tenant_id, ctx.user_id)})
            if u.path == "/api/v1/transform/profiles/create":
                ctx.check("upload")
                if not isinstance(b.get("name"), str) or not b.get("name"):
                    raise RagosError("validation", "name is required", 400)
                base = None
                if b.get("base") is not None:
                    if not isinstance(b["base"], str):
                        raise RagosError("validation", "base must be a string", 400)
                    base = get_profile(STORE, ctx.tenant_id, b["base"], ctx.user_id)
                    if not base:
                        raise RagosError("not_found", f"unknown transform profile: {b['base']}", 404)
                _opts = dict(base["options"]) if base else {}
                _opts.update(validate_cleaning_opts(b.get("options")))
                return self._send(201, create_profile(STORE, ctx.tenant_id, b["name"], _opts, ctx.user_id))
            if u.path.startswith("/api/v1/transform/profiles/") and u.path.endswith("/rollback"):
                ctx.check("upload")
                _pname = u.path.split("/")[5]
                if not isinstance(b.get("version"), int) or isinstance(b.get("version"), bool):
                    raise RagosError("validation", "version must be an integer", 400)
                return self._send(200, rollback_profile(STORE, ctx.tenant_id, _pname, b["version"], ctx.user_id))
            if u.path.startswith("/api/v1/documents/") and u.path.endswith("/retransform"):
                ctx.check("upload")
                _did = u.path.split("/")[4]
                _drow = STORE.query_one("SELECT * FROM documents WHERE id=? AND tenant_id=?", (_did, ctx.tenant_id))
                if not _drow or not AUTH.doc_visible(ctx, _drow):
                    raise RagosError("not_found", "document not found", 404)
                _cfg_eff = self._cfg_for(ctx, b)
                return self._send(200, retransform_doc(STORE, _cfg_eff, EMBEDDER, ARTIFACTS, ctx, _did,
                                                       self._resolve_transform(ctx, _cfg_eff, b)))
            if u.path.startswith("/api/v1/documents/") and u.path.endswith("/transform/rollback"):
                ctx.check("upload")
                _did = u.path.split("/")[4]
                _drow = STORE.query_one("SELECT * FROM documents WHERE id=? AND tenant_id=?", (_did, ctx.tenant_id))
                if not _drow or not AUTH.doc_visible(ctx, _drow):
                    raise RagosError("not_found", "document not found", 404)
                if not isinstance(b.get("version"), int) or isinstance(b.get("version"), bool):
                    raise RagosError("validation", "version must be an integer", 400)
                _hist = [h for h in transform_doc_history(STORE, ctx.tenant_id, _did)
                         if h["version"] == b["version"]]
                if not _hist:
                    raise RagosError("not_found", f"unknown transform version: {b['version']}", 404)
                _h = _hist[0]
                # Rollback re-runs the recorded options (deterministic,
                # so the chunks reproduce) and appends a NEW history
                # version — history itself is never rewritten.
                _tf = {"profile": {"name": _h["profile_name"], "version": _h["profile_version"]}
                       if _h["profile_name"] else None, "options": _h["options"]}
                _cfg_eff = self._cfg_for(ctx, b)
                return self._send(200, retransform_doc(STORE, _cfg_eff, EMBEDDER, ARTIFACTS, ctx, _did, _tf))
            if u.path == "/api/v1/ingest/url":
                # Audit 4 (F3 hardening): the service layer already
                # enforces upload (ingest()/create_kb), but fail fast
                # here so an unauthorized caller cannot even trigger a
                # fetch, a ZIP parse, or a re-ingest.
                ctx.check("upload")
                self._require(b, "url")
                # Audit 4, P2: a non-string url crashed urlparse with
                # a 500; a non-string title would store a wrong-typed
                # title (same tenant-list 500 as POST /documents).
                if not isinstance(b["url"], str): raise RagosError("validation", "url must be a string", 400)
                if b.get("title") is not None and not isinstance(b["title"], str): raise RagosError("validation", "title must be a string", 400)
                check_url_allowed(b["url"], CFG["security"].get("ssrf_allowlist"))
                import urllib.request as _ur
                class _SafeRedirect(_ur.HTTPRedirectHandler):
                    def redirect_request(self, req, fp, code, msg, headers, newurl):
                        check_url_allowed(newurl, CFG["security"].get("ssrf_allowlist"))
                        return super().redirect_request(req, fp, code, msg, headers, newurl)
                _opener = _ur.build_opener(_SafeRedirect)
                with _opener.open(b["url"], timeout=30) as r:
                    _ctype = r.headers.get_content_type() if hasattr(r, "headers") and r.headers else ""
                    data = r.read(CFG["security"]["max_upload_bytes"] + 1)
                if len(data) > CFG["security"]["max_upload_bytes"]: raise RagosError("too_large", "fetched content exceeds max_upload_bytes", 413)
                _ct_map = {"application/pdf": "pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx", "application/json": "json", "text/csv": "csv"}
                if _ctype in _ct_map: fmt = _ct_map[_ctype]
                elif b["url"].lower().endswith((".html", ".htm")) or b"html" in data[:200].lower(): fmt = "html"
                else: fmt = "txt"
                cfg_eff = self._cfg_for(ctx, b)
                res = ingest(STORE, cfg_eff, EMBEDDER, ARTIFACTS, ctx, b.get("title") or b["url"], fmt, data, source_uri=b["url"],
                             transform=self._resolve_transform(ctx, cfg_eff, b))
                return self._send(200, res)
            if u.path == "/api/v1/ingest/zip":
                # Audit 4 (F3 hardening): the service layer already
                # enforces upload (ingest()/create_kb), but fail fast
                # here so an unauthorized caller cannot even trigger a
                # fetch, a ZIP parse, or a re-ingest.
                ctx.check("upload")
                self._require(b, "content_b64")
                if b.get("kb_id") and not STORE.query_one("SELECT id FROM kbs WHERE id=? AND tenant_id=?", (b["kb_id"], ctx.tenant_id)): raise RagosError("not_found", "kb not found", 404)
                try: data = base64.b64decode(b["content_b64"], validate=True)
                except Exception: raise RagosError("validation", "content_b64 is not valid base64", 400)
                cfg_eff = self._cfg_for(ctx, b)
                return self._send(200, ingest_zip(STORE, cfg_eff, EMBEDDER, ARTIFACTS, ctx, data, b.get("kb_id"),
                                                  transform=self._resolve_transform(ctx, cfg_eff, b)))
            if u.path == "/api/v1/ingest/structured":
                # Audit 4 (F3 hardening): the service layer already
                # enforces upload (ingest()/create_kb), but fail fast
                # here so an unauthorized caller cannot even trigger a
                # fetch, a ZIP parse, or a re-ingest.
                ctx.check("upload")
                self._require(b, "title")
                if not isinstance(b.get("rows"), list): raise RagosError("validation", "rows must be a list", 400)
                # Audit 4, P2: a non-dict row crashed row.items() with
                # a 500; a non-string title stores a wrong-typed title.
                if not isinstance(b["title"], str): raise RagosError("validation", "title must be a string", 400)
                if any(not isinstance(row, dict) for row in b.get("rows", [])): raise RagosError("validation", "each row must be an object", 400)
                # rows -> text, preserving row identity: one line per row, keys kept
                lines = []
                for row in b.get("rows", []):
                    lines.append(" | ".join(f"{k}={v}" for k, v in row.items()))
                cfg_eff = self._cfg_for(ctx, b)
                res = ingest(STORE, cfg_eff, EMBEDDER, ARTIFACTS, ctx, b["title"], "txt", "\n".join(lines).encode(), b.get("metadata"),
                             transform=self._resolve_transform(ctx, cfg_eff, b))
                return self._send(200, {**res, "rows": len(b.get("rows", []))})
            if u.path == "/api/v1/models":
                if not ctx.is_admin(): raise RagosError("forbidden", "model registration is admin-only", 403)
                self._require(b, "model_id")
                pid = new_id("PRV")
                STORE.execute("INSERT OR REPLACE INTO providers VALUES(?,?,?,?,?,?,?,?,?)",
                    (pid, b.get("provider_name", b.get("kind", "manual")), b.get("kind", "openai_compat"), b.get("base_url", ""), 0 if b.get("kind") in ("anthropic",) else 1, 1 if b.get("kind") in ("anthropic",) else 0, "manual", now_iso(), json.dumps([])))
                STORE.execute("INSERT INTO models VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (new_id("MDL"), pid, b["model_id"], "chat", json.dumps(b.get("capabilities") or {}), 0, now_iso(), None, b.get("quality"), b.get("cost_per_1k"), b.get("context_length")))
                return self._send(201, {"model_id": b["model_id"], "provider": b.get("kind"), "note": "Manually registered; verified=0 until discovery confirms it."})
            if u.path == "/api/v1/agents":
                self._require(b, "name"); return self._send(201, create_agent(STORE, ctx, b["name"], b.get("description", ""), b.get("tools"), b.get("config")))
            if u.path.startswith("/api/v1/agents/") and u.path.endswith("/run"):
                aid = u.path.split("/")[4]; row = STORE.query_one("SELECT * FROM agents WHERE id=? AND tenant_id=?", (aid, ctx.tenant_id))
                if not row: raise RagosError("not_found", "agent not found", 404)
                self._check_question(b); cfg_eff = self._cfg_for(ctx, b)
                # Agent runs intersect the agent's own policies with the
                # caller's: an agent can never retrieve more than the
                # user running it could, nor more than its own policy.
                self._access(ctx, agent_id=aid)
                return self._send(200, run_agent(STORE, cfg_eff, EMBEDDER, ctx, dict(row), b["question"]))
            if u.path == "/api/v1/curated":
                ctx.check("review"); self._require(b, "pattern", "answer")
                STORE.execute("INSERT INTO curated_answers VALUES(?,?,?,?,?,?,?)", (new_id("CUR"), ctx.tenant_id, b["pattern"], b["answer"], json.dumps(b.get("citations") or []), ctx.user_id, now_iso()))
                return self._send(201, {"curated": True, "pattern": b["pattern"]})
            if u.path.startswith("/api/v1/reviews/") and u.path.endswith("/approve"):
                rid = u.path.split("/")[4]; ctx.check("review")
                res = approve_review_as_curated(STORE, ctx, rid)
                if not res: raise RagosError("not_found", "review not found", 404)
                self._audit(ctx, "approve_review", rid)
                return self._send(200, res)
            if u.path.startswith("/api/v1/reviews/") and u.path.endswith("/reject"):
                rid = u.path.split("/")[4]; ctx.check("review")
                res = reject_review(STORE, ctx, rid, b.get("reason", ""))
                if not res: raise RagosError("not_found", "review not found", 404)
                self._audit(ctx, "reject_review", rid)
                return self._send(200, res)
            if u.path.startswith("/api/v1/chunks/") and u.path.endswith("/annotate"):
                cid = u.path.split("/")[4]
                _crow = STORE.query_one("SELECT c.tenant_id, c.doc_id FROM chunks c WHERE c.id=?", (cid,))
                _drow3 = STORE.query_one("SELECT * FROM documents WHERE id=?", (_crow["doc_id"],)) if _crow else None
                if not _crow or not _drow3 or not AUTH.doc_visible(ctx, _drow3): raise RagosError("not_found", "chunk not found", 404)
                ctx.check("upload")
                # Audit pass 3, P2-13: any tenant member could overwrite
                # another user's annotation. Only the author or an admin
                # may replace an existing annotation.
                _arow = STORE.query_one("SELECT user_id FROM chunk_annotations WHERE chunk_id=?", (cid,))
                if _arow and _arow["user_id"] != ctx.user_id and not ctx.is_admin(): raise RagosError("forbidden", "only the annotation author or an admin may replace it", 403)
                STORE.execute("INSERT OR REPLACE INTO chunk_annotations VALUES(?,?,?,?,?,?)", (cid, ctx.tenant_id, b.get("label", ""), b.get("note", ""), ctx.user_id, now_iso()))
                return self._send(200, {"chunk_id": cid, "label": b.get("label")})
            if u.path == "/api/v1/answers/feedback":
                ctx.check("query")
                if b.get("rating") is not None and (not isinstance(b["rating"], int) or isinstance(b["rating"], bool) or not 1 <= b["rating"] <= 5): raise RagosError("validation", "rating must be an integer from 1 to 5", 400)
                # Audit 4, P3: same unbounded-text class as session
                # messages (body cap only). Comments are annotations,
                # not documents — 100k characters is ample.
                if b.get("comment") is not None and (not isinstance(b["comment"], str) or len(b["comment"]) > 100_000): raise RagosError("validation", "comment must be a string of at most 100,000 characters", 400)
                STORE.execute("INSERT INTO answer_feedback(tenant_id,user_id,question,answer_text,rating,comment,created_at) VALUES(?,?,?,?,?,?,?)",
                              (ctx.tenant_id, ctx.user_id, b.get("question", ""), b.get("answer", ""), b.get("rating"), b.get("comment", ""), now_iso()))
                return self._send(200, {"feedback": True})
            if u.path.startswith("/api/v1/kbs/") and len(u.path.split("/")) == 5:
                if self.command != "PUT": raise RagosError("method_not_allowed", "use PUT for updates", 405)
                ctx.check("upload"); kb_id = u.path.split("/")[4]
                if not STORE.query_one("SELECT id FROM kbs WHERE id=? AND tenant_id=?", (kb_id, ctx.tenant_id)): raise RagosError("not_found", "kb not found", 404)
                # Audit 3, P2-19: PUTs validated nothing before writing
                # (a bad kb_ids list left a half-updated assistant) and
                # each field was its own autocommit. Validate the whole
                # body first, then write in one transaction.
                if b.get("name") is not None and not isinstance(b["name"], str): raise RagosError("validation", "name must be a string", 400)
                if b.get("name") == "": raise RagosError("validation", "name must not be empty", 400)
                with STORE.transaction():
                    if b.get("name"): STORE.execute("UPDATE kbs SET name=? WHERE id=?", (b["name"], kb_id))
                    if "description" in b: STORE.execute("UPDATE kbs SET description=? WHERE id=?", (b["description"], kb_id))
                return self._send(200, {"kb_id": kb_id, "updated": True})
            if u.path.startswith("/api/v1/assistants/") and len(u.path.split("/")) == 5:
                if self.command != "PUT": raise RagosError("method_not_allowed", "use PUT for updates", 405)
                ctx.check("upload"); aid = u.path.split("/")[4]
                if not STORE.query_one("SELECT id FROM assistants WHERE id=? AND tenant_id=?", (aid, ctx.tenant_id)): raise RagosError("not_found", "assistant not found", 404)
                if b.get("name") is not None and not isinstance(b["name"], str): raise RagosError("validation", "name must be a string", 400)
                if b.get("name") == "": raise RagosError("validation", "name must not be empty", 400)
                if b.get("kb_ids") is not None:
                    if not isinstance(b["kb_ids"], list): raise RagosError("validation", "kb_ids must be a list", 400)
                    for _kb in b["kb_ids"]:
                        if not STORE.query_one("SELECT id FROM kbs WHERE id=? AND tenant_id=?", (_kb, ctx.tenant_id)): raise RagosError("not_found", f"kb not found: {_kb}", 404)
                with STORE.transaction():
                    if b.get("name"): STORE.execute("UPDATE assistants SET name=? WHERE id=?", (b["name"], aid))
                    if "description" in b: STORE.execute("UPDATE assistants SET description=? WHERE id=?", (b["description"], aid))
                    if "system_prompt" in b: STORE.execute("UPDATE assistants SET system_prompt=? WHERE id=?", (b["system_prompt"], aid))
                    if b.get("kb_ids") is not None: STORE.execute("UPDATE assistants SET kb_ids_json=? WHERE id=?", (json.dumps(b["kb_ids"]), aid))
                return self._send(200, {"assistant_id": aid, "updated": True})
            if u.path.startswith("/api/v1/agents/") and len(u.path.split("/")) == 5:
                if self.command != "PUT": raise RagosError("method_not_allowed", "use PUT for updates", 405)
                ctx.check("upload"); agid = u.path.split("/")[4]
                if not STORE.query_one("SELECT id FROM agents WHERE id=? AND tenant_id=?", (agid, ctx.tenant_id)): raise RagosError("not_found", "agent not found", 404)
                if b.get("name") is not None and not isinstance(b["name"], str): raise RagosError("validation", "name must be a string", 400)
                if b.get("name") == "": raise RagosError("validation", "name must not be empty", 400)
                with STORE.transaction():
                    if b.get("name"): STORE.execute("UPDATE agents SET name=? WHERE id=?", (b["name"], agid))
                    if "description" in b: STORE.execute("UPDATE agents SET description=? WHERE id=?", (b["description"], agid))
                return self._send(200, {"agent_id": agid, "updated": True})
            if u.path.startswith("/api/v1/documents/") and len(u.path.split("/")) == 5:
                if self.command != "PUT": raise RagosError("method_not_allowed", "use PUT for updates", 405)
                doc_id = u.path.split("/")[4]; row = STORE.query_one("SELECT * FROM documents WHERE id=?", (doc_id,))
                if not row or not AUTH.doc_visible(ctx, row): raise RagosError("not_found", "document not found", 404)
                if not AUTH.can_delete_doc(ctx, row): raise RagosError("forbidden", "only the document owner, a manager or an admin may edit it", 403)
                # Validate before writing (a bad acl_roles left the title
                # update committed while the ACL write failed).
                if b.get("title") is not None and not isinstance(b["title"], str): raise RagosError("validation", "title must be a string", 400)
                if b.get("title") == "": raise RagosError("validation", "title must not be empty", 400)
                if b.get("acl_roles") is not None:
                    from security.auth import ROLES as _R2
                    if not isinstance(b["acl_roles"], list) or not set(b["acl_roles"]).issubset(set(_R2)): raise RagosError("validation", "acl_roles must be a list of known roles", 400)
                with STORE.transaction():
                    if b.get("title"): STORE.execute("UPDATE documents SET title=?, updated_at=? WHERE id=?", (b["title"], now_iso(), doc_id))
                    if b.get("acl_roles") is not None: STORE.execute("UPDATE documents SET acl_roles=? WHERE id=?", (json.dumps(b["acl_roles"]), doc_id))
                    # Audit pass 3, P2-4: cached query results were not
                    # flushed on ACL change, so a user who lost access kept
                    # receiving content until TTL. Flush the tenant cache.
                    try:
                        from storage.cache import redis_for as _rfp
                        _rcp = _rfp(effective_config(STORE, CFG, ctx.tenant_id))
                        if _rcp is not None: _rcp.scan_delete(f"ragos:{ctx.tenant_id}:")
                    except Exception: pass
                return self._send(200, {"doc_id": doc_id, "updated": True})
            # ---- Enterprise pack (v1.15): API keys, users, evals, webhooks
            if u.path == "/api/v1/admin/api-keys":
                # Any signed-in user may create a key for their own
                # account; the raw key is returned exactly once.
                from administration.enterprise import create_api_key as _cak
                try: _pub, _raw = _cak(STORE, ctx, b.get("name"), b.get("scopes"), b.get("expires_days"))
                except ValueError as _e: raise RagosError("validation", str(_e), 400)
                self._audit(ctx, "api_key_create", _pub["id"], _pub["name"])
                return self._send(201, {**_pub, "key": _raw, "note": "Store this key now — it is never shown again."})
            if u.path == "/api/v1/admin/users":
                if not ctx.is_admin(): raise RagosError("forbidden", "user management is admin-only", 403)
                self._require(b, "username", "password")
                from security.auth import ROLES as _ROLES
                _role = b.get("role", "contributor")
                if _role not in _ROLES: raise RagosError("validation", f"unknown role: {_role!r}", 400)
                _uid = AUTH.register(b["username"], b["password"], ctx.tenant_id, _role, by_admin=True)
                self._audit(ctx, "user_create", _uid, f"role={_role}")
                return self._send(201, {"user_id": _uid, "role": _role})
            if self.command == "PUT" and u.path.startswith("/api/v1/admin/users/"):
                if not ctx.is_admin(): raise RagosError("forbidden", "user management is admin-only", 403)
                from administration.enterprise import update_user as _uup
                try: _res = _uup(STORE, ctx, u.path.split("/")[5], role=b.get("role"), disabled=b.get("disabled"))
                except LookupError as _e: raise RagosError("not_found", str(_e), 404)
                except ValueError as _e: raise RagosError("validation", str(_e), 400)
                self._audit(ctx, "user_update", _res["id"], f"role={_res['role']} disabled={_res['disabled']}")
                return self._send(200, _res)
            if u.path == "/api/v1/admin/eval-datasets":
                if not ctx.is_admin(): raise RagosError("forbidden", "eval datasets are admin-only", 403)
                from administration.enterprise import create_dataset as _cds
                try: _ds = _cds(STORE, ctx, b.get("name"), b.get("questions"))
                except ValueError as _e: raise RagosError("validation", str(_e), 400)
                self._audit(ctx, "eval_dataset_create", _ds["id"], _ds["name"])
                return self._send(201, _ds)
            if u.path.startswith("/api/v1/admin/eval-datasets/") and u.path.endswith("/run"):
                # Any user with query permission may run a gate; the run
                # executes under their own access policies, so results
                # reflect what they can actually retrieve.
                ctx.check("query")
                from administration.enterprise import run_dataset as _rds
                _did = u.path.split("/")[5]
                try: _run = _rds(STORE, CFG, EMBEDDER, ctx, _did)
                except LookupError as _e: raise RagosError("not_found", str(_e), 404)
                self._audit(ctx, "eval_run", _run["id"], f"dataset={_did}")
                return self._send(200, _run)
            if u.path == "/api/v1/admin/webhooks":
                if not ctx.is_admin(): raise RagosError("forbidden", "webhooks are admin-only", 403)
                from administration.enterprise import create_webhook as _cwh
                try: _pub, _sec = _cwh(STORE, ctx, b.get("url"), b.get("events"), b.get("secret"))
                except ValueError as _e: raise RagosError("validation", str(_e), 400)
                self._audit(ctx, "webhook_create", _pub["id"], _pub["url"])
                return self._send(201, {**_pub, "secret": _sec, "note": "Store this secret now — later reads only report that one is set."})
            if u.path == "/api/v1/demo/load":
                # Guided first run: load the three marked demo documents.
                # Idempotent — already-loaded demos come back as reused,
                # never duplicated. Any user who may upload may try it.
                ctx.check("upload")
                from administration.guidance import load_demo as _ld
                _res = _ld(STORE, effective_config(STORE, CFG, ctx.tenant_id), EMBEDDER, ARTIFACTS, ctx)
                self._flush(ctx)
                self._audit(ctx, "demo_load", "demo", f"loaded={_res['loaded']} reused={_res['reused']}")
                return self._send(200, _res)
            if u.path == "/api/v1/access/policies":
                if not ctx.is_admin(): raise RagosError("forbidden", "access policies are admin-only", 403)
                from access.policy import create_policy as _cp, _NotFound as _NF
                try:
                    _pol = _cp(STORE, ctx.tenant_id, b.get("subject_type"), b.get("subject_id"),
                               b.get("scope_type", "all"), b.get("scope_id"), b.get("window_mode", "full"),
                               b.get("date_from"), b.get("date_to"), created_by=ctx.user_id)
                except _NF as _e: raise RagosError("not_found", str(_e), 404)
                except ValueError as _e: raise RagosError("validation", str(_e), 400)
                self._audit(ctx, "access_policy_create", _pol["id"],
                            f"{_pol['subject_type']}={_pol['subject_id']} scope={_pol['scope_type']} window={_pol['window_mode']}")
                return self._send(201, _pol)
            if u.path.startswith("/api/v1/access/policies/") and u.path.endswith("/toggle"):
                if not ctx.is_admin(): raise RagosError("forbidden", "access policies are admin-only", 403)
                from access.policy import set_policy_enabled as _spe
                _pid = u.path.split("/")[5]
                _pol2 = _spe(STORE, ctx.tenant_id, _pid, bool(b.get("enabled", True)))
                if not _pol2: raise RagosError("not_found", "policy not found", 404)
                self._audit(ctx, "access_policy_toggle", _pid, f"enabled={bool(b.get('enabled', True))}")
                return self._send(200, _pol2)
            if u.path == "/api/v1/retrieval/tuning/run":
                if not ctx.is_admin(): raise RagosError("forbidden", "retrieval tuning is admin-only", 403)
                from access.efficiency import run_tuning as _rt
                try: _wd2 = int(b.get("window_days", 30)); _me = int(b.get("min_events", 30))
                except (TypeError, ValueError): raise RagosError("validation", "window_days and min_events must be integers", 400)
                # Audit 4, P3: negative values reached run_tuning
                # unvalidated; they are meaningless here, same as for
                # the async retrieval_tune job above.
                if _wd2 < 1 or _me < 1: raise RagosError("validation", "window_days and min_events must be positive", 400)
                _run = _rt(STORE, CFG, ctx.tenant_id, created_by=ctx.user_id, window_days=_wd2, min_events=_me)
                self._audit(ctx, "retrieval_tuning", _run["id"], f"status={_run['status']}")
                try:
                    from administration.enterprise import dispatch as _disp
                    _disp(STORE, ctx.tenant_id, "tuning_applied", {"run_id": _run["id"], "status": _run["status"]})
                except Exception: pass
                return self._send(200, _run)
            if u.path.startswith("/api/v1/retrieval/tuning/") and u.path.endswith("/rollback"):
                if not ctx.is_admin(): raise RagosError("forbidden", "retrieval tuning is admin-only", 403)
                from access.efficiency import rollback_tuning as _rb
                _rid = u.path.split("/")[5]
                try: _out = _rb(STORE, CFG, ctx.tenant_id, _rid)
                except ValueError as _e: raise RagosError("validation", str(_e), 409)
                if not _out: raise RagosError("not_found", "tuning run not found", 404)
                self._audit(ctx, "retrieval_tuning_rollback", _rid)
                return self._send(200, _out)
            if u.path in ("/api/v1/admin/database", "/api/v1/admin/database/test"):
                # Database card (admin-only): change the deployment's
                # database by backend + separate host/port/database/user/
                # secret fields — no hand-written DSN needed. Test runs
                # BEFORE any save, so a bad host or credential can never
                # be saved and then brick vector search; a failed test
                # leaves the previous configuration untouched.
                if not ctx.is_admin(): raise RagosError("forbidden", "database settings are admin-only", 403)
                _require_global_admin(ctx)
                from storage.database import (validate_database_fields as _vdb,
                    test_backend as _tdb, effective_pg_dsn as _edsn, parse_pg_dsn as _pdsn,
                    database_status as _dbstat2)
                from common.config import deep_merge as _dm2, validate as _val2
                _eff = effective_config(STORE, CFG, ctx.tenant_id)
                _body = dict(b)
                if _body.get("backend") == "pgvector" and "dsn" not in _body and "password" not in _body:
                    _edsn_v, _esrc = _edsn(_eff)
                    if _esrc != "config":
                        raise RagosError("validation", "password is required: no stored config DSN exists to reuse (set one, or set RAGOS_PG_DSN and pass the password explicitly)", 400)
                    try: _body["_stored_secret"] = _pdsn(_edsn_v)["secret"]
                    except ValueError: raise RagosError("validation", "the stored postgres DSN is invalid; pass host, database, user and password explicitly", 400)
                try: _patch = _vdb(_body)
                except ValueError as _ve: raise RagosError("validation", str(_ve), 400)
                try: _val2(_dm2(_eff, {"storage": _patch}))
                except (AssertionError, ValueError) as _ae: raise RagosError("validation", f"invalid config: {_ae}", 400)
                _tested = None
                if _body.get("test_connection", True) is not False:
                    try: _tested = _tdb(_patch)
                    except Exception as _te: raise RagosError("database_unreachable", f"connection test failed, nothing was saved: {_te}", 400)
                if u.path == "/api/v1/admin/database/test":
                    return self._send(200, {"ok": True, "backend": _patch["vector_store"], "test": _tested})
                # needs_sync: the data location changed (new backend, or a
                # different host/database/collection). A secret-only change
                # keeps the same data, so no migration is needed.
                def _ident(_st):
                    if _st.get("vector_store") == "pgvector":
                        try:
                            _p = _pdsn(_edsn(_eff)[0]) if _edsn(_eff)[0] else {}
                            return ("pgvector", _p.get("host"), _p.get("port"), _p.get("database"))
                        except ValueError: return ("pgvector", "invalid")
                    if _st.get("vector_store") == "qdrant":
                        return ("qdrant", _st.get("qdrant_url"), _st.get("qdrant_collection"))
                    return ("sqlite",)
                _old_st = _eff.get("storage", {})
                _new_st = dict(_old_st); _new_st.update(_patch)
                # _ident reads the OLD effective config for the old side;
                # compute the new side from the candidate patch directly.
                def _ident_new(_st):
                    if _st.get("vector_store") == "pgvector":
                        try:
                            _p = _pdsn(_st.get("pg_dsn", ""))
                            return ("pgvector", _p.get("host"), _p.get("port"), _p.get("database"))
                        except ValueError: return ("pgvector", "invalid")
                    if _st.get("vector_store") == "qdrant":
                        return ("qdrant", _st.get("qdrant_url"), _st.get("qdrant_collection"))
                    return ("sqlite",)
                _needs_sync = _ident(_old_st) != _ident_new(_new_st)
                _sp = save_profile(STORE, "global", "global", {"storage": _patch}, ctx.role)
                _st2 = _dbstat2(effective_config(STORE, CFG, ctx.tenant_id))
                self._audit(ctx, "admin_database", _patch["vector_store"],
                            "host=%s database=%s tested=%s needs_sync=%s" % (_st2.get("host", ""), _st2.get("database", ""), bool(_tested), _needs_sync))
                return self._send(200, {"saved": True, "backend": _patch["vector_store"],
                    "host": _st2.get("host", ""), "port": _st2.get("port", 5432),
                    "database": _st2.get("database", ""), "user": _st2.get("user", ""),
                    "secret_set": _st2.get("secret_set", False), "dsn_set": _st2.get("dsn_set", False),
                    "qdrant_url": _st2.get("qdrant_url", ""), "dsn_source": _st2.get("dsn_source", "none"),
                    "tested": _tested, "needs_sync": _needs_sync, "version": _sp["version"]})
            # ---- v1.20: connectors + semantic cache flush
            if u.path == "/api/v1/connectors":
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _kind = b.get("kind"); _name = b.get("name"); _config = b.get("config") or {}
                if not isinstance(_name, str) or not _name: raise RagosError("validation", "name is required", 400)
                _interval = b.get("interval_seconds", 0)
                if isinstance(_interval, bool) or not isinstance(_interval, int) or _interval < 0: raise RagosError("validation", "interval_seconds must be an integer >= 0", 400)
                # v1.22: an optional webhook trigger is validated
                # BEFORE the insert (so a bad cooldown never leaves a
                # half-created connector); the token itself is created
                # after, and its raw value is returned exactly once.
                _trig_req = b.get("trigger")
                _trig_cooldown = None
                if _trig_req is not None:
                    if not isinstance(_trig_req, dict): raise RagosError("validation", "trigger must be an object", 400)
                    _trig_cooldown = _trig_req.get("cooldown_seconds", 60)
                    if isinstance(_trig_cooldown, bool) or not isinstance(_trig_cooldown, int) or not 0 <= _trig_cooldown <= 3600: raise RagosError("validation", "trigger.cooldown_seconds must be an integer 0..3600", 400)
                # v1.21: one shared validation for all five kinds
                # (directory, rss, rest, database, mcp) — the same
                # function the sync path uses, so creation can never
                # accept a config the sync would reject.
                from connectors.sync import validate_connector_config as _vcc
                _config = _vcc(_kind, _config, STORE, ctx.tenant_id, EMBEDDER.name, interval_seconds=_interval)
                _cid = new_id("CONN")
                STORE.execute("INSERT INTO connectors VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                              (_cid, ctx.tenant_id, _kind, _name, json.dumps(_config), _interval, 1, None, "{}", ctx.user_id, now_iso()))
                self._audit(ctx, "connector_create", _kind, _name)
                _resp = {"connector_id": _cid, "kind": _kind, "name": _name, "interval_seconds": _interval}
                if _trig_req is not None:
                    from connectors.triggers import create_trigger_token as _ctt
                    _resp["trigger_token"] = _ctt(STORE, _cid, _trig_cooldown)
                    _resp["trigger_url"] = f"/api/v1/connectors/{_cid}/trigger"
                return self._send(201, _resp)
            if u.path.startswith("/api/v1/connectors/") and u.path.endswith("/sync") and len(u.path.split("/")) == 6:
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _cid = u.path.split("/")[4]
                _conn = STORE.query_one("SELECT * FROM connectors WHERE id=? AND tenant_id=?", (_cid, ctx.tenant_id))
                if not _conn: raise RagosError("not_found", "connector not found", 404)
                if not _conn["enabled"]: raise RagosError("validation", "connector is disabled", 400)
                # v1.22: one enqueue path for route, trigger and chain
                # — a second sync while one is pending/running returns
                # the existing job instead of racing it.
                from connectors.sync import enqueue_connector_sync as _ecs
                _jid, _created = _ecs(STORE, ctx.tenant_id, _cid, ctx.user_id)
                if not _created:
                    return self._send(200, {"job_id": _jid, "connector_id": _cid, "status": "already_pending"})
                from jobs.worker import try_claim as _claim, run_job as _runj
                import threading as _th
                def _do(jid=_jid):
                    if _claim(STORE, jid): _runj(STORE, CFG, EMBEDDER, ARTIFACTS, ROOT, jid)
                _th.Thread(target=_do, daemon=True).start()
                return self._send(201, {"job_id": _jid, "connector_id": _cid, "status": "pending"})
            if u.path == "/api/v1/connectors/preview-schedule":
                # v1.22: preview the next runs for a schedule the admin
                # is ABOUT to create — no connector, no side effects.
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _mode = b.get("mode")
                if _mode is None:
                    _mode = "cron" if b.get("cron") else "manual"
                if _mode not in ("manual", "interval", "cron"): raise RagosError("validation", "schedule.mode must be manual, interval or cron", 400)
                _iv = b.get("interval_seconds", 0)
                if _mode == "interval":
                    if isinstance(_iv, bool) or not isinstance(_iv, int) or _iv <= 0: raise RagosError("validation", "interval mode requires interval_seconds > 0", 400)
                import datetime as _dtp
                from connectors.schedule import next_runs_for_schedule as _nrsp
                _runs = _nrsp({"schedule": {"mode": _mode, "cron": b.get("cron", ""), "timezone": b.get("timezone", "UTC")}},
                              _iv if isinstance(_iv, int) and not isinstance(_iv, bool) else 0,
                              _dtp.datetime.now(_dtp.timezone.utc), 3)
                return self._send(200, {"mode": _mode, "next_runs": _runs})
            if u.path.startswith("/api/v1/connectors/") and u.path.endswith("/trigger-token") and len(u.path.split("/")) == 6:
                # v1.22: (re)generate the webhook trigger token. The
                # raw token is returned exactly once, here — the
                # server stores only its hash, so a later GET can
                # never reveal it again. Generating replaces any old
                # token (rotation = generation).
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _cid = u.path.split("/")[4]
                _conn = STORE.query_one("SELECT * FROM connectors WHERE id=? AND tenant_id=?", (_cid, ctx.tenant_id))
                if not _conn: raise RagosError("not_found", "connector not found", 404)
                _cd = b.get("cooldown_seconds", 60)
                from connectors.triggers import create_trigger_token as _ctt2
                _tok = _ctt2(STORE, _cid, _cd)
                self._audit(ctx, "connector_trigger_token", _cid, "generated")
                return self._send(201, {"connector_id": _cid, "trigger_token": _tok, "trigger_url": f"/api/v1/connectors/{_cid}/trigger", "cooldown_seconds": _cd})
            if u.path.startswith("/api/v1/connectors/") and u.path.endswith("/toggle") and len(u.path.split("/")) == 6:
                # v1.21: enable/disable without deleting (the GUI's
                # on/off switch). A disabled connector's sync route
                # and its recurring jobs both refuse to run.
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _cid = u.path.split("/")[4]
                _conn = STORE.query_one("SELECT * FROM connectors WHERE id=? AND tenant_id=?", (_cid, ctx.tenant_id))
                if not _conn: raise RagosError("not_found", "connector not found", 404)
                if not isinstance(b.get("enabled"), bool): raise RagosError("validation", "enabled must be a boolean", 400)
                STORE.execute("UPDATE connectors SET enabled=? WHERE id=?", (1 if b["enabled"] else 0, _cid))
                self._audit(ctx, "connector_toggle", _cid, f"enabled={b['enabled']}")
                return self._send(200, {"connector_id": _cid, "enabled": b["enabled"]})
            if u.path == "/api/v1/cache/semantic/flush":
                if not ctx.is_admin(): raise RagosError("forbidden", "cache flush is admin-only", 403)
                from retrieval.semantic_cache import flush as _scf
                _scf(STORE, ctx.tenant_id)
                self._audit(ctx, "semantic_cache_flush", ctx.tenant_id, "")
                return self._send(200, {"flushed": True})
            if u.path == "/api/v1/admin/config":
                if not ctx.is_admin(): raise RagosError("forbidden", "configuration is admin-only", 403)
                _scope = b.get("scope", "tenant")
                if _scope not in ("tenant", "global"): raise RagosError("validation", "scope must be tenant or global", 400)
                # Audit 4, P2: a non-dict config crashed deep_merge's
                # .items() with a 500.
                if b.get("config") is not None and not isinstance(b.get("config"), dict): raise RagosError("validation", "config must be an object", 400)
                if _scope == "global": _require_global_admin(ctx)
                _sid = "global" if _scope == "global" else ctx.tenant_id  # never trust a caller-supplied scope_id
                # Validate the merged result BEFORE writing, so a bad provider
                # setting cannot brick the next config read (validate raises).
                from common.config import deep_merge as _dm, validate as _val
                try: _val(_dm(effective_config(STORE, CFG, ctx.tenant_id), b.get("config", {})))
                except (AssertionError, ValueError) as _ae: raise RagosError("validation", f"invalid config: {_ae}", 400)
                _sp = save_profile(STORE, _scope, _sid, b.get("config", {}), ctx.role); self._audit(ctx, "admin_config", _scope, ",".join(sorted((b.get("config") or {}).keys()))); return self._send(200, _sp)
            raise RagosError("not_found", "route not found", 404)
        except RagosError as e: self._send(e.status, {"error": e.code, "message": e.message})
        except sqlite3.IntegrityError as e:
            # Audit 3, P1-15 follow-through: a UNIQUE race (duplicate
            # tenant+name, concurrent registration, concurrent dedup)
            # is a client conflict, not a server error.
            sys.stderr.write(f"req={getattr(self, '_req_id', '?')} conflict={e}\n"); self._send(409, {"error": "conflict", "message": "a record with the same unique key already exists"})
        except Exception as e: sys.stderr.write(f"req={getattr(self, '_req_id', '?')} error={type(e).__name__}: {e}\n"); self._send(500, {"error": "internal", "message": "internal error", "request_id": getattr(self, "_req_id", "unknown")})
    def do_PUT(self):
        self.do_POST()
    def do_PATCH(self):
        # Audit 3, P2-32: PATCH fell through to BaseHTTPRequestHandler's
        # default 501 HTML page, breaking API clients that expect JSON.
        # Audit 4, P3: the shape was nested {"error": {"code"...}},
        # unlike every other error in the API (flat {"error": code,
        # "message": ...}). Unified on the flat shape.
        self._req_id = uuid.uuid4().hex[:12]
        self._send(405, {"error": "method_not_allowed", "message": "PATCH is not supported; use PUT for updates"})
    def do_OPTIONS(self):
        self._req_id = uuid.uuid4().hex[:12]
        self._send(405, {"error": "method_not_allowed", "message": "OPTIONS is not supported"})
    def do_HEAD(self):
        # Headers only, no body (a JSON error body on HEAD would violate
        # the method contract and confuse proxies).
        self._req_id = uuid.uuid4().hex[:12]
        self.send_response(405); self.send_header("Content-Length", "0"); self.end_headers()
    def send_error(self, code, message=None, explain=None):
        # Audit 3, P2-32: BaseHTTPRequestHandler's default error pages are
        # HTML (501 for unknown verbs). API clients get JSON instead.
        # Audit 4, P3: flat error shape, like every other error.
        try:
            self._send(code, {"error": "http_error", "message": message or "http error"})
        except Exception: pass
    def handle_one_request(self):
        # Audit 3, P2-36: a burst of slow clients could queue unboundedly
        # on the thread pool. A non-blocking semaphore bounds in-flight
        # requests (limits.concurrency, default 8); excess gets a clean
        # 503 instead of an unbounded queue.
        _sem = getattr(H, "_CONCURRENCY_SEM", None)
        if _sem is not None and not _sem.acquire(blocking=False):
            try:
                self._req_id = uuid.uuid4().hex[:12]
                self._send(503, {"error": {"code": "busy", "message": "server is busy, retry shortly"}})
            except Exception: pass
            return
        try: super().handle_one_request()
        finally:
            if _sem is not None: _sem.release()
    def do_DELETE(self):
        self._req_id = uuid.uuid4().hex[:12]
        try:
            u = urlparse(self.path); ctx = self._auth(); self._rate(ctx)
            parts = u.path.strip("/").split("/")
            if len(parts) == 4 and parts[2] == "demo" and parts[3] == "load":
                # Remove exactly the marked demo documents, nothing else.
                ctx.check("upload")
                from administration.guidance import unload_demo as _ud
                _res = _ud(STORE, ctx)
                # Audit 4, P3: unload_demo called only the cascade —
                # unlike the DELETE route it left artifacts, S3 objects
                # and vector-mirror points behind. Clean the same three
                # for every removed demo document.
                _demo_cfg = effective_config(STORE, CFG, ctx.tenant_id)
                from storage.vector import delete_mirror_for_doc as _dmfd2
                for _dd in _res.get("documents", []):
                    _dmfd2(_demo_cfg, ctx.tenant_id, _dd["doc_id"])
                    try:
                        from storage.object import s3_for as _s3ud
                        _s3u = _s3ud(_demo_cfg)
                        if _s3u is not None: _s3u.delete(f"{ctx.tenant_id}/{_dd['doc_id']}/original.bin")
                    except Exception: pass
                    import shutil as _sh; _sh.rmtree(os.path.join(ARTIFACTS, ctx.tenant_id, _dd["doc_id"]), ignore_errors=True)
                try: self._flush(ctx)
                except Exception: pass
                self._audit(ctx, "demo_unload", "demo", f"removed={_res['removed']}")
                return self._send(200, _res)
            if len(parts) == 5 and parts[2] == "admin" and parts[3] == "api-keys":
                from administration.enterprise import revoke_api_key as _rak
                try: _res = _rak(STORE, ctx, parts[4])
                except LookupError as _e: raise RagosError("not_found", str(_e), 404)
                except PermissionError as _e: raise RagosError("forbidden", str(_e), 403)
                self._audit(ctx, "api_key_revoke", parts[4])
                return self._send(200, _res)
            if len(parts) == 5 and parts[2] == "admin" and parts[3] == "webhooks":
                if not ctx.is_admin(): raise RagosError("forbidden", "webhooks are admin-only", 403)
                from administration.enterprise import delete_webhook as _dwh
                try: _res = _dwh(STORE, ctx, parts[4])
                except LookupError as _e: raise RagosError("not_found", str(_e), 404)
                self._audit(ctx, "webhook_delete", parts[4])
                return self._send(200, _res)
            if len(parts) == 5 and parts[2] == "admin" and parts[3] == "eval-datasets":
                if not ctx.is_admin(): raise RagosError("forbidden", "eval datasets are admin-only", 403)
                from administration.enterprise import delete_dataset as _dds
                try: _res = _dds(STORE, ctx, parts[4])
                except LookupError as _e: raise RagosError("not_found", str(_e), 404)
                self._audit(ctx, "eval_dataset_delete", parts[4])
                return self._send(200, _res)
            if len(parts) == 4 and parts[2] == "connectors":
                # Deleting a connector stops future syncs; it does NOT
                # delete the documents it ingested (use the document
                # DELETE route for that — sync state is gone, so a
                # re-created connector would re-ingest from scratch).
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _cur = STORE.execute("DELETE FROM connectors WHERE id=? AND tenant_id=?", (parts[3], ctx.tenant_id))
                if _cur.rowcount == 0: raise RagosError("not_found", "connector not found", 404)
                # v1.22: a deleted connector's trigger token dies with
                # it — a stale token row must never outlive its
                # connector (and its pending jobs fail visibly as
                # not_found when the worker picks them up).
                STORE.execute("DELETE FROM connector_triggers WHERE connector_id=?", (parts[3],))
                self._audit(ctx, "connector_delete", parts[3], "")
                return self._send(200, {"deleted": parts[3]})
            if len(parts) == 5 and parts[2] == "connectors" and parts[4] == "trigger-token":
                if not ctx.is_admin(): raise RagosError("forbidden", "connectors are admin-only", 403)
                _conn = STORE.query_one("SELECT id FROM connectors WHERE id=? AND tenant_id=?", (parts[3], ctx.tenant_id))
                if not _conn: raise RagosError("not_found", "connector not found", 404)
                from connectors.triggers import delete_trigger_token as _dtt
                if not _dtt(STORE, parts[3]): raise RagosError("not_found", "no trigger token for this connector", 404)
                self._audit(ctx, "connector_trigger_token_delete", parts[3], "")
                return self._send(200, {"deleted": parts[3]})
            if len(parts) == 5 and parts[2] == "access" and parts[3] == "policies":
                if not ctx.is_admin(): raise RagosError("forbidden", "access policies are admin-only", 403)
                from access.policy import delete_policy as _dp
                if not _dp(STORE, ctx.tenant_id, parts[4]): raise RagosError("not_found", "policy not found", 404)
                self._audit(ctx, "access_policy_delete", parts[4])
                return self._send(200, {"deleted": parts[4]})
            if len(parts) == 4 and parts[2] == "sessions":
                sid = parts[3]; srow = STORE.query_one("SELECT * FROM sessions WHERE id=? AND tenant_id=?", (sid, ctx.tenant_id))
                if not srow or (srow["user_id"] != ctx.user_id and not ctx.is_admin()): raise RagosError("not_found", "session not found", 404)
                with STORE.transaction():
                    STORE.execute("DELETE FROM messages WHERE session_id=?", (sid,)); STORE.execute("DELETE FROM sessions WHERE id=?", (sid,))
                    # Audit 3, P3-5: session summaries survived session
                    # deletion and could be read via the summary endpoint.
                    STORE.execute("DELETE FROM summaries WHERE scope='session' AND scope_id=?", (sid,))
                return self._send(200, {"deleted": sid})
            if len(parts) == 4 and parts[2] in ("kbs", "assistants", "indexes", "agents"):
                kind, eid = parts[2], parts[3]
                table = {"kbs": "kbs", "assistants": "assistants", "indexes": "indexes", "agents": "agents"}[kind]
                # Audit 4, P3: existence was checked before permission,
                # so a viewer could probe IDs (404 vs 403 tells them
                # whether the object exists). Permission first.
                ctx.check("upload")
                if not STORE.query_one(f"SELECT id FROM {table} WHERE id=? AND tenant_id=?", (eid, ctx.tenant_id)): raise RagosError("not_found", f"{kind[:-1]} not found", 404)
                if kind == "kbs":
                    # Documents survive (unlinked); indexes for the KB and
                    # references from assistants are removed with it. All of
                    # it in one transaction: a crash mid-delete must not leave
                    # documents unlinked while the KB still exists (or vice versa).
                    with STORE.transaction():
                        STORE.execute("UPDATE documents SET kb_id=NULL WHERE kb_id=? AND tenant_id=?", (eid, ctx.tenant_id))
                        STORE.execute("DELETE FROM indexes WHERE kb_id=? AND tenant_id=?", (eid, ctx.tenant_id))
                        for _a in STORE.query("SELECT id, kb_ids_json FROM assistants WHERE tenant_id=?", (ctx.tenant_id,)):
                            _ids = [k for k in json.loads(_a["kb_ids_json"] or "[]") if k != eid]
                            STORE.execute("UPDATE assistants SET kb_ids_json=? WHERE id=?", (json.dumps(_ids), _a["id"]))
                        STORE.execute(f"DELETE FROM {table} WHERE id=? AND tenant_id=?", (eid, ctx.tenant_id))
                else:
                    STORE.execute(f"DELETE FROM {table} WHERE id=? AND tenant_id=?", (eid, ctx.tenant_id))
                STORE.audit(ctx.tenant_id, ctx.user_id, "delete", eid, f"deleted {kind[:-1]}")
                self._flush(ctx)  # KB unlinking changes which docs retrieve; cached results must not hide it
                return self._send(200, {"deleted": eid, "kind": kind[:-1]})
            if len(parts) == 4 and parts[2] == "workflows":
                # Audit 4, P3: workflows could be created but never
                # deleted. Same permission as creation (upload); the
                # workflow's runs go with it, in one transaction.
                ctx.check("upload")
                wid = parts[3]
                if not STORE.query_one("SELECT id FROM custom_workflows WHERE id=? AND tenant_id=?", (wid, ctx.tenant_id)): raise RagosError("not_found", "workflow not found", 404)
                with STORE.transaction():
                    STORE.execute("DELETE FROM workflow_runs WHERE workflow_id=? AND tenant_id=?", (wid, ctx.tenant_id))
                    STORE.execute("DELETE FROM custom_workflows WHERE id=? AND tenant_id=?", (wid, ctx.tenant_id))
                STORE.audit(ctx.tenant_id, ctx.user_id, "delete", wid, "deleted workflow")
                return self._send(200, {"deleted": wid})
            if len(parts) == 4 and parts[2] == "curated":
                # Audit 4, P3: curated answers could be created but
                # never deleted. Same permission as creation (review).
                ctx.check("review")
                cid = parts[3]
                if not STORE.query_one("SELECT id FROM curated_answers WHERE id=? AND tenant_id=?", (cid, ctx.tenant_id)): raise RagosError("not_found", "curated answer not found", 404)
                STORE.execute("DELETE FROM curated_answers WHERE id=? AND tenant_id=?", (cid, ctx.tenant_id))
                STORE.audit(ctx.tenant_id, ctx.user_id, "delete", cid, "deleted curated answer")
                return self._send(200, {"deleted": cid})
            if len(parts) == 4 and parts[2] == "documents":
                doc_id = parts[3]; row = STORE.query_one("SELECT * FROM documents WHERE id=?", (doc_id,))
                if not row or not AUTH.doc_visible(ctx, row): raise RagosError("not_found", "document not found", 404)
                if not AUTH.can_delete_doc(ctx, row): raise RagosError("forbidden", "only the document owner, a manager or an admin may delete it", 403)
                STORE.delete_document_cascade(doc_id)
                _del_cfg = effective_config(STORE, CFG, ctx.tenant_id)
                # Audit 4, P2: the vector mirror was never cleaned on
                # delete (delete_doc existed in the adapters with zero
                # callers). Remove the mirrored points too.
                from storage.vector import delete_mirror_for_doc as _dmfd
                _dmfd(_del_cfg, ctx.tenant_id, doc_id)
                try:
                    from storage.cache import redis_for as _rfd
                    _rcd = _rfd(_del_cfg)
                    if _rcd is not None: _rcd.scan_delete(f"ragos:{ctx.tenant_id}:")
                except Exception: pass
                try:
                    from storage.object import s3_for as _s3d
                    _s3d2 = _s3d(_del_cfg)
                    if _s3d2 is not None: _s3d2.delete(f"{ctx.tenant_id}/{doc_id}/original.bin")
                except Exception as _s3e:
                    # Audit 4, P2-9: the document is deleted regardless
                    # (failing the whole delete because S3 is down
                    # would be worse), but a failed S3 delete must not
                    # vanish — the object is orphaned until an operator
                    # cleans it up, so log it with the key.
                    import sys as _sys
                    _sys.stderr.write(f"s3 delete failed, orphan object remains: {ctx.tenant_id}/{doc_id}/original.bin: {_s3e}\n")
                import shutil; shutil.rmtree(os.path.join(ARTIFACTS, ctx.tenant_id, doc_id), ignore_errors=True)
                STORE.audit(ctx.tenant_id, ctx.user_id, "delete", doc_id, "cascade chunks/embeddings/facts/summaries")
                return self._send(200, {"deleted": doc_id, "cascade": True})
            raise RagosError("not_found", "route not found", 404)
        except RagosError as e: self._send(e.status, {"error": e.code, "message": e.message})
        except sqlite3.IntegrityError as e:
            # Audit 3, P1-15 follow-through: a UNIQUE race (duplicate
            # tenant+name, concurrent registration, concurrent dedup)
            # is a client conflict, not a server error.
            sys.stderr.write(f"req={getattr(self, '_req_id', '?')} conflict={e}\n"); self._send(409, {"error": "conflict", "message": "a record with the same unique key already exists"})
        except Exception as e: sys.stderr.write(f"req={getattr(self, '_req_id', '?')} error={type(e).__name__}: {e}\n"); self._send(500, {"error": "internal", "message": "internal error", "request_id": getattr(self, "_req_id", "unknown")})

def main():
    import argparse
    ap = argparse.ArgumentParser(); ap.add_argument("--https", action="store_true", help="serve HTTPS with a self-signed cert (auto-generated) or --certfile/--keyfile")
    ap.add_argument("--certfile", default=""); ap.add_argument("--keyfile", default=""); ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--allow-insecure-http", action="store_true", help="audit 4, P2-13: allow binding a non-loopback address without --https (bearer tokens travel in cleartext; only behind a TLS-terminating reverse proxy)")
    args = ap.parse_args()
    try: port = args.port or int(os.environ.get("RAGOS_PORT", "8890"))
    except ValueError: raise SystemExit("RAGOS_PORT must be an integer")
    host = os.environ.get("RAGOS_HOST", "127.0.0.1")  # audit v2: localhost by default; set RAGOS_HOST=0.0.0.0 only behind a TLS reverse proxy
    # Audit 4, P2-13: the old code only WARNED when binding a
    # non-loopback address without HTTPS, then served bearer tokens in
    # cleartext anyway. Refuse now, unless the operator explicitly
    # opts out (the documented case is a TLS-terminating reverse proxy
    # in front, where the hop to this server is trusted/local).
    # Audit 4, P3-9: fail fast with a readable message instead of a raw
    # OSError traceback when the port is taken or the data dir is not
    # writable.
    import ipaddress as _ip
    try: _loopback = _ip.ip_address(host).is_loopback
    except ValueError: _loopback = (host == "localhost")
    if not _loopback and not args.https and not args.allow_insecure_http:
        raise SystemExit("refusing to bind non-loopback address without --https: bearer tokens would travel in cleartext. "
                         "Use --https, put a TLS reverse proxy in front, or pass --allow-insecure-http if the hop to this server is trusted.")
    if not _loopback and not args.https:
        print("WARNING: binding a non-loopback address without --https (--allow-insecure-http given): bearer tokens will travel in cleartext. Put a TLS reverse proxy in front or use --https.", flush=True)
    try:
        os.makedirs(DATA, exist_ok=True)
        if not os.access(DATA, os.W_OK):
            raise SystemExit(f"data directory is not writable: {DATA}")
    except SystemExit: raise
    except OSError as _de:
        raise SystemExit(f"cannot create data directory {DATA}: {_de}")
    # Persistent job queue recovery: re-queue jobs interrupted by a restart,
    # then poll for pending jobs in the background (jobs/worker.py).
    try:
        from jobs.worker import reset_interrupted as _ri, poll_loop as _pl
        _n = _ri(STORE); 
        if _n: print(f"Job queue: {_n} interrupted job(s) re-queued", flush=True)
        import threading as _th2; _th2.Thread(target=_pl, args=(STORE, CFG, EMBEDDER, ARTIFACTS, ROOT), daemon=True).start()
    except Exception as _e: print(f"Job queue recovery skipped: {_e}", flush=True)
    # Audit 3, P2-36: bound in-flight requests (see handle_one_request).
    import threading as _th_sem
    H._CONCURRENCY_SEM = _th_sem.Semaphore(int(CFG.get("limits", {}).get("concurrency", 8)))
    try: srv = ThreadingHTTPServer((host, port), H)
    except OSError as _be:
        raise SystemExit(f"cannot bind {host}:{port}: {_be} (is another server already running there?)")
    # Audit pass 3, P2-5: graceful shutdown. SIGTERM/SIGINT (docker stop)
    # previously killed the process mid-request. shutdown() must run in a
    # thread other than the serve_forever thread, so the handler spawns one.
    import signal as _sig, threading as _th3
    def _graceful(_signum, _frame):
        print(f"Shutting down on signal {_signum} (draining in-flight requests)...", flush=True)
        _th3.Thread(target=lambda: (srv.shutdown(), srv.server_close()), daemon=True).start()
    _sig.signal(_sig.SIGTERM, _graceful); _sig.signal(_sig.SIGINT, _graceful)
    if args.https:
        import ssl, subprocess
        cert, key = args.certfile, args.keyfile
        if not cert:
            os.makedirs("certs", exist_ok=True); cert, key = "certs/cert.pem", "certs/key.pem"
            if not (os.path.exists(cert) and os.path.exists(key)):
                subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", key, "-out", cert,
                                "-days", "365", "-nodes", "-subj", "/CN=localhost",
                                "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"], check=True, capture_output=True)
                print("Self-signed certificate generated in ./certs/ (replace with a real cert for production).", flush=True)
        ctx_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx_ssl.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx_ssl.load_cert_chain(cert, key); srv.socket = ctx_ssl.wrap_socket(srv.socket, server_side=True)
        H.HTTPS = True
        print(f"Enterprise RAG OS on https://{host}:{port}  data={DATA}  (built-in HTTPS)", flush=True)
    else:
        print(f"Enterprise RAG OS on http://{host}:{port}  data={DATA}", flush=True)
    print(brand_banner(), flush=True)
    _emb = CFG.get("embedding", {}); _st = CFG.get("storage", {})
    print(f"Providers: embedding={_emb.get('provider')} vector_store={_st.get('vector_store')} cache={'redis' if _st.get('cache_enabled') else 'off'} object_store={'s3' if _st.get('object_store') else 'local'} neo4j={'on' if CFG.get('graph', {}).get('neo4j_url') else 'off'} smtp={'on' if CFG.get('smtp', {}).get('host') else 'off'} oidc={'on' if CFG.get('oidc', {}).get('issuer') else 'off'} (secrets come from environment only; see docs/PROVIDERS.md)", flush=True)
    srv.serve_forever()
if __name__ == "__main__": main()
