"""Redis cache adapter (Tier 3 completion) over raw RESP (stdlib sockets,
no redis library). Caching retrieval results is safe ONLY because the
cache key binds tenant + user + role + query + filters + config hash:
two users with different ACLs can never share an entry, and a config
change (which changes retrieval) changes the key. Ingest/delete flush
the tenant's entries via SCAN+DEL. If Redis is unreachable, the caller
falls back to uncached retrieval and records cache='redis_unavailable'
— never a stale or foreign result presented as fresh. TTL comes from
storage.cache_ttl_seconds."""
from __future__ import annotations
import hashlib, json, socket, threading

class RedisClient:
    def __init__(self, host="127.0.0.1", port=6379, password=None, db=0, use_tls=False):
        self.host, self.port, self.password, self.db, self.use_tls = host, port, password, db, use_tls
        self._local = threading.local()
    def _conn(self):
        s = socket.create_connection((self.host, self.port), timeout=5)
        if self.use_tls:
            import ssl as _ssl
            s = _ssl.create_default_context().wrap_socket(s, server_hostname=self.host)
        if self.password: self._cmd(s, "AUTH", self.password)
        if self.db: self._cmd(s, "SELECT", str(self.db))
        return s
    def _get_conn(self):
        # Audit 4, P2-10: the old code opened a new TCP connection
        # (plus a TLS handshake for rediss://) per command, so every
        # cacheable query paid 2+ connections. Keep one connection per
        # thread and reuse it; a dead connection is dropped and the
        # command retried once on a fresh one.
        s = getattr(self._local, "conn", None)
        if s is None:
            s = self._conn(); self._local.conn = s
        return s
    def _drop_conn(self):
        s = getattr(self._local, "conn", None)
        if s is not None:
            try: s.close()
            except Exception: pass
            self._local.conn = None
    def _run(self, *args):
        try: return self._cmd(self._get_conn(), *args)
        except (ConnectionError, OSError):
            # Server closed an idle connection (or a transient network
            # error): retry once on a fresh connection. -ERR replies
            # surface as ValueError and are NOT retried — the command
            # itself is invalid, so retrying cannot help.
            self._drop_conn()
            return self._cmd(self._get_conn(), *args)
    def _cmd(self, s, *args):
        out = f"*{len(args)}\r\n".encode()
        for a in args:
            b = str(a).encode(); out += f"${len(b)}\r\n".encode() + b + b"\r\n"
        s.sendall(out)
        return self._read(s)
    def _read(self, s):
        buf = b""
        while b"\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk: raise ConnectionError("redis connection closed")
            buf += chunk
        line, rest = buf.split(b"\r\n", 1)
        kind, val = line[:1], line[1:]
        if kind == b"+": return val.decode()
        if kind == b"-": raise ValueError(val.decode())
        if kind == b":": return int(val)
        if kind == b"$":
            n = int(val)
            if n < 0: return None
            data = rest
            while len(data) < n + 2:
                chunk = s.recv(4096)
                if not chunk: raise ConnectionError("redis connection closed")
                data += chunk
            return data[:n].decode()
        if kind == b"*":
            n = int(val)
            if n < 0: return None
            items = []
            # Re-read via a buffered approach: reuse _read on a wrapper is
            # complex; arrays are only used by SCAN, handled in scan().
            raise ValueError("unexpected array in simple read")
        raise ValueError(f"bad RESP kind {kind!r}")
    def ping(self):
        return self._run("PING") == "PONG"
    def get(self, key):
        v = self._run("GET", key)
        return json.loads(v) if v else None
    def setex(self, key, ttl, value):
        return self._run("SETEX", key, str(ttl), json.dumps(value))
    def scan_delete(self, prefix):
        """Delete keys with prefix via SCAN (COUNT 500) + DEL.
        Audit 4, P3-12: keys added mid-scan can be missed (documented
        Redis SCAN semantics); the TTL bounds any such staleness.
        Audit 3, P2-28: the old version opened a new connection per DEL
        (thousands of connections on a big tenant flush) and used bare
        asserts, so a Redis -ERR surfaced as AssertionError and was
        swallowed by ingest/delete as a successful flush. DELs now run
        over one connection, falling back to a fresh connection per key
        only if the server closed the previous one (one-shot test
        servers do this after each command). -ERR replies raise
        ValueError instead of AssertionError.
        """
        keys = []
        cursor = "0"
        while True:
            s = self._conn()
            try:
                s.sendall(f"*6\r\n$4\r\nSCAN\r\n${len(cursor)}\r\n{cursor}\r\n$5\r\nMATCH\r\n${len(prefix + '*')}\r\n{prefix}*\r\n$5\r\nCOUNT\r\n$3\r\n500\r\n".encode())
                raw = b""
                while raw.count(b"\r\n") < 2:
                    chunk = s.recv(4096)
                    if not chunk: raise ConnectionError("redis connection closed")
                    raw += chunk
                def read_bulk(buf):
                    while b"\r\n" not in buf:
                        chunk = s.recv(4096)
                        if not chunk: raise ConnectionError("redis connection closed")
                        buf += chunk
                    line, buf = buf.split(b"\r\n", 1)
                    if line[:1] != b"$": raise ValueError(f"unexpected RESP bulk header: {line!r}")
                    n = int(line[1:])
                    while len(buf) < n + 2:
                        chunk = s.recv(4096)
                        if not chunk: raise ConnectionError("redis connection closed")
                        buf += chunk
                    return buf[:n].decode(), buf[n+2:]
                while b"\r\n" not in raw:
                    chunk = s.recv(4096)
                    if not chunk: raise ConnectionError("redis connection closed")
                    raw += chunk
                line, raw = raw.split(b"\r\n", 1)
                if line != b"*2": raise ValueError(f"unexpected SCAN reply header: {line!r}")
                cursor, raw = read_bulk(raw)
                while b"\r\n" not in raw:
                    chunk = s.recv(4096)
                    if not chunk: raise ConnectionError("redis connection closed")
                    raw += chunk
                line, raw = raw.split(b"\r\n", 1)
                if line[:1] != b"*": raise ValueError(f"unexpected SCAN keys header: {line!r}")
                count = int(line[1:])
                for _ in range(count):
                    k, raw = read_bulk(raw); keys.append(k)
            finally: s.close()
            if cursor == "0": break
        deleted = 0; conn = None
        for k in keys:
            try:
                if conn is None: conn = self._conn()
                self._cmd(conn, "DEL", k); deleted += 1
            except Exception:
                try:
                    if conn is not None: conn.close()
                except Exception: pass
                conn = self._conn(); self._cmd(conn, "DEL", k); deleted += 1
        if conn is not None:
            try: conn.close()
            except Exception: pass
        return deleted

