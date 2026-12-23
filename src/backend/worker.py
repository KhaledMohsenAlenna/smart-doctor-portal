"""Background worker: notification delivery, appointment reminders, waitlist offers, data-retention purge.

    python -m backend.worker            loop forever (every WORKER_INTERVAL_SECONDS, default 30)
    python -m backend.worker --once     one pass, then exit (cron / tests)
    python -m backend.worker --check    exit 0 if this worker's heartbeat is fresh, 1 if stale/failing/missing
                                        (the container healthcheck; WORKER_ID or the hostname names the worker)

Safe to run several copies against PostgreSQL: due notifications are claimed with FOR UPDATE SKIP LOCKED and
reminders are unique per appointment and channel. SIGTERM finishes the current pass and exits. Every pass stamps worker_heartbeats (services/worker_health.py), so
/api/v1/health/worker and the admin Operations page notice a worker that died or keeps failing.
"""
import argparse
import logging
import os
import signal
import time

from .adapters.notify import senders_for
from .models import utcnow
from .services.notification_service import NotificationService
from .services.messaging import ReplyService
from .services.waitlist_service import WaitlistService
from .services.worker_health import WorkerHealth, default_worker_id

logger = logging.getLogger("backend.worker")
PURGE_EVERY_SECONDS = 3600


def run_once(app, purge=True):
    with app.app_context():
        database, senders = app.extensions["database"], senders_for(app)
        service = NotificationService(database, app.config, senders)
        waitlist = WaitlistService(database, app.config, senders)
        summary = {"reminders": service.schedule_reminders(),
                   "offers_expired": waitlist.expire_offers()}
        summary["offers"] = waitlist.dispatch_offers()
        summary.update(service.dispatch_due())
        summary["replies"] = ReplyService(database, app.config, senders).dispatch_outbound()
        if purge:
            summary["purged"] = service.purge_expired()
        return summary


def heartbeat(app, worker_id, interval, started_at, ok=True, error=None, counted=True):
    """Never lets a heartbeat problem stop the worker (the database may be briefly away)."""
    try:
        with app.app_context():
            WorkerHealth(app.extensions["database"]).beat(worker_id, interval, started_at, ok=ok, error=error,
                                                          counted=counted)
    except Exception as failure:  # noqa: BLE001 - logged, the next pass retries
        logger.warning("worker_heartbeat_failed error=%s", type(failure).__name__)


def check(app, worker_id):
    """0 when this worker is healthy, 1 otherwise (prints one line for `docker inspect`)."""
    with app.app_context():
        status = WorkerHealth(app.extensions["database"]).status(worker_id=worker_id)
    print(f"worker={worker_id} state={status['state']}")
    return 0 if status["state"] == "ok" else 1


def main(argv=None):
    from .app import create_app

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--interval", type=int, default=int(os.environ.get("WORKER_INTERVAL_SECONDS", 30)))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = create_app()
    worker_id = default_worker_id()
    if args.check:
        return check(app, worker_id)
    started_at = utcnow()
    heartbeat(app, worker_id, args.interval, started_at, counted=False)
    stopping = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stopping.update(now=True))
    last_purge = 0.0
    while True:
        started = time.monotonic()
        purge = started - last_purge >= PURGE_EVERY_SECONDS
        try:
            summary = run_once(app, purge=purge)
            if purge:
                last_purge = started
            logger.info("worker_pass %s", summary)
        except Exception as failure:  # keep the loop alive; the next pass retries
            logger.exception("worker_pass_failed")
            heartbeat(app, worker_id, args.interval, started_at, ok=False, error=type(failure).__name__)
        else:
            heartbeat(app, worker_id, args.interval, started_at)
        if args.once or stopping["now"]:
            return 0
        while time.monotonic() - started < args.interval and not stopping["now"]:
            time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())
