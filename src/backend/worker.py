"""Background worker: notification delivery, appointment reminders, waitlist offers, data-retention purge.

    python -m backend.worker            loop forever (every WORKER_INTERVAL_SECONDS, default 30)
    python -m backend.worker --once     one pass, then exit (cron / tests)

Safe to run several copies against PostgreSQL: due notifications are claimed with FOR UPDATE SKIP LOCKED and
reminders are unique per appointment and channel. SIGTERM finishes the current pass and exits.
"""
import argparse
import logging
import os
import signal
import time

from .adapters.notify import senders_for
from .services.notification_service import NotificationService
from .services.waitlist_service import WaitlistService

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
        if purge:
            summary["purged"] = service.purge_expired()
        return summary


def main(argv=None):
    from .app import create_app

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=int(os.environ.get("WORKER_INTERVAL_SECONDS", 30)))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = create_app()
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
        except Exception:  # keep the loop alive; the next pass retries
            logger.exception("worker_pass_failed")
        if args.once or stopping["now"]:
            return 0
        while time.monotonic() - started < args.interval and not stopping["now"]:
            time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())
