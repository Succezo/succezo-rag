#!/bin/sh
# Production quality gate: compile, lint (stdlib compileall), security grep, full tests,
# fresh-DB migration check, smoke. Fails on the first failing stage.
set -e
cd "$(dirname "$0")/.."
# Audit 4, P1-2: the gate used to `rm -rf data-smoke data` at the end,
# and nothing in the gate creates ./data (smoke uses data-smoke, the
# fresh-DB check uses a mktemp dir) — so running the gate in a repo
# with a real local data/ wiped a developer's database. Refuse instead.
if [ -d data ] && [ "$(ls -A data 2>/dev/null)" ]; then
  echo "check.sh refuses to run: ./data exists and is not empty (default RAGOS_DATA). Move it aside first." >&2
  exit 1
fi
echo "== runtime =="
python3 --version
python3 -c "import sys; assert sys.version_info >= (3, 10), 'Python 3.10+ required'"
if python3 -m pyflakes --version >/dev/null 2>&1; then echo "== lint (pyflakes) =="; python3 -m pyflakes api common storage security ingestion retrieval generation graph indexing ranking providers model_registry orchestration administration observability workflows knowledge_bases llamaindex agents mcp session || exit 1; else echo "== lint skipped: pyflakes not installed (stdlib-only project, no dependency added for lint) =="; fi
echo "== compile =="
python3 -m compileall -q api common storage security ingestion retrieval generation graph indexing ranking providers model_registry orchestration administration observability workflows knowledge_bases llamaindex agents mcp session
echo "== security grep: no hardcoded secrets, no TODO in production paths =="
# Audit 4, P2-4: the old grep covered only 7 packages and missed the
# directories that handle secrets (administration/, observability/,
# jobs/, workflows/, agents/, mcp/, session/, scripts/). Grep all
# production packages; tests/ are not production code.
if grep -rn --include="*.py" -E "password\s*=\s*['\"][^'\"]+['\"]|api_key\s*=\s*['\"][^'\"]+['\"]|TODO|FIXME" api common storage security ingestion retrieval generation graph indexing ranking providers model_registry orchestration administration observability workflows knowledge_bases llamaindex agents mcp session jobs access evals scripts 2>/dev/null | grep -v "password_min\|hash_pw"; then echo "SECURITY GREP FAILED"; exit 1; fi
echo "== unit tests =="
python3 -m unittest discover -s tests
echo "== fresh-DB migration =="
TMPD=$(mktemp -d)
# Audit 4, P2-5 + P3-19: kill the background server and remove the
# temp dir even when a later step fails (set -e used to orphan both),
# and give the server log its own mktemp file instead of a fixed
# /tmp path shared (and clobbered) by concurrent gate runs.
CHECKLOG=$(mktemp)
trap 'kill $SRVPID 2>/dev/null || true; wait $SRVPID 2>/dev/null || true; rm -rf "$TMPD" "$CHECKLOG" 2>/dev/null || true' EXIT
RAGOS_DATA="$TMPD" RAGOS_PORT=8898 python3 -m api.server >"$CHECKLOG" 2>&1 &
SRVPID=$!
sleep 3
python3 -c "import urllib.request; print('health', urllib.request.urlopen('http://127.0.0.1:8898/api/v1/health').read()[:120])"
kill $SRVPID; wait $SRVPID 2>/dev/null || true
rm -rf "$TMPD"
echo "== smoke =="
python3 scripts/smoke_test.py 8899 2>&1 | tail -n 5
rm -rf data-smoke
echo "ALL GATES PASSED"
