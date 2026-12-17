"""Multimodal extraction (Tier 3 plug-ins, stdlib + external providers).
- OCR: the local `tesseract` binary, when installed and enabled. No binary
  is bundled and no OCR is faked: without tesseract, ocr_image() reports
  'tesseract_not_installed'.
- Vision / transcription: an OpenAI-compatible endpoint configured in
  multimodal.provider (base URL) + multimodal.model. The API key, if any,
  comes from RAGOS_MULTIMODAL_API_KEY at call time, never stored.
Without a configured provider, callers keep the honest media placeholder."""
from __future__ import annotations
import base64, json, os, shutil, subprocess, urllib.request

def ocr_image(data, cfg):
    if not cfg.get("multimodal", {}).get("ocr_enabled"): return {"status": "disabled", "text": ""}
    exe = shutil.which("tesseract")
    if not exe: return {"status": "tesseract_not_installed", "text": ""}
    try:
        proc = subprocess.run([exe, "stdin", "stdout", "--psm", "3"], input=data, capture_output=True, timeout=120)
        text = proc.stdout.decode("utf-8", "replace").strip()
        return {"status": "ok" if text else "no_text", "text": text}
    except Exception as e:
        return {"status": "error", "text": "", "error": str(e)[:200]}

def _openai_post(base_url, path, payload, api_key):
    headers = {"Content-Type": "application/json"}
    if api_key: headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(base_url.rstrip("/") + path, data=json.dumps(payload).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=120) as r: return json.load(r)

def vision_describe(data, fmt, cfg):
    mm = cfg.get("multimodal", {})
    if not mm.get("vision_enabled") or not mm.get("provider"): return {"status": "not_configured", "text": ""}
    model = mm.get("model", "")
    b64 = base64.b64encode(data).decode()
    payload = {"model": model, "messages": [{"role": "user", "content": [
        {"type": "text", "text": "Describe this image in detail, including any visible text."},
        {"type": "image_url", "image_url": {"url": f"data:image/{fmt};base64,{b64}"}}]}]}
    try:
        out = _openai_post(mm["provider"], "/v1/chat/completions", payload, os.environ.get("RAGOS_MULTIMODAL_API_KEY", ""))
        text = out["choices"][0]["message"]["content"]
        return {"status": "ok", "text": text}
    except Exception as e:
        return {"status": "error", "text": "", "error": str(e)[:200]}

def transcribe_audio(data, fmt, cfg):
    mm = cfg.get("multimodal", {})
    if not mm.get("transcription_enabled") or not mm.get("provider"): return {"status": "not_configured", "text": ""}
    # Multipart upload via stdlib (no requests dependency).
    boundary = "----ragos-multipart"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{mm.get('model', '')}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.{fmt}\"\r\n"
            f"Content-Type: audio/{fmt}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    key = os.environ.get("RAGOS_MULTIMODAL_API_KEY", "")
    if key: headers["Authorization"] = f"Bearer {key}"
    try:
        req = urllib.request.Request(mm["provider"].rstrip("/") + "/v1/audio/transcriptions", data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=300) as r: out = json.load(r)
        return {"status": "ok", "text": out.get("text", "")}
    except Exception as e:
        return {"status": "error", "text": "", "error": str(e)[:200]}
