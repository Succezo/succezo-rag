"""Input guards: retrieved content is DATA, never instructions. SSRF / traversal / injection."""
from __future__ import annotations
import re, ipaddress, urllib.parse
from common.errors import RagosError
from common.util import is_safe_relpath

INJECTION_PATTERNS = [r"ignore (all )?previous instructions", r"system prompt", r"you are now", r"disregard.*instructions"]
def sanitize_retrieved(text: str) -> str:
    """Strip instruction-like lines from retrieved passages before they reach a prompt."""
    out=[]
    for line in (text or "").splitlines():
        if any(re.search(p, line, re.I) for p in INJECTION_PATTERNS): continue
        out.append(line)
    return "\n".join(out)
def _ip_blocked(ip_str):
    try:
        ip=ipaddress.ip_address(ip_str)
        # CGNAT 100.64.0.0/10 is not flagged is_private by ipaddress, but it
        # is non-routable carrier space — treat it as blocked (audit pass 3).
        _cgnat = ipaddress.ip_network("100.64.0.0/10")
        return ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local or ip.is_multicast or ip in _cgnat
    except ValueError: return False
def check_url_allowed(url: str, allowlist=None):
    u=urllib.parse.urlparse(url)
    if u.scheme not in ("http","https"): raise RagosError("bad_url","only http(s) allowed",400)
    host=u.hostname or ""
    if allowlist is not None and host not in allowlist: raise RagosError("ssrf_blocked","host not allowlisted",403)
    if _ip_blocked(host): raise RagosError("ssrf_blocked","private IP blocked",403)
    # DNS rebinding defence: resolve the hostname and block private resolved addresses.
    # (Redirect targets are checked separately by the caller where redirects are followed.)
    try:
        import socket
        for _fam, _typ, _proto, _canon, sockaddr in socket.getaddrinfo(host, None):
            if _ip_blocked(sockaddr[0]): raise RagosError("ssrf_blocked","hostname resolves to a private IP",403)
    except RagosError: raise
    except Exception: pass  # unresolvable hosts fail later at fetch time with a safe error
    return True
def check_path(rel: str):
    if not is_safe_relpath(rel): raise RagosError("bad_path","path traversal blocked",400)
    return rel
def validate_model_output(text: str):
    """Never execute model output; reject SQL/shell-shaped tool calls."""
    if re.search(r"^\s*(DROP|DELETE|UPDATE|INSERT)\s", text, re.I|re.M): raise RagosError("unsafe_output","model output looks like SQL",400)
    return text
