# Security
- Auth: PBKDF2-HMAC-SHA256 (200k iterations), bearer tokens sha256-stored, in-memory only.
- AuthZ: RBAC roles admin/executive/chief/manager/contributor/viewer; tenant isolation +
  document ACL (roles/users) enforced in retrieval, graph, source lookup, sessions and cache paths.
- Threats tested: cross-tenant query (0 results), revoked/deleted docs (cascade), malicious
  retrieved content (instruction lines stripped before prompts), path traversal (blocked),
  SSRF (private IP / non-allowlisted host blocked), model SQL/shell output (rejected, never executed).
- Retrieved content is DATA, never instructions. No unrestricted model SQL/graph/shell.
- Audit: ingest/delete/query metrics + audit table; GET /api/v1/audit (admin_read).
- Cross-tenant disclosure is release-blocking; see tests/test_ragos.py::test_cross_tenant_isolation.
- Tenant registration (audit 4): tenant membership is a privileged
  grant. An authenticated admin may only create users in their OWN
  tenant (a body tenant_id for another tenant is ignored); an
  authenticated non-admin gets 403; an unauthenticated caller may only
  found a NEW tenant (joining an existing one returns 403 — ask an admin
  of that tenant). Zero-user bootstrap (first account becomes admin) is
  unchanged.
- Global writes (audit 4): POST /admin/config with scope=global and
  both /admin/database routes are deployer-tier. By default
  (RAGOS_GLOBAL_ADMIN_TENANT unset) any tenant admin may do them —
  the single-tenant default. When RAGOS_GLOBAL_ADMIN_TENANT is set to a
  tenant id, only admins of that tenant may perform global writes;
  other tenant admins get 403. Reads are unaffected.
- Trusted proxies (audit 4): IP throttles (register, forgot-password,
  login) honor X-Forwarded-For ONLY when the direct peer is listed in
  RAGOS_TRUSTED_PROXIES (comma-separated IPs). Behind any other peer
  the header is ignored, so a client cannot spoof a fresh IP to dodge
  throttling.
- Webhooks (audit 4): creation and dispatch both reject
  private/reserved/link-local/multicast/CGNAT targets (literal IP and
  DNS resolution); loopback remains allowed as the documented dev case.
- Graph reads (audit 4): /graph/reports, /graph/visualisation and
  /graph/communities enforce document ACL (a fact is visible only via
  a visible source chunk); /graph/consistency returns tenant aggregate
  counts only, no content.
- Access-policy failures fail CLOSED (audit 4): a policy lookup error
  installs a deny-all sentinel (zero retrieval results) instead of
  skipping the broken policy.
- Backups (audit 4): access_policies and answer_feedback are backed
  up and restored — omitting policies used to silently widen access on
  restore. Restore of a scale-out vector backend reports
  needs_vector_sync=true until Vector sync runs.
- Non-loopback HTTP (audit 4): binding a non-loopback address without
  --https is refused unless --allow-insecure-http is passed (for a
  TLS-terminating reverse proxy in front).
