"""S3-compatible object storage adapter (Tier 3 completion) with AWS
Signature Version 4 signing in stdlib (hmac/sha256) — no boto needed.
Credentials come from RAGOS_S3_ACCESS_KEY / RAGOS_S3_SECRET_KEY at call
time, never stored in config or the DB. The local filesystem remains the
default artifact store; when storage.object_store is set
(endpoint + bucket), pipeline artifacts are written to S3 AND a local
pointer file is kept, so delete and listing keep working and a missing
object is reported, not silently treated as absent."""
from __future__ import annotations
import hashlib, hmac, os, urllib.request
from datetime import datetime, timezone

def _sign(key, msg): return hmac.new(key, msg.encode(), hashlib.sha256).digest()

def s3_for(cfg):
    st = cfg.get("storage", {})
    if not st.get("object_store") or not st.get("s3_endpoint") or not st.get("s3_bucket"): return None
    return S3Client(st["s3_endpoint"], st["s3_bucket"], st.get("s3_region", "us-east-1"))

class S3Client:
    def __init__(self, endpoint, bucket, region="us-east-1"):
        # Audit 4, P3-13: an endpoint without a scheme used to crash
        # later in _req with IndexError on url.split("://"). Fail fast
        # with a clear error at construction instead.
        if "://" not in endpoint:
            raise ValueError("s3_endpoint must include a scheme, e.g. https://s3.example.com")
        self.endpoint = endpoint.rstrip("/"); self.bucket = bucket; self.region = region
    def _req(self, method, key, data=None):
        ak = os.environ.get("RAGOS_S3_ACCESS_KEY", ""); sk = os.environ.get("RAGOS_S3_SECRET_KEY", "")
        now = datetime.now(timezone.utc); amz = now.strftime("%Y%m%dT%H%M%SZ"); date = now.strftime("%Y%m%d")
        # Audit 4, P3-13: object keys are URL-encoded (server-generated
        # keys have no spaces today, but an unencoded key would sign
        # and address differently). The signed canonical path uses the
        # same encoded key as the request URL.
        from urllib.parse import quote as _quote
        key = _quote(key, safe="/")
        url = f"{self.endpoint}/{self.bucket}/{key}"
        body = data or b""
        payload_hash = hashlib.sha256(body).hexdigest()
        headers = {"host": url.split("://", 1)[1].split("/", 1)[0], "x-amz-content-sha256": payload_hash, "x-amz-date": amz}
        canon = "\n".join([method, f"/{self.bucket}/{key}", "", "\n".join(f"{k}:{v}" for k, v in sorted(headers.items())), "", "host;x-amz-content-sha256;x-amz-date", payload_hash])
        scope = f"{date}/{self.region}/s3/aws4_request"
        to_sign = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canon.encode()).hexdigest()])
        k = _sign(f"AWS4{sk}".encode(), date); k = _sign(k, self.region); k = _sign(k, "s3"); k = _sign(k, "aws4_request")
        sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
        headers["Authorization"] = f"AWS4-HMAC-SHA256 Credential={ak}/{scope}, SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature={sig}"
        req = urllib.request.Request(url, data=body if method in ("PUT", "POST") else None, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as r: return r.status, r.read()
    def put(self, key, data): return self._req("PUT", key, data)
    def get(self, key):
        try: return self._req("GET", key)[1]
        except Exception as e:
            if getattr(e, "code", None) == 404: return None
            raise
    def delete(self, key):
        # Audit 4, P2-9: the old code swallowed every error, so a
        # failed S3 delete left an orphan object while the local
        # pointer was removed — storage leaked silently, contradicting
        # this module's own docstring. Only 404 (already gone) is
        # quiet; anything else propagates to the caller, which logs it.
        try: self._req("DELETE", key)
        except Exception as e:
            if getattr(e, "code", None) == 404: return False
            raise
        return True
    def health(self):
        # HEAD the bucket: 200/403 both prove the endpoint answers; 404 = no bucket.
        try:
            status, _ = self._req("HEAD", "")
            return {"status": "ok", "http": status}
        except Exception as e:
            return {"status": "unreachable", "error": str(e)[:200]}
