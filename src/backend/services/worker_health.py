"""Worker liveness: every pass of `python -m backend.worker` stamps its row in worker_heartbeats.

state  ok       at least one worker beat within STALE_FACTOR x its interval and its last pass succeeded
       failing  beats arrive but passes keep failing (e.g. SMTP down, a bug): nothing is being delivered
       stale    no beat for longer than STALE_FACTOR x the interval: the worker died, hangs or lost the database
       missing  no worker has ever reported (not started, or a fresh database)
Used by /api/v1/health/worker (503 unless ok), `python -m backend.worker --check` (the container healthcheck) and the
badge on the admin Operations page. A silent worker death therefore shows up within a few minutes.
"""
import logging
import os
import socket
from datetime import timedelta

from sqlalchemy import delete, select

from ..models import WorkerHeartbeat, utcnow

logger = logging.getLogger(__name__)

STALE_FACTOR = 3
MIN_STALE_SECONDS = 90
FORGET_AFTER = timedelta(days=7)  # rows of containers that were replaced long ago


def default_worker_id():
    return (os.environ.get("WORKER_ID") or socket.gethostname() or "worker")[:80]


def _stale_after(row):
    return timedelta(seconds=max(MIN_STALE_SECONDS, STALE_FACTOR * max(1, row.interval_seconds or 30)))


class WorkerHealth:
    def __init__(self, database):
        self._database = database

    def beat(self, worker_id, interval_seconds, started_at, ok=True, error=None, now=None, counted=True):
        """Upserts this worker's row. counted=False: the start-up beat (no pass has run yet)."""
        now = now or utcnow()
        with self._database.transaction():
            session = self._database.session
            row = session.get(WorkerHeartbeat, worker_id, with_for_update=True)
            if row is None:
                row = WorkerHeartbeat(worker_id=worker_id, hostname=socket.gethostname()[:120], pid=os.getpid(),
                                      interval_seconds=interval_seconds, started_at=started_at, last_beat_at=now,
                                      passes=0, failures=0)
                session.add(row)
            if row.started_at != started_at:  # the process restarted under the same id
                row.started_at, row.pid, row.passes, row.failures = started_at, os.getpid(), 0, 0
            row.hostname = socket.gethostname()[:120]
            row.interval_seconds = interval_seconds
            row.last_beat_at = now
            if counted:
                row.passes = (row.passes or 0) + 1
                if ok:
                    row.last_success_at, row.last_error = now, None
                else:
                    row.failures = (row.failures or 0) + 1
                    row.last_error = (error or "error")[:200]
            session.execute(delete(WorkerHeartbeat).where(WorkerHeartbeat.last_beat_at < now - FORGET_AFTER,
                                                          WorkerHeartbeat.worker_id != worker_id))
        return row

    def rows(self):
        return self._database.session.execute(select(WorkerHeartbeat).order_by(WorkerHeartbeat.worker_id))\
            .scalars().all()

    @staticmethod
    def row_state(row, now):
        if now - row.last_beat_at > _stale_after(row):
            return "stale"
        if row.passes and (row.last_success_at is None or now - row.last_success_at > _stale_after(row)):
            return "failing"
        return "ok"

    def status(self, now=None, worker_id=None):
        """{"state", "workers": [...]} for all workers (or one). Worst-case wins only if no worker is ok."""
        now = now or utcnow()
        rows = [row for row in self.rows() if worker_id is None or row.worker_id == worker_id]
        workers = [{"worker_id": row.worker_id, "state": self.row_state(row, now),
                    "seconds_since_beat": int((now - row.last_beat_at).total_seconds()),
                    "seconds_since_success": int((now - row.last_success_at).total_seconds())
                    if row.last_success_at else None,
                    "passes": row.passes, "failures": row.failures, "last_error": row.last_error,
                    "interval_seconds": row.interval_seconds} for row in rows]
        workers.sort(key=lambda worker: worker["seconds_since_beat"])  # the freshest first
        states = {worker["state"] for worker in workers}
        if not workers:
            state = "missing"
        elif "ok" in states:
            state = "ok"
        elif "failing" in states:
            state = "failing"
        else:
            state = "stale"
        return {"state": state, "workers": workers}
