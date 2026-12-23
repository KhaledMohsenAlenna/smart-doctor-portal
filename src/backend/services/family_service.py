"""FamilyService: the family members (dependents) a patient books for: a child, a parent, a spouse.

Dependents have no account. The guardian books, moves and cancels their appointments from their own account, and
notifications go to the guardian. Removing a dependent keeps their past appointments (soft delete).
"""
from datetime import date

from sqlalchemy import select

from ..models import Appointment, AppointmentStatus, Dependent, Relationship, utcnow
from ..models.exceptions import ConflictException, NotFoundException, ValidationException
from .audit_service import AuditService
from .validation import parse_iso_date, required_text

MAX_DEPENDENTS = 10
RELATIONSHIP_LABELS = {Relationship.CHILD: "Child", Relationship.PARENT: "Parent", Relationship.SPOUSE: "Spouse",
                       Relationship.OTHER: "Other"}


class FamilyService:
    def __init__(self, database):
        self._database = database
        self._audit = AuditService(database)

    @property
    def _session(self):
        return self._database.session

    def _active(self, patient):
        return self._session.execute(
            select(Dependent).where(Dependent.guardian_patient_id == patient.patient_id, Dependent.is_active.is_(True))
            .order_by(Dependent.dependent_id)).scalars().all()

    @staticmethod
    def view(dependent):
        return {"dependent_id": dependent.dependent_id, "full_name": dependent.full_name,
                "relationship": dependent.relationship.value,
                "relationship_label": RELATIONSHIP_LABELS[dependent.relationship],
                "date_of_birth": dependent.date_of_birth.isoformat() if dependent.date_of_birth else None}

    def dependents(self, patient):
        return [self.view(item) for item in self._active(patient)]

    def add(self, actor, patient, data, now=None):
        name = required_text(data, "full_name", 120)
        try:
            relationship = Relationship((data.get("relationship") or "").upper())
        except ValueError:
            raise ValidationException("Choose how this person is related to you.")
        born = None
        if data.get("date_of_birth"):
            born = parse_iso_date(data.get("date_of_birth"))
            if born > date.today() or born.year < 1900:
                raise ValidationException("Enter a real date of birth.")
        with self._database.transaction():
            current = self._active(patient)
            if len(current) >= MAX_DEPENDENTS:
                raise ConflictException(f"You can add at most {MAX_DEPENDENTS} family members.")
            if any(item.full_name.casefold() == name.casefold() for item in current):
                raise ConflictException("This family member is already on your list.")
            dependent = Dependent(guardian_patient_id=patient.patient_id, full_name=name, relationship=relationship,
                                  date_of_birth=born, is_active=True, created_at=now or utcnow())
            self._session.add(dependent)
            self._session.flush()
            self._audit.record(actor.user_id, "DEPENDENT_ADDED", "dependent", dependent.dependent_id)
        return self.view(dependent)

    def remove(self, actor, patient, dependent_id, now=None):
        now = now or utcnow()
        with self._database.transaction():
            dependent = self._session.get(Dependent, dependent_id)
            if dependent is None or not dependent.is_active or dependent.guardian_patient_id != patient.patient_id:
                raise NotFoundException("Family member not found.")
            upcoming = self._session.execute(
                select(Appointment).where(Appointment.dependent_id == dependent.dependent_id,
                                          Appointment.status == AppointmentStatus.BOOKED)).unique().scalars().all()
            if any(item.slot.starts_at > now for item in upcoming):
                raise ConflictException(f"{dependent.full_name} has upcoming appointments. Cancel them first.")
            dependent.is_active = False
            self._audit.record(actor.user_id, "DEPENDENT_REMOVED", "dependent", dependent.dependent_id)
        return dependent
