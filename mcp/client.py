"""MCP IN: client for external MCP servers (stdio subprocess or HTTP JSON-RPC).
External tool results are treated as untrusted data: they are labelled with the
server/tool name, never auto-cited as documents, and never executed. A failing
external server never breaks the core pipeline — the caller decides whether to
include its output as extra evidence."""
from __future__ import annotations
import json, subprocess, urllib.request

class MCPClient:
    def __init__(self, transport="stdio", command=None, args=None, url=None):
        self.transport=transport; self.command=command; self.args=args or []; self.url=url; self.proc=None; self._id=0
    def _next_id(self): self._id+=1; return self._id
    def connect_stdio(self):
        self.proc=subprocess.Popen([self.command]+self.args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return self._stdio_call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "enterprise-rag-os", "version": "2.1"}})
    def _stdio_call(self, method, params):
        mid=self._next_id(); req=json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params})+"\n"
        self.proc.stdin.write(req); self.proc.stdin.flush()
        line=self.proc.stdout.readline()
        if not line: raise RuntimeError("external MCP server closed stdout")
        resp=json.loads(line)
        if "error" in resp: raise RuntimeError(str(resp["error"]))
        return resp.get("result")
    def list_tools(self):
        if self.transport=="stdio": return self._stdio_call("tools/list", {})
        req=urllib.request.Request(self.url, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r: return json.load(r)["result"]
    def list_resources(self):
        # v1.21: MCP IN as an ingestion source reads resources (the
        # standard MCP data surface), not tools. Tool results stay
        # untrusted extra evidence and are never ingested as documents.
        if self.transport=="stdio": return self._stdio_call("resources/list", {})
        req=urllib.request.Request(self.url, data=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}}).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r: return json.load(r)["result"]
    def read_resource(self, uri):
        if self.transport=="stdio": return self._stdio_call("resources/read", {"uri": uri})
        req=urllib.request.Request(self.url, data=json.dumps({"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": uri}}).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r: data=json.load(r)
        if "error" in data: raise RuntimeError(str(data["error"]))
        return data["result"]
    def call_tool(self, name, arguments):
        if self.transport=="stdio": return self._stdio_call("tools/call", {"name": name, "arguments": arguments})
        req=urllib.request.Request(self.url, data=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}}).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r: data=json.load(r)
        if "error" in data: raise RuntimeError(str(data["error"]))
        return data["result"]
    def close(self):
        if self.proc:
            try:
                self.proc.terminate()
                try: self.proc.wait(timeout=3)
                except Exception: self.proc.kill()
                for f in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                    try: f.close()
                    except Exception: pass
            except Exception: pass
            self.proc=None
    def __enter__(self): return self
    def __exit__(self, *a): self.close()
