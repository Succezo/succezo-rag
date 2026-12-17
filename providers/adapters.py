"""Provider adapters — plugin interface. Register a new runner by implementing
Adapter with probe() and generate(). Core never changes for a new runner.
Never invent capabilities: probe returns only what the runtime actually reports;
unknown fields stay None."""
from __future__ import annotations
import json, urllib.request, urllib.error, time
def _get(url, timeout=3):
    req=urllib.request.Request(url, headers={"Accept":"application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r: return json.loads(r.read().decode() or "{}")
def _post(url, payload, timeout=60):
    req=urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r: return json.loads(r.read().decode() or "{}")

class Adapter:
    kind="generic"; local=True
    def __init__(self, base_url): self.base_url=base_url.rstrip("/")
    def probe(self): raise NotImplementedError
    def generate(self, model, prompt, params): raise NotImplementedError

class OllamaAdapter(Adapter):
    kind="ollama"; local=True
    def probe(self):
        t=time.time(); data=_get(self.base_url+"/api/tags"); ms=(time.time()-t)*1000
        models=[m["name"] for m in data.get("models",[])]
        return {"healthy":True,"latency_ms":ms,"models":models,"version":None,"api":["/api/tags","/api/generate","/api/embed"]}
    def generate(self, model, prompt, params):
        d=_post(self.base_url+"/api/generate", {"model":model,"prompt":prompt,"stream":False,"options":{"temperature":params.get("temperature",0.2),"num_predict":params.get("max_tokens",1024)}})
        return d.get("response","")

class OpenAICompatAdapter(Adapter):
    kind="openai_compat"; local=True  # LM Studio, llama.cpp, vLLM, SGLang, LocalAI, TGI all expose /v1
    def probe(self):
        t=time.time(); data=_get(self.base_url+"/v1/models"); ms=(time.time()-t)*1000
        return {"healthy":True,"latency_ms":ms,"models":[m["id"] for m in data.get("data",[])],"version":None,"api":["/v1/models","/v1/chat/completions","/v1/embeddings"]}
    def generate(self, model, prompt, params):
        d=_post(self.base_url+"/v1/chat/completions", {"model":model,"messages":[{"role":"user","content":prompt}],"temperature":params.get("temperature",0.2),"max_tokens":params.get("max_tokens",1024)})
        return d["choices"][0]["message"]["content"]

class LlamaCppAdapter(OpenAICompatAdapter):
    kind="llama.cpp"; local=True
    def probe(self):
        base=super().probe()
        try: base["health"]=_get(self.base_url+"/health")
        except Exception: base["health"]=None
        return base

class AnthropicAdapter(Adapter):
    """Anthropic Messages API via API key (from env ANTHROPIC_API_KEY or provider config).
    Key is never logged or stored in the DB; it is read from the environment at call time."""
    kind="anthropic"; local=False
    def probe(self):
        # No model list is fetched without a key; probe reports availability honestly.
        import os
        return {"healthy": bool(os.environ.get("ANTHROPIC_API_KEY")), "latency_ms": None, "models": [], "version": None, "api": ["https://api.anthropic.com/v1/messages"]}
    def generate(self, model, prompt, params):
        import os
        key=os.environ.get("ANTHROPIC_API_KEY")
        if not key: raise RuntimeError("ANTHROPIC_API_KEY not set")
        req=urllib.request.Request("https://api.anthropic.com/v1/messages",
            data=json.dumps({"model": model, "max_tokens": params.get("max_tokens", 1024), "messages": [{"role": "user", "content": prompt}]}).encode(),
            headers={"Content-Type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01"})
        with urllib.request.urlopen(req, timeout=60) as r: d=json.load(r)
        return "".join(b.get("text", "") for b in d.get("content", []))

ADAPTERS={"ollama":OllamaAdapter,"openai_compat":OpenAICompatAdapter,"lm_studio":OpenAICompatAdapter,
          "llama.cpp":LlamaCppAdapter,"vllm":OpenAICompatAdapter,"sglang":OpenAICompatAdapter,
          "localai":OpenAICompatAdapter,"tgi":OpenAICompatAdapter,"mlx":OpenAICompatAdapter,
          "tensorrt_llm":OpenAICompatAdapter,"anthropic":AnthropicAdapter,"generic":OpenAICompatAdapter}
def adapter_for(kind, base_url): return ADAPTERS.get(kind, OpenAICompatAdapter)(base_url)
