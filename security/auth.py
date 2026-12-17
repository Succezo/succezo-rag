"""AuthN/Z: PBKDF2 passwords, bearer tokens (sha256-stored, time-limited, revocable),
RBAC, tenant isolation. Permissions are enforced at every retrieval path — callers
must pass an AuthContext and filters are applied in SQL/Python, never only in the UI.
Cross-tenant disclosure is treated as release-blocking.
Production rules fixed in the audit (see docs/AUDIT_PRODUCTION.md):
- Self-registration cannot grant admin: the first-ever user is the bootstrap admin;
  later users are contributors unless an existing admin creates them.
- Passwords must meet the configured minimum length (default 8).
- Tokens expire (token_ttl_seconds, default 86400) and can be revoked (logout).
- Login is throttled per username (5 failed attempts / 10 minutes -> 429) to slow
  credential stuffing; successful login clears the counter."""
from __future__ import annotations
import hashlib, hmac, secrets, time
from common.errors import AuthError, Forbidden, RagosError
from common.util import new_id, now_iso, safe_token

ROLES = {"admin": 100, "executive": 80, "chief": 70, "manager": 60, "contributor": 40, "viewer": 20}
PERMS = {
 "admin": {"*"}, "executive": {"read","query","graph","review","admin_read"},
 "chief": {"read","query","graph","review"}, "manager": {"read","query","graph"},
 "contributor": {"read","query","upload"}, "viewer": {"read","query"},
}
def hash_pw(pw, salt): return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()
def token_hash(tok): return hashlib.sha256(tok.encode()).hexdigest()

def doc_visible_for(ctx, doc_row):
    """The single document-visibility predicate, shared by the REST layer,
    retrieval, KB export and graph filtering (audit 3: derived endpoints
    each re-implemented it or skipped it). A document is visible when it
    belongs to the caller's tenant and (no ACL, or the caller's role is
    listed, or the caller is listed by user id)."""
    if doc_row["tenant_id"] != ctx.tenant_id: return False
    import json
    try: roles = json.loads(doc_row["acl_roles"] or "[]")
    except Exception: roles = []
    try: users = json.loads(doc_row["acl_users"] or "[]")
    except Exception: users = []
    if roles and ctx.role not in roles and ctx.user_id not in users: return False
    if users and ctx.user_id not in users and not roles: return False
    return True

class AuthContext:
    # scopes=None means full role permissions. An API key sets scopes to
    # narrow them: a scoped context can never do more than its role,
    # and can do less (enterprise pack, v1.15). "*" in scopes means the
    # full role set (admin keys only, enforced at key creation).
    def __init__(self, user_id, username, role, tenant_id, scopes=None): self.user_id=user_id; self.username=username; self.role=role; self.tenant_id=tenant_id; self.scopes=scopes
    def can(self, action):
        if self.scopes is not None and "*" not in self.scopes and action not in self.scopes: return False
        return "*" in PERMS.get(self.role, set()) or action in PERMS.get(self.role, set())
    def check(self, action):
        if not self.can(action): raise Forbidden(f"role {self.role} may not {action}")
    def is_admin(self): return self.role == "admin"

