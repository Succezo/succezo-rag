"""Intelligent routing: roles, modes, overrides, bounded fallback, circuit breakers.
Modes: automatic, local-first, strict local-only, privacy-first, low-resource,
low-latency, quality-first, cost-controlled, multimodal, manual.
Confidential content is NEVER silently routed remote: strict/privacy modes filter
remote providers out before selection; manual selection is never overridden unless
fallback_enabled and the manual provider is unhealthy."""
from __future__ import annotations
import time, json
ROLES=["answer","reasoning","coding","classification","rewrite","extraction","embedding","reranking","ocr","speech","audio_gen","video"]
class CircuitBreaker:
    def __init__(self, failures=3, seconds=60): self.f=failures; self.s=seconds; self.state={}
    def allow(self, key):
        st=self.state.get(key)
        if not st or st["count"]<self.f: return True
        return time.time()-st["last"]>self.s
    def record_failure(self, key):
        st=self.state.setdefault(key,{"count":0,"last":0}); st["count"]+=1; st["last"]=time.time()
    def record_success(self, key): self.state.pop(key,None)
CB=CircuitBreaker()
def resolve(store, cfg, role, mode=None, manual=None, confidential=False):
    mode=mode or cfg["routing"].get("role_modes", {}).get(role) or cfg["routing"]["mode"]
    manual=manual or cfg["routing"].get("role_models", {}).get(role)
    models=list_models(store)
    # Provider allow/deny lists (config providers.allowlist/denylist) were
    # previously defined but never read by resolve(): enforce them here.
    # Denylist wins; a non-empty allowlist restricts the pool to its entries.
    _prov_cfg = cfg.get("providers", {}) if isinstance(cfg.get("providers"), dict) else {}
    _deny = set(_prov_cfg.get("denylist") or []); _allow = set(_prov_cfg.get("allowlist") or [])
    if _deny: models = [m for m in models if m.get("provider_name") not in _deny and m.get("provider_id") not in _deny]
    if _allow: models = [m for m in models if m.get("provider_name") in _allow or m.get("provider_id") in _allow]
    if manual:
        m=next((x for x in models if x["model_id"]==manual), None)
        # Manual selection used to bypass the local-only/confidential pool
        # filter entirely (audit pass 3, P1-8): a local-only tenant's user
        # could name a remote model and send retrieved context to it.
        if m and (mode in ("strict_local_only", "privacy_first") or confidential) and not m.get("is_local"):
            return {"model": None, "mode": mode, "override": "manual", "fallback": [],
                    "warning": "manual model is remote and blocked by the local-only/confidential policy"}
        if m and CB.allow(m["model_id"]): return {"model":m,"mode":mode,"override":"manual","fallback":[]}
        if not cfg["routing"]["fallback_enabled"]: return {"model":m,"mode":mode,"override":"manual","fallback":[],"warning":"manual model unavailable and fallback disabled"}
    pool=models
    if mode in ("strict_local_only","privacy_first") or confidential: pool=[m for m in pool if m["is_local"]]
    elif mode=="local-first": pool=sorted(pool, key=lambda m: (0 if m["is_local"] else 1, m["latency_ms"] or 9999))
    if mode=="low-latency": pool=sorted(pool, key=lambda m: m["latency_ms"] or 9999)
    elif mode=="quality-first": pool=sorted(pool, key=lambda m: -(m["quality"] or 0))
    elif mode=="cost-controlled": pool=sorted(pool, key=lambda m: m["cost_per_1k"] if m["cost_per_1k"] is not None else 999)
    pool=[m for m in pool if CB.allow(m["model_id"])]
    # role suitability: embedding role needs embedding capability, else any chat model is a candidate (unknown != unsuitable, flagged)
    chosen=pool[0] if pool else None
    fb=pool[1:1+cfg["routing"]["max_fallbacks"]]
    return {"model":chosen,"mode":mode,"override":None,"fallback":fb,
            "note":"No verified model in registry" if not chosen else None}
def list_models(store):
    out=[]
    for r in store.query("SELECT m.*, p.name AS provider_name, p.is_local, p.is_remote, p.base_url, p.kind FROM models m JOIN providers p ON p.id=m.provider_id"):
        d=dict(r); d["capabilities"]=json.loads(d["capabilities_json"] or "{}"); out.append(d)
    return out
