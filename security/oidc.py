"""OIDC SSO (Tier 3, stdlib only). Discovery via the provider's
/.well-known/openid-configuration, authorization-code flow, and RS256
id_token verification against the provider JWKS using pure-Python RSA
(pow with the public exponent/modulus — no cryptography library needed).
Client secrets are never stored in the database: the OIDC client_secret
is read from RAGOS_OIDC_CLIENT_SECRET at call time. The provider's
issuer, client_id and redirect URI live in config 'oidc' (admin-set,
client_secret field is accepted on write and then dropped, never read
back). Users who arrive via SSO are created as contributors in the
tenant named by config oidc.tenant (default 'default') unless they
already exist; their role is never taken from the id_token (that would
let an IdP claim admin) — an existing admin promotes them afterwards."""
from __future__ import annotations
import base64, hashlib, hmac, json, os, secrets, urllib.parse, urllib.request

def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

def _get_json(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r: return json.load(r)

def discover(issuer):
    return _get_json(issuer.rstrip("/") + "/.well-known/openid-configuration")

def authorize_url(cfg, state, nonce):
    oidc = cfg.get("oidc", {})
    disc = discover(oidc["issuer"])
    params = {"client_id": oidc["client_id"], "response_type": "code", "scope": "openid email profile",
              "redirect_uri": oidc["redirect_uri"], "state": state, "nonce": nonce}
    return disc["authorization_endpoint"] + "?" + urllib.parse.urlencode(params), disc

def _verify_rs256(token, jwks):
    header_b64, payload_b64, sig_b64 = token.split(".")
    header = json.loads(_b64d(header_b64)); payload = json.loads(_b64d(payload_b64))
    key = next((k for k in jwks["keys"] if k.get("kid") == header.get("kid") and k.get("kty") == "RSA"), None)
    if not key: raise ValueError("no matching JWKS key")
    n = int.from_bytes(_b64d(key["n"]), "big"); e = int.from_bytes(_b64d(key["e"]), "big")
    sig = int.from_bytes(_b64d(sig_b64), "big")
    em = pow(sig, e, n).to_bytes((n.bit_length() + 7) // 8, "big")
    digest = hashlib.sha256(f"{header_b64}.{payload_b64}".encode()).digest()
    # PKCS#1 v1.5: 0x00 0x01 0xFF.. 0x00 || DigestInfo(SHA-256) || digest
    t_prefix = bytes.fromhex("3031300d060960864801650304020105000420")
    expected = b"\x00\x01" + b"\xff" * (len(em) - len(t_prefix) - len(digest) - 3) + b"\x00" + t_prefix + digest
    if not hmac.compare_digest(em, expected): raise ValueError("bad id_token signature")
    return payload

def exchange_and_verify(cfg, code, nonce=None):
    oidc = cfg.get("oidc", {})
    disc = discover(oidc["issuer"])
    data = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code,
                                   "redirect_uri": oidc["redirect_uri"], "client_id": oidc["client_id"],
                                   "client_secret": os.environ.get("RAGOS_OIDC_CLIENT_SECRET", "")}).encode()
    req = urllib.request.Request(disc["token_endpoint"], data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r: tokens = json.load(r)
    jwks = _get_json(disc["jwks_uri"])
    claims = _verify_rs256(tokens["id_token"], jwks)
    if claims.get("iss") != disc["issuer"]: raise ValueError("issuer mismatch")
    import time as _time
    _exp = claims.get("exp")
    if _exp is None or int(_exp) <= int(_time.time()): raise ValueError("id_token expired or missing exp")
    _aud = claims.get("aud")
    _auds = _aud if isinstance(_aud, list) else [_aud]
    if oidc["client_id"] not in _auds: raise ValueError("id_token audience mismatch")
    if nonce is not None and claims.get("nonce") != nonce: raise ValueError("id_token nonce mismatch")
    if claims.get("email_verified") is False: raise ValueError("email not verified by IdP")
    return claims
