"""Worker processes for the PostgreSQL concurrency tests. Each process has its own engine and connections, so the
race is real: row locks and the partial unique index are what decide the winner, not Python."""


def book_worker(url, user_id, clinic_id, slot_id, barrier, results):
    from backend.daos.database import Database
    from backend.models import Actor, Role
    from backend.services.booking_service import BookingService

    database = Database(url, pool_size=1, max_overflow=0)
    try:
        service = BookingService(database)
        actor = Actor.of(user_id, Role.PATIENT, clinic_id)
        barrier.wait(timeout=30)
        try:
            service.book(actor, slot_id)
            results.put(("ok", user_id, slot_id))
        except Exception as error:  # the losing side must fail cleanly with a domain error
            results.put((type(error).__name__, user_id, slot_id))
    finally:
        database.dispose()
