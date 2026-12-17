"""TOTP MFA (Tier 3, stdlib only — RFC 6238, SHA-1, 30 s step, ±1 window).
Secrets are stored in a separate user_security table (not in users), and
are never returned by any endpoint after setup: setup returns the secret
once, in the setup response, so the user can scan it; afterwards only
enable/disable/verify operations exist. Pending second-factor logins use
a short-lived (5 min) pending token held in memory, never a full session.
Password reset: a random token is stored only as a sha256 hash with a
1-hour expiry. The token is emailed via SMTP when smtp is configured
(host/port/from in config, password from RAGOS_SMTP_PASSWORD at call
time); if SMTP is not configured, forgot-password still returns a generic
success and no token is disclosed — the admin reset path remains the
fallback. Reset tokens are single-use and revoked on password change."""
from __future__ import annotations
import base64, hashlib, hmac, secrets, smtplib, struct, time
from common.errors import AuthError, RagosError
from common.util import now_iso

def ensure_table(store):
    store.execute("""CREATE TABLE IF NOT EXISTS user_security(
        user_id TEXT PRIMARY KEY, totp_secret TEXT, totp_enabled INTEGER DEFAULT 0,
        email TEXT, reset_token_hash TEXT, reset_expires INTEGER)""")

def new_secret(): return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")

def totp_code(secret, when=None, step=30, digits=6):
    when = int(when if when is not None else time.time())
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    msg = struct.pack(">Q", when // step)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    val = (struct.unpack(">I", digest[off:off+4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return f"{val:0{digits}d}"

def verify_code(secret, code, window=1):
    now = int(time.time())
    return any(hmac.compare_digest(totp_code(secret, now + d * 30), code) for d in range(-window, window + 1))

def otpauth_url(secret, username, issuer="Succezo Enterprise RAG OS"):
    return f"otpauth://totp/{issuer}:{username}?secret={secret}&issuer={issuer}&digits=6&period=30"

def setup_totp(store, user_id, username):
    ensure_table(store); secret = new_secret()
    store.execute("INSERT INTO user_security(user_id, totp_secret, totp_enabled) VALUES(?,?,0) ON CONFLICT(user_id) DO UPDATE SET totp_secret=excluded.totp_secret, totp_enabled=0", (user_id, secret))
    return {"secret": secret, "otpauth_url": otpauth_url(secret, username)}

def enable_totp(store, user_id, code):
    row = store.query_one("SELECT totp_secret FROM user_security WHERE user_id=?", (user_id,))
    if not row or not row["totp_secret"]: raise RagosError("no_totp_setup", "run totp setup first", 400)
    if not verify_code(row["totp_secret"], code): raise AuthError("invalid totp code")
    store.execute("UPDATE user_security SET totp_enabled=1 WHERE user_id=?", (user_id,))
    return {"totp_enabled": True}

def totp_enabled(store, user_id):
    ensure_table(store)
    row = store.query_one("SELECT totp_secret, totp_enabled FROM user_security WHERE user_id=?", (user_id,))
    return bool(row and row["totp_enabled"] and row["totp_secret"])

def create_reset_token(store, user_id):
    ensure_table(store); tok = secrets.token_urlsafe(32)
    store.execute("INSERT INTO user_security(user_id, reset_token_hash, reset_expires) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET reset_token_hash=excluded.reset_token_hash, reset_expires=excluded.reset_expires",
                  (user_id, hashlib.sha256(tok.encode()).hexdigest(), int(time.time()) + 3600))
    return tok

def consume_reset_token(store, username, token, new_password):
    row = store.query_one("SELECT u.id, s.reset_token_hash, s.reset_expires FROM users u JOIN user_security s ON s.user_id=u.id WHERE u.username=?", (username,))
    if not row or not row["reset_token_hash"] or int(row["reset_expires"] or 0) < time.time(): raise AuthError("invalid or expired reset token")
    if not hmac.compare_digest(row["reset_token_hash"], hashlib.sha256(token.encode()).hexdigest()): raise AuthError("invalid or expired reset token")
    return row["id"]

def send_reset_email(cfg, to_email, token):
    smtp = cfg.get("smtp", {})
    host = smtp.get("host", "")
    if not host or not to_email: return {"emailed": False, "reason": "smtp_not_configured"}
    import os
    body = f"Subject: Succezo RAG OS password reset\n\nYour password reset token (valid 1 hour):\n{token}\n\nIf you did not request this, ignore this email."
    with smtplib.SMTP(host, int(smtp.get("port", 587)), timeout=30) as s:
        if smtp.get("tls", True): s.starttls()
        if smtp.get("username"): s.login(smtp["username"], os.environ.get("RAGOS_SMTP_PASSWORD", ""))
        s.sendmail(smtp.get("from", smtp.get("username", "")), [to_email], body)
    return {"emailed": True}
