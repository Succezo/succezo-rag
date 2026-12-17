"""Runtime discovery + capability registry. Steps per spec §6, in order:
detect -> health -> version/api -> models -> manifests (where authorized) -> capability
determination from explicit metadata + controlled probes ONLY -> register verified,
unknown=None. No downloads, no GPU loads, no auto-started processes."""
from __future__ import annotations
import json, time
from common.util import new_id, now_iso
from providers.adapters import adapter_for

def _url_is_local(base_url):
    """Locality from the URL itself, not the caller's flag: a remote
    provider marked is_local used to enter strict-local routing pools
    (audit pass 3, P2-6). Loopback/private hosts are local; anything
    else is remote. Unparseable hosts fall back to the caller's flag
    (handled by the caller passing is_local=True explicitly)."""
    try:
        from urllib.parse import urlparse as _up
        import ipaddress as _ip
        _h = (_up(base_url).hostname or "").lower()
        if _h in ("localhost",): return True
        try:
            _addr = _ip.ip_address(_h)
            return _addr.is_loopback or _addr.is_private
        except ValueError:
            return _h.endswith(".local") or _h.endswith(".lan")
    except Exception:
        return False

def discover(store, providers_cfg):
    """providers_cfg: list of {name,kind,base_url,is_local}. Returns report."""
    report=[]; failures={}
    def _upsert_provider(name, kind, base_url, local, health, meta):
        # Audit 3, P2-11: the old code minted a fresh PRV id per discovery
        # and INSERT OR REPLACE'd on it, so every run duplicated providers
        # and models. Upsert by natural key (provider name) instead.
        row=store.query_one("SELECT id FROM providers WHERE name=?", (name,))
        if row:
            store.execute("UPDATE providers SET kind=?, base_url=?, is_local=?, is_remote=?, health=?, last_seen=?, meta_json=? WHERE id=?",
                          (kind, base_url, 1 if local else 0, 0 if local else 1, health, now_iso(), json.dumps(meta), row["id"]))
            return row["id"]
        pid=new_id("PRV")
        store.execute("INSERT INTO providers VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET kind=excluded.kind, base_url=excluded.base_url, is_local=excluded.is_local, is_remote=excluded.is_remote, health=excluded.health, last_seen=excluded.last_seen, meta_json=excluded.meta_json",
                      (pid,name,kind,base_url,1 if local else 0,0 if local else 1,health,now_iso(),json.dumps(meta)))
        row=store.query_one("SELECT id FROM providers WHERE name=?", (name,))
        return row["id"] if row else pid
    def _upsert_model(pid, mid, latency_ms):
        row=store.query_one("SELECT id FROM models WHERE provider_id=? AND model_id=?", (pid,mid))
        if row:
            store.execute("UPDATE models SET verified=1, last_discovery=?, latency_ms=? WHERE id=?", (now_iso(), latency_ms, row["id"]))
            return
        store.execute("INSERT INTO models VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(provider_id,model_id) DO UPDATE SET verified=1, last_discovery=excluded.last_discovery, latency_ms=excluded.latency_ms",
                      (new_id("MDL"),pid,mid,"chat",json.dumps({"verified_from":"runtime_api","tool_calling":None,"vision":None,"embedding":None,"audio":None}),1,now_iso(),latency_ms,None,None,None))
    for p in providers_cfg:
        try:
            ad=adapter_for(p["kind"], p["base_url"]); probe=ad.probe()
            _local = _url_is_local(p["base_url"]) if p.get("base_url") else bool(p.get("is_local", True))
            pid=_upsert_provider(p["name"],p["kind"],p["base_url"],_local,"healthy",probe.get("api",[]))
            for mid in probe["models"]: _upsert_model(pid,mid,probe.get("latency_ms"))
            report.append({"provider":p["name"],"kind":p["kind"],"healthy":True,"models":probe["models"],"latency_ms":round(probe.get("latency_ms",0),1)})
        except Exception as e:
            failures[p["name"]]=str(e)[:200]
            _local = _url_is_local(p["base_url"]) if p.get("base_url") else bool(p.get("is_local", True))
            _upsert_provider(p["name"],p["kind"],p["base_url"],_local,"unreachable",{})
            report.append({"provider":p["name"],"kind":p["kind"],"healthy":False,"models":[],"error":str(e)[:200]})
    store.metric_add("discovery_runs")
    return {"providers":report,"failures":failures,"discovered_at":now_iso(),
            "note":"Capabilities not reported by a runtime are stored as unknown (null), never invented."}
def list_models(store):
    out=[]
    for r in store.query("SELECT m.*, p.name AS provider_name, p.is_local, p.is_remote FROM models m JOIN providers p ON p.id=m.provider_id ORDER BY m.last_discovery DESC"):
        d=dict(r)
        try: d["capabilities"]=json.loads(d["capabilities_json"] or "{}")
        except Exception: d["capabilities"]={}
        out.append(d)
    return out
