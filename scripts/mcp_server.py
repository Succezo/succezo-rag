"""Stdio MCP server (local-only). Usage: python3 scripts/mcp_server.py
Reads JSON-RPC lines on stdin, writes responses on stdout. Uses a local system
tenant context; do not expose this process on a network. For network access use
the HTTP /mcp endpoint on the main server, which requires a Bearer token."""
import os, sys, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import load_config, validate
from storage.store import Store
from security.auth import AuthContext
from indexing.embedding import get_embedder
from mcp.server import MCPHandler
ROOT=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA=os.environ.get("RAGOS_DATA", os.path.join(ROOT, "data"))
CFG=validate(load_config()); STORE=Store(os.path.join(DATA, "ragos.db")); EMB=get_embedder(CFG)
CTX=AuthContext("system", "mcp-stdio", "admin", "default")
H=MCPHandler(STORE, CFG, EMB, CTX, os.path.join(DATA, "artifacts"))
for line in sys.stdin:
    line=line.strip()
    if not line: continue
    try: resp=H.handle(json.loads(line))
    except Exception as e: resp={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(e)[:200]}}
    if resp is not None: print(json.dumps(resp), flush=True)