def cache_key(tenant_id, user_id, role, query, filters, cfg_hash, profile="general", top_k=None, use_graph=True):
    # Audit 3, P1-3: the old key omitted profile, top_k and use_graph, so
    # a general-profile/top_k=5/graph-on result was served for a
    # legal-profile/top_k=50/graph-off request (and config_used lied).
    raw = json.dumps([tenant_id, user_id, role, query, filters or {}, cfg_hash, profile, top_k, use_graph], sort_keys=True)
    return "ragos:" + tenant_id + ":" + hashlib.sha256(raw.encode()).hexdigest()

def redis_for(cfg):
    st = cfg.get("storage", {})
    if not st.get("cache_enabled") or not st.get("redis_url"): return None
    url = st["redis_url"]
    # redis:// or rediss:// (TLS) [:password@]host:port/db. The old regex
    # rejected rediss:// and malformed URLs silently (returning None, so
    # caching quietly turned off); rediss now wraps the socket in TLS.
    from urllib.parse import urlparse as _up
    try: u = _up(url)
    except Exception: return None
    if u.scheme not in ("redis", "rediss") or not u.hostname or not u.port: return None
    _db = 0
    if u.path and u.path.strip("/") != "":
        try: _db = int(u.path.strip("/"))
        except ValueError: return None
    return RedisClient(u.hostname, u.port, u.password, _db, use_tls=(u.scheme == "rediss"))
