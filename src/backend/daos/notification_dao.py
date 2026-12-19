from sqlalchemy import or_, select

from ..models import Appointment, AvailabilitySlot, Channel, DeliveryStatus, Doctor, Notification
from .base_dao import BaseDAO


class NotificationDAO(BaseDAO):
    model = Notification

    def __init__(self, database):
        super().__init__(database)

    def queue(self, appointment_id, recipient_user_id, notification_type, channel=Channel.EMAIL):
        """Adds a PENDING notification; a sender job delivers it later (Phase 5)."""
        return self.save(Notification(appointment_id=appointment_id, recipient_user_id=recipient_user_id,
                                      type=notification_type, channel=channel,
                                      status=DeliveryStatus.PENDING, attempts=0))

    def find_for_appointments(self, appointment_ids):
        if not appointment_ids:
            return []
        statement = (select(Notification).where(Notification.appointment_id.in_(list(appointment_ids)))
                     .order_by(Notification.notification_id))
        return list(self.session.execute(statement).scalars().all())

    def find_for_scope(self, clinic_id=None, doctor_id=None, limit=200):
        """Newest notifications of the appointments of one clinic or one doctor, with their appointment."""
        statement = (select(Notification, Appointment)
                     .join(Appointment, Notification.appointment_id == Appointment.appointment_id)
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .join(Doctor, AvailabilitySlot.doctor_id == Doctor.doctor_id))
        if clinic_id is not None:
            statement = statement.where(Doctor.clinic_id == clinic_id)
        if doctor_id is not None:
            statement = statement.where(Doctor.doctor_id == doctor_id)
        statement = statement.order_by(Notification.notification_id.desc()).limit(limit)
        return [tuple(row) for row in self.session.execute(statement).unique().all()]

    # ---------- Phase 5: delivery jobs and the notification inbox ----------
    def find_due(self, now, limit=100):
        """PENDING notifications whose first try or retry time has come."""
        statement = (select(Notification)
                     .where(Notification.status == DeliveryStatus.PENDING,
                            or_(Notification.next_attempt_at.is_(None), Notification.next_attempt_at <= now))
                     .order_by(Notification.notification_id).limit(limit))
        return list(self.session.execute(statement).scalars().all())

    def find_for_recipient(self, user_id, limit=100):
        statement = (select(Notification, Appointment)
                     .join(Appointment, Notification.appointment_id == Appointment.appointment_id)
                     .where(Notification.recipient_user_id == user_id)
                     .order_by(Notification.notification_id.desc()).limit(limit))
        return [tuple(row) for row in self.session.execute(statement).unique().all()]

    def has_type_for_appointment(self, appointment_id, notification_type):
        statement = select(Notification.notification_id).where(
            Notification.appointment_id == appointment_id, Notification.type == notification_type).limit(1)
        return self.session.execute(statement).first() is not None