class AuthService:
    def __init__(self, store, token_ttl_seconds=86400, password_min_length=8):
        import threading as _th
        self._register_lock = _th.Lock()
        self.store=store
        # Tier 3 completion: sessions are DB-backed (auth_tokens table), so a
        # restart no longer invalidates every login. Only the 5-minute 2FA
        # pending token stays in memory (it is not a session).
        self.store.execute("""CREATE TABLE IF NOT EXISTS auth_tokens(
            token_hash TEXT PRIMARY KEY, user_id TEXT, username TEXT, role TEXT,
            tenant_id TEXT, expires INTEGER)""")
        self.token_ttl_seconds=token_ttl_seconds; self.password_min_length=password_min_length
        self.failed_logins={}  # username -> (count, first_attempt_epoch)
        self._throttle_lock = _th.Lock()  # audit 3, P3-6: read-modify-write on this dict was racy
        # pending_token -> (username, expires_epoch, failed_attempts)
        self.pending_2fa={}
    def user_count(self):
        row=self.store.query_one("SELECT COUNT(*) c FROM users"); return row["c"] if row else 0
    def register(self, username, password, tenant_id="default", role="contributor", by_admin=False):
        return self._register_locked(username, password, tenant_id, role, by_admin)
    def _register_locked(self, username, password, tenant_id="default", role="contributor", by_admin=False):
        with self._register_lock:
            return self._register_inner(username, password, tenant_id, role, by_admin)
    def _register_inner(self, username, password, tenant_id="default", role="contributor", by_admin=False):
        """Service-level register (used by tests and by the admin path).
        API-level self-registration enforces the bootstrap rule separately in api/server.py."""
        if not username or not isinstance(username, str) or len(username) > 128: raise RagosError("bad_username", "invalid username", 400)
        # P1 (audit v2): tenant_id is user-supplied and flows into artifact filesystem
        # paths (ARTIFACTS/<tenant>/<doc>). An unvalidated tenant_id like "../../x"
        # would escape the artifact directory on ingest and on delete (rmtree).
        import re as _re
        if not isinstance(tenant_id, str) or not _re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tenant_id): raise RagosError("bad_tenant", "tenant_id must be 1-64 letters, digits, _ or -", 400)
        # Audit 4: a non-string password reached len() and crashed with
        # a 500 instead of a 400 (same class as the query-question bug).
        # Type-check first, in every password-accepting method.
        if not isinstance(password, str) or len(password) < self.password_min_length: raise RagosError("weak_password", f"password must be at least {self.password_min_length} characters", 400)
        if len(password) > 256: raise RagosError("bad_password", "password must be at most 256 characters", 400)
        if role not in ROLES: raise RagosError("bad_role", f"unknown role: {role}", 400)
        # Bootstrap rule enforced here (under the register lock), not only in
        # the HTTP handler: two simultaneous first registrations must not both
        # become admin. The first insert wins; later self-registrations that
        # claim admin are downgraded to contributor.
        if role == "admin" and not by_admin and self.user_count() > 0: role = "contributor"
        if self.store.query_one("SELECT id FROM users WHERE username=?", (username,)): raise RagosError("user_exists", "user exists", 409)
        salt=secrets.token_hex(16); uid=new_id("USR")
        # Audit v2: concurrent registrations for the same username both pass the
        # check above; the UNIQUE constraint then raises IntegrityError, which
        # surfaced as a 500. A race on a unique key is a 409, not a server error.
        import sqlite3 as _sqlite3
        try: self.store.execute("INSERT INTO users(id, username, pw_hash, salt, role, tenant_id, created_at) VALUES(?,?,?,?,?,?,?)", (uid, username, hash_pw(password,salt), salt, role, tenant_id, now_iso()))
        except _sqlite3.IntegrityError: raise RagosError("user_exists", "user exists", 409)
        self.store.execute("INSERT OR IGNORE INTO tenants VALUES(?,?,?,?)", (tenant_id, tenant_id, 2_000_000_000, now_iso()))
        return uid
    def _throttle_check(self, username, ip=None):
        with self._throttle_lock:
            return self._throttle_check_locked(username, ip)
    def _throttle_check_locked(self, username, ip=None):
        # Per (username, ip) throttle stops credential stuffing; a separate
        # high per-username ceiling (50/10 min) stops a single IP from
        # locking a victim out entirely (audit pass 3, P2-1: the old
        # per-username 5-fail lock was itself a lockout-DoS vector).
        key = (username, ip) if ip else username
        count, first = self.failed_logins.get(key, (0, 0))
        if count >= 5 and time.time() - first < 600: raise RagosError("rate_limited", "too many failed logins, try again later", 429)
        if time.time() - first >= 600: self.failed_logins.pop(key, None)
        if ip:
            ucount, ufirst = self.failed_logins.get(("__user__", username), (0, 0))
            if ucount >= 50 and time.time() - ufirst < 600: raise RagosError("rate_limited", "too many failed logins, try again later", 429)
            if time.time() - ufirst >= 600: self.failed_logins.pop(("__user__", username), None)
    def _issue(self, row):
        tok=safe_token(); ctx=AuthContext(row["id"], row["username"], row["role"], row["tenant_id"])
        self.store.execute("INSERT INTO auth_tokens VALUES(?,?,?,?,?,?)",
                           (token_hash(tok), row["id"], row["username"], row["role"], row["tenant_id"], int(time.time()+self.token_ttl_seconds)))
        return tok, ctx
    def login(self, username, password, ip=None):
        self._throttle_check(username, ip)
        # Audit 4: a non-string password crashed hash_pw().encode()
        # with a 500; it is simply bad credentials.
        if not isinstance(password, str):
            self._record_failed(username, ip)
            raise AuthError("bad credentials")
        row=self.store.query_one("SELECT * FROM users WHERE username=?", (username,))
        if not row or not hmac.compare_digest(hash_pw(password,row["salt"]), row["pw_hash"]):
            self._record_failed(username, ip)
            raise AuthError("bad credentials")
        # Enterprise pack (v1.15): a disabled account cannot sign in at
        # all — not just have its tokens rejected afterwards. Checked
        # after the password so the response does not reveal whether
        # the account exists or is disabled (same generic failure for
        # bad credentials; disabled is a distinct error only after a
        # correct password, which the caller already proved).
        try:
            _dis = row["disabled"]
        except Exception:
            _dis = 0
        if _dis: raise AuthError("account disabled")
        with self._throttle_lock:
            self.failed_logins.pop((username, ip) if ip else username, None)
            self.failed_logins.pop(("__user__", username), None)
        return self._issue(row)
    def _record_failed(self, username, ip=None):
        with self._throttle_lock:
            return self._record_failed_locked(username, ip)
    def _record_failed_locked(self, username, ip=None):
        # Audit 4, P3: sweep stale throttle entries (never-retried
        # usernames otherwise linger forever in memory).
        _now = time.time()
        for _k in list(self.failed_logins):
            if _now - self.failed_logins[_k][1] > 3600: del self.failed_logins[_k]
        key = (username, ip) if ip else username
        count, first = self.failed_logins.get(key, (0, time.time()))
        self.failed_logins[key] = (count+1, first if count else time.time())
        if ip:
            ucount, ufirst = self.failed_logins.get(("__user__", username), (0, time.time()))
            self.failed_logins[("__user__", username)] = (ucount+1, ufirst if ucount else time.time())
    def login_step1(self, username, password, ip=None):
        """Password check; if TOTP is enabled, return a pending token instead
        of a session (need_2fa). Returns (token, ctx, pending_token)."""
        self._throttle_check(username, ip)
        # Audit 4: non-string password is bad credentials, not a 500
        # (hash_pw would crash on .encode()).
        if not isinstance(password, str):
            self._record_failed(username, ip)
            raise AuthError("bad credentials")
        row=self.store.query_one("SELECT * FROM users WHERE username=?", (username,))
        if not row or not hmac.compare_digest(hash_pw(password,row["salt"]), row["pw_hash"]):
            self._record_failed(username, ip)
            raise AuthError("bad credentials")
        # Enterprise pack (v1.15): disabled accounts cannot sign in
        # (see login(); same rule on the TOTP path, which is the path
        # the live sign-in route actually uses).
        try:
            _dis = row["disabled"]
        except Exception:
            _dis = 0
        if _dis: raise AuthError("account disabled")
        with self._throttle_lock:
            self.failed_logins.pop((username, ip) if ip else username, None)
            self.failed_logins.pop(("__user__", username), None)
        # Fail closed: a 2FA-check error must never silently skip the second
        # factor (the old code swallowed every exception and issued a session).
        # totp_enabled creates the table if missing, so a remaining error is a
        # real DB failure and surfaces as 500 instead of a bypass.
        from security.mfa import totp_enabled as _te
        if _te(self.store, row["id"]):
            pend = safe_token(); self.pending_2fa[pend] = (username, time.time() + 300, 0)
            return None, None, pend
        tok, ctx = self._issue(row); return tok, ctx, None
    def verify_2fa(self, pending_token, code):
        # Audit pass 3, P1-6: TOTP codes were brute-forceable (no attempt
        # limit on the pending token). 5 wrong guesses invalidate the
        # pending token; the user must log in with their password again.
        entry = self.pending_2fa.get(pending_token)
        if not entry or time.time() > entry[1]:
            self.pending_2fa.pop(pending_token, None); raise AuthError("invalid or expired pending login")
        _username, _exp, _fails = entry[0], entry[1], entry[2] if len(entry) > 2 else 0
        row = self.store.query_one("SELECT * FROM users WHERE username=?", (_username,))
        if not row: self.pending_2fa.pop(pending_token, None); raise AuthError("invalid pending login")
        # Audit 4, P2 (F14): an admin may disable the account between
        # TOTP step 1 and step 2; the session must not issue anyway
        # (authenticate() would reject the token, but the response
        # must not claim a valid session).
        try:
            _dis = row["disabled"]
        except Exception:
            _dis = 0
        if _dis: self.pending_2fa.pop(pending_token, None); raise AuthError("account disabled")
        from security.mfa import totp_enabled as _te, verify_code as _vc
        srow = self.store.query_one("SELECT totp_secret FROM user_security WHERE user_id=?", (row["id"],))
        if not srow or not _vc(srow["totp_secret"], code):
            if _fails + 1 >= 5: self.pending_2fa.pop(pending_token, None)
            else: self.pending_2fa[pending_token] = (_username, _exp, _fails + 1)
            raise AuthError("invalid totp code")
        self.pending_2fa.pop(pending_token, None)
        return self._issue(row)
    def authenticate(self, auth_header):
        if not auth_header or not auth_header.startswith("Bearer "): raise AuthError("missing bearer <redacted>")
        raw = auth_header[7:].strip()
        row = self.store.query_one("SELECT * FROM auth_tokens WHERE token_hash=?", (token_hash(raw),))
        if not row:
            # Enterprise pack (v1.15): API-key fallback. A key is bound
            # to its owner and tenant, carries scopes, and is rejected
            # when revoked, expired, or owned by a disabled account.
            # Session tokens are tried first, so existing behaviour is
            # unchanged for every current caller.
            from administration.enterprise import authenticate_api_key as _aak
            _k = _aak(self.store, raw)
            if not _k: raise AuthError("invalid token")
            return AuthContext(_k[0], _k[1], _k[2], _k[3], scopes=_k[4])
        if time.time() > int(row["expires"]):
            self.store.execute("DELETE FROM auth_tokens WHERE token_hash=?", (token_hash(raw),)); raise AuthError("token expired")
        _user = self.store.query_one("SELECT username, role, tenant_id, disabled FROM users WHERE id=?", (row["user_id"],))
        if not _user: raise AuthError("invalid token")
        if _user["disabled"]: raise AuthError("account disabled")
        # Role/tenant come from the live user row, not the token snapshot, so
        # an admin demotion or tenant move takes effect without waiting for
        # the token to expire (previously a demoted admin kept admin rights
        # until re-login).
        return AuthContext(row["user_id"], _user["username"], _user["role"], _user["tenant_id"])
    def logout(self, auth_header):
        if auth_header and auth_header.startswith("Bearer "): self.store.execute("DELETE FROM auth_tokens WHERE token_hash=?", (token_hash(auth_header[7:].strip()),))
    def revoke_user(self, user_id):
        """Revoke every token belonging to a user (used on password change/reset)."""
        self.store.execute("DELETE FROM auth_tokens WHERE user_id=?", (user_id,))
    def refresh(self, auth_header):
        """Token rotation: a valid token is exchanged for a fresh one; the old token
        is revoked so a leaked token has a bounded lifetime after rotation.
        Audit 3, P3-2: the old logout-then-issue was three autocommits, so
        two concurrent refreshes with the same token both issued fresh
        tokens. Now the old token is consumed with a rowcount-checked
        DELETE inside the same transaction as the new issue; the loser
        gets an invalid-token error instead of a second live token."""
        ctx = self.authenticate(auth_header)
        tok = auth_header[7:].strip()
        # Audit 5: authenticate() also accepts API keys, but a key is
        # not a session token — the old code fell through to the
        # rowcount check and reported a valid key as "invalid token".
        # Reject explicitly so the failure is diagnosable, and so a
        # key can never be consumed as if it were a session.
        if not self.store.query_one("SELECT * FROM auth_tokens WHERE token_hash=?", (token_hash(tok),)):
            raise AuthError("refresh requires a session token, not an API key")
        with self.store.transaction():
            cur = self.store.execute("DELETE FROM auth_tokens WHERE token_hash=?", (token_hash(tok),))
            if cur.rowcount != 1: raise AuthError("invalid token")
            row = self.store.query_one("SELECT * FROM users WHERE id=?", (ctx.user_id,))
            if not row: raise AuthError("invalid token")
            return self._issue(row)
    def change_password(self, username, current_password, new_password):
        row = self.store.query_one("SELECT * FROM users WHERE username=?", (username,))
        if not isinstance(current_password, str): raise AuthError("bad credentials")
        if not row or not hmac.compare_digest(hash_pw(current_password, row["salt"]), row["pw_hash"]): raise AuthError("bad credentials")
        if not isinstance(new_password, str) or len(new_password) < self.password_min_length: raise RagosError("weak_password", f"password must be at least {self.password_min_length} characters", 400)
        salt = secrets.token_hex(16)
        self.store.execute("UPDATE users SET pw_hash=?, salt=? WHERE id=?", (hash_pw(new_password, salt), salt, row["id"]))
        self.revoke_user(row["id"])
    def admin_reset_password(self, username, new_password):
        row = self.store.query_one("SELECT * FROM users WHERE username=?", (username,))
        if not row: raise RagosError("not_found", "user not found", 404)
        if not isinstance(new_password, str) or len(new_password) < self.password_min_length: raise RagosError("weak_password", f"password must be at least {self.password_min_length} characters", 400)
        salt = secrets.token_hex(16)
        self.store.execute("UPDATE users SET pw_hash=?, salt=? WHERE id=?", (hash_pw(new_password, salt), salt, row["id"]))
        self.revoke_user(row["id"])
    def doc_visible(self, ctx, doc_row):
        return doc_visible_for(ctx, doc_row)
    def can_delete_doc(self, ctx, doc_row):
        """Owner, manager or admin may delete; contributors may only delete their own.
        Production audit 5: the viewer role is read-only by definition
        (PERMS: read, query), so a viewer must never edit or delete —
        even a document they created before being demoted to viewer.
        Without this, a demoted owner could re-publish a restricted
        document (widening its acl_roles) or delete tenant content.
        Every other mutation route already requires the upload
        permission; document edit/delete used ownership alone, so the
        viewer exclusion is the minimal fix that keeps manager and
        senior-role owners working exactly as before."""
        if doc_row["tenant_id"] != ctx.tenant_id: return False
        if ctx.role == "viewer": return False
        owner = doc_row["owner_id"] if "owner_id" in doc_row.keys() else None
        return ctx.is_admin() or ctx.role == "manager" or (owner and owner == ctx.user_id) or owner is None and ctx.role in ("admin", "manager")
