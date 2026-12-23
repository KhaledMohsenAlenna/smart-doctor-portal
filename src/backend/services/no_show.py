"""No-show risk: a simple, explainable flag from the patient's own attendance in the last year.

Shown to reception and the doctor next to the appointment, so staff can call to confirm. It never blocks a booking.
"""
from datetime import timedelta

from sqlalchemy import func, select

from ..models import Appointment, AppointmentStatus, AvailabilitySlot, utcnow

LOOKBACK = timedelta(days=365)


def level_for(no_shows, attended):
    visits = no_shows + attended
    rate = no_shows / visits if visits else 0.0
    if no_shows >= 3 or (no_shows >= 2 and rate >= 0.5):
        return "high"
    if no_shows >= 1 and rate >= 0.25:
        return "medium"
    return None


def risk_for(database, patient_ids, now=None):
    """{patient_id: {"level": "high"|"medium"|None, "no_shows": n, "visits": n, "label": str}}."""
    ids = {pid for pid in patient_ids if pid is not None}
    if not ids:
        return {}
    now = now or utcnow()
    statement = (select(Appointment.patient_id, Appointment.status, func.count())
                 .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                 .where(Appointment.patient_id.in_(ids),
                        Appointment.status.in_([AppointmentStatus.NO_SHOW, AppointmentStatus.COMPLETED]),
                        AvailabilitySlot.starts_at >= now - LOOKBACK, AvailabilitySlot.starts_at < now)
                 .group_by(Appointment.patient_id, Appointment.status))
    counts = {pid: {"no_shows": 0, "attended": 0} for pid in ids}
    for patient_id, status, count in database.session.execute(statement):
        key = "no_shows" if status == AppointmentStatus.NO_SHOW else "attended"
        counts[patient_id][key] = count
    result = {}
    for pid, row in counts.items():
        level = level_for(row["no_shows"], row["attended"])
        visits = row["no_shows"] + row["attended"]
        label = (f"No-show risk {level}: missed {row['no_shows']} of {visits} visits this year" if level else "")
        result[pid] = {"level": level, "no_shows": row["no_shows"], "visits": visits, "label": label}
    return result
