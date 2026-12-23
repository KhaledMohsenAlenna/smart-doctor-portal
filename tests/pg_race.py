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


def reply_worker(url, message_id, phone, barrier, results):
    """Delivers the same inbound WhatsApp message as a provider retry would, at the same moment as another process."""
    from backend.daos.database import Database
    from backend.models import Channel
    from backend.services.messaging import ReplyService

    database = Database(url, pool_size=1, max_overflow=0)
    try:
        service = ReplyService(database, {"PROMPT_TTL_HOURS": 72})
        barrier.wait(timeout=30)
        try:
            results.put(("ok", service.handle("META", message_id, Channel.WHATSAPP, phone, text="1")))
        except Exception as error:
            results.put((type(error).__name__, str(error)))
    finally:
        database.dispose()


def otp_worker(url, secret_key, phone, code, barrier, results):
    """Uses the same one-time code at the same moment as another process: only one may succeed."""
    from backend.daos.database import Database
    from backend.models import OtpPurpose
    from backend.services.otp_service import OtpService

    database = Database(url, pool_size=1, max_overflow=0)
    try:
        service = OtpService(database, {"SECRET_KEY": secret_key})
        barrier.wait(timeout=30)
        try:
            service.verify(phone, OtpPurpose.LOGIN, code)
            results.put(("ok", None))
        except Exception as error:
            results.put((type(error).__name__, None))
    finally:
        database.dispose()
