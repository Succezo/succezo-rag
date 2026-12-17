"""Out-of-process persistent job worker: polls the jobs table and runs
pending jobs (same jobs/worker.py loop the server poller uses). Run it
alongside the server for a durable queue, or instead of the in-process
poller. Usage: python3 scripts/job_worker.py [interval_seconds]"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import validate, load_config
from storage.store import Store
from indexing.embedding import get_embedder
from jobs.worker import reset_interrupted, poll_loop
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.environ.get("RAGOS_DATA", os.path.join(ROOT, "data"))
if __name__ == "__main__":
    import signal, threading
    stop = threading.Event()
    def _drain(signum, frame):
        print(f"Job worker: signal {signum} — finishing the current job, then exiting (no new jobs claimed)", flush=True)
        stop.set()
    signal.signal(signal.SIGTERM, _drain); signal.signal(signal.SIGINT, _drain)
    cfg = validate(load_config()); store = Store(os.path.join(DATA, "ragos.db"))
    print(f"Job worker: {reset_interrupted(store)} interrupted job(s) re-queued", flush=True)
    poll_loop(store, cfg, get_embedder(cfg), os.path.join(DATA, "artifacts"), ROOT, interval=int(sys.argv[1]) if len(sys.argv) > 1 else 5, stop=stop)
    print("Job worker: drained, exiting", flush=True)
