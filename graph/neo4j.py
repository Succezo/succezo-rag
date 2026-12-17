"""Neo4j graph scale-out adapter (Tier 3 completion) via the Neo4j HTTP
transactional endpoint — no Bolt driver needed (stdlib urllib only).
Authentication: basic auth from RAGOS_NEO4J_USER / RAGOS_NEO4J_PASSWORD
at call time, never stored. The SQLite graph remains the source of truth;
Neo4j is a mirror + query path: sync() pushes a tenant's entities/facts,
neighbours() runs a Cypher neighbour query against the mirror. If Neo4j
is not configured, functions return status 'not_configured'; if it is
configured but unreachable, they raise — a failed mirror is never
reported as synced."""
from __future__ import annotations
import base64, json, os, urllib.request

def client_for(cfg):
    g = cfg.get("graph", {})
    url = (g.get("neo4j_url") or "").strip()
    if not url: return None
    return Neo4jClient(url, g.get("neo4j_database", "neo4j"))

class Neo4jClient:
    def __init__(self, base_url, database="neo4j"):
        self.base_url = base_url.rstrip("/"); self.database = database
    def _req(self, statements):
        user = os.environ.get("RAGOS_NEO4J_USER", "neo4j"); pw = os.environ.get("RAGOS_NEO4J_PASSWORD", "")
        auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
        req = urllib.request.Request(f"{self.base_url}/db/{self.database}/tx/commit",
                                     data=json.dumps({"statements": statements}).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}"})
        with urllib.request.urlopen(req, timeout=30) as r: data = json.load(r)
        if data.get("errors"): raise ValueError(str(data["errors"])[:300])
        return data["results"]
    def health(self):
        return self._req([{"statement": "RETURN 1 AS ok"}])
    def sync(self, store, tenant_id):
        """Push all of a tenant's entities/facts (MERGE = idempotent)."""
        ents = [dict(r) for r in store.query("SELECT * FROM entities WHERE tenant_id=?", (tenant_id,))]
        facts = [dict(r) for r in store.query("SELECT * FROM facts WHERE tenant_id=?", (tenant_id,))]
        stmts = []
        for e in ents:
            stmts.append({"statement": "MERGE (n:Entity {id: $id, tenant: $tenant}) SET n.name=$name, n.type=$type",
                          "parameters": {"id": e["id"], "tenant": tenant_id, "name": e["name"], "type": e["type"]}})
        for f in facts:
            stmts.append({"statement": "MATCH (a:Entity {id: $a, tenant: $tenant}), (b:Entity {id: $b, tenant: $tenant}) MERGE (a)-[r:REL {predicate: $pred, tenant: $tenant}]->(b)",
                          "parameters": {"a": f["subject_id"], "b": f["object_id"], "tenant": tenant_id, "pred": f["predicate"]}})
        for i in range(0, len(stmts), 200):
            if stmts[i:i+200]: self._req(stmts[i:i+200])
        return {"entities": len(ents), "facts": len(facts)}
    def neighbours(self, name, hops=1):
        res = self._req([{"statement": f"MATCH (n:Entity {{name: $name}})-[r:REL*1..{int(hops)}]-(m:Entity) RETURN DISTINCT m.name AS name, m.type AS type LIMIT 50",
                          "parameters": {"name": name}}])
        cols = res[0]["columns"] if res else []
        return [dict(zip(cols, row)) for row in (res[0]["data"] if res else [])]
