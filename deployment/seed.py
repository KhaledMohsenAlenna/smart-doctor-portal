import argparse
import importlib
import os
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from backend.app import load_config, load_environment
from backend.daos.base_dao import BaseDAO
from backend.daos.database import Database
from backend.models import (
    AccountStatus,
    Actor,
    Appointment,
    AppointmentStatus,
    AvailabilitySlot,
    BookingPolicy,
    Clinic,
    ClinicAdmin,
    Doctor,
    KnowledgeDocument,
    Patient,
    PublicationStatus,
    RecordAccessPolicy,
    RecordReference,
    Role,
    SlotStatus,
    Specialty,
    User,
    WorkingHours,
    utcnow,
)
from backend.models.base import local_to_utc, to_local

CLINICS = (("ClinicCare Downtown", "Africa/Cairo"), ("ClinicCare Nasr City", "Africa/Cairo"))
SPECIALTIES = ("Cardiology", "Dermatology", "Pediatrics")
WORKING_DAYS = (6, 0, 1, 2, 3)
SLOT_TIMES = (time(10, 0), time(10, 30), time(11, 0), time(13, 0), time(13, 30), time(16, 0))
SLOT_MINUTES = 30
SEED_DAYS = 10

ADMIN = ("admin@cliniccare.test", 0)
DOCTORS = (
    ("dr.ahmed@cliniccare.test", "Dr. Ahmed Fathy", 0, 0, "Consultant cardiologist with 12 years of experience."),
    ("dr.sara@cliniccare.test", "Dr. Sara Nabil", 1, 1, "Dermatologist focused on skin allergies and acne care."),
)
PATIENTS = (
    ("mona.hassan@example.test", "Mona Hassan", "+201001234567"),
    ("omar.adel@example.test", "Omar Adel", "+201112223334"),
)

DOCUMENTS = (
    (
        "Cancellation and rescheduling policy",
        PublicationStatus.PUBLISHED,
        """You can cancel an appointment free of charge until 24 hours before its start time. Inside the 24-hour window the appointment can no longer be cancelled online; please call the clinic reception instead.

Each appointment can be rescheduled at most 2 times. Rescheduling cancels the old appointment and books the new time in one step.

If you miss an appointment without cancelling, it is recorded as a no-show. After 3 no-shows the clinic may ask you to confirm future bookings by phone.""",
    ),
    (
        "Clinic hours and location",
        PublicationStatus.PUBLISHED,
        """ClinicCare Downtown is open Sunday to Thursday from 9:00 to 17:00 Cairo time. The clinic is closed on Friday, Saturday and official public holidays.

The clinic is located at 12 Tahrir Street, Downtown Cairo, on the second floor. The nearest metro station is Sadat.

The reception phone number is +20 2 1234 5678 and reception answers calls during opening hours.""",
    ),
    (
        "Booking steps and insurance",
        PublicationStatus.PUBLISHED,
        """To book an appointment, open Find a doctor, choose a clinic and a specialty, pick a doctor, select a free time slot and press Confirm appointment. A patient can hold at most 3 upcoming appointments, and bookings can be made up to 30 days ahead.

Please arrive 10 minutes early and bring your national ID and any previous lab results or reports.

The clinic accepts AXA, Allianz and MetLife health insurance cards. Bring your insurance card to every visit. Patients without insurance pay at reception by cash or card; a consultation costs 600 EGP.""",
    ),
    (
        "Parking and accessibility guide",
        PublicationStatus.DRAFT,
        """Paid parking is available in the public garage next to the clinic building. The clinic entrance has a ramp and the building has an elevator to the second floor.

Wheelchairs are available at reception on request. This guide is still being reviewed by the clinic administration.""",
    ),
    (
        "Ramadan 2026 opening hours",
        "EXPIRED",
        """During Ramadan 2026 the clinic was open Sunday to Thursday from 10:00 to 15:00 and again from 20:00 to 23:00. These hours are no longer valid.""",
    ),
)


def log(message):
    print(f"[seed] {message}")


def get_or_create(database, model, factory, **criteria):
    dao = BaseDAO(database, model)
    entity = dao.find_one_by(**criteria)
    if entity is not None:
        return entity, False
    return dao.save(factory()), True


def create_user(database, email, role, password):
    return get_or_create(
        database,
        User,
        lambda: User(email=email, password_hash=User.hash_password(password), role=role,
                     status=AccountStatus.ACTIVE, failed_logins=0, email_verified_at=utcnow()),
        email=email,
    )


def seed_people(database, password):
    clinics = []
    for name, zone in CLINICS:
        clinic, created = get_or_create(database, Clinic, lambda name=name, zone=zone: Clinic(
            name=name, timezone=zone, is_active=True), name=name)
        get_or_create(database, BookingPolicy, lambda clinic=clinic: BookingPolicy.default_for(clinic.clinic_id),
                      clinic_id=clinic.clinic_id)
        clinics.append(clinic)
        log(f"clinic {name} {'created' if created else 'exists'}")
    specialties = []
    for name in SPECIALTIES:
        specialty, _ = get_or_create(database, Specialty, lambda name=name: Specialty(name=name), name=name)
        specialties.append(specialty)
    log(f"specialties: {', '.join(SPECIALTIES)}")

    admin_user, _ = create_user(database, ADMIN[0], Role.CLINIC_ADMIN, password)
    get_or_create(database, ClinicAdmin, lambda: ClinicAdmin(user_id=admin_user.user_id,
                                                             clinic_id=clinics[ADMIN[1]].clinic_id),
                  user_id=admin_user.user_id)

    doctors = []
    for email, full_name, clinic_index, specialty_index, bio in DOCTORS:
        user, _ = create_user(database, email, Role.DOCTOR, password)
        doctor, _ = get_or_create(
            database,
            Doctor,
            lambda user=user, full_name=full_name, clinic_index=clinic_index, specialty_index=specialty_index,
            bio=bio: Doctor(user_id=user.user_id, clinic_id=clinics[clinic_index].clinic_id,
                            specialty_id=specialties[specialty_index].specialty_id, full_name=full_name, bio=bio,
                            is_active=True),
            user_id=user.user_id,
        )
        doctors.append(doctor)
    patients = []
    for email, full_name, phone in PATIENTS:
        user, _ = create_user(database, email, Role.PATIENT, password)
        patient, _ = get_or_create(database, Patient, lambda user=user, full_name=full_name, phone=phone: Patient(
            user_id=user.user_id, full_name=full_name, phone=phone), user_id=user.user_id)
        patients.append(patient)
    log(f"users: 1 clinic admin, {len(doctors)} doctors, {len(patients)} patients")
    return clinics, doctors, patients, admin_user


def seed_schedule(database, clinics, doctors, patients):
    hours = BaseDAO(database, WorkingHours)
    slots = BaseDAO(database, AvailabilitySlot)
    created = 0
    first_slots = {}
    for doctor in doctors:
        clinic = next(item for item in clinics if item.clinic_id == doctor.clinic_id)
        if not hours.find_all_by(doctor_id=doctor.doctor_id):
            for weekday in WORKING_DAYS:
                hours.save(WorkingHours(doctor_id=doctor.doctor_id, weekday=weekday, start_time=time(9, 0),
                                        end_time=time(17, 0)))
        today = to_local(utcnow(), clinic.timezone).date()
        for offset in range(1, SEED_DAYS + 1):
            day = today + timedelta(days=offset)
            if day.weekday() not in WORKING_DAYS:
                continue
            for slot_time in SLOT_TIMES:
                starts_at = local_to_utc(datetime.combine(day, slot_time), clinic.timezone)
                slot = slots.find_one_by(doctor_id=doctor.doctor_id, starts_at=starts_at)
                if slot is None:
                    slot = slots.save(AvailabilitySlot(doctor_id=doctor.doctor_id, starts_at=starts_at,
                                                       ends_at=starts_at + timedelta(minutes=SLOT_MINUTES),
                                                       status=SlotStatus.OPEN, version=0))
                    created += 1
                first_slots.setdefault(doctor.doctor_id, []).append(slot)
    log(f"availability slots: {created} created")

    appointments = BaseDAO(database, Appointment)
    booked = 0
    for patient, doctor, slot_index in ((patients[0], doctors[0], 0), (patients[1], doctors[1], 2)):
        if appointments.find_one_by(patient_id=patient.patient_id, status=AppointmentStatus.BOOKED):
            continue
        slot = first_slots[doctor.doctor_id][slot_index]
        if not slot.is_open():
            continue
        slot.reserve()
        appointments.save(Appointment(patient_id=patient.patient_id, slot_id=slot.slot_id,
                                      status=AppointmentStatus.BOOKED, reschedule_count=0, created_at=utcnow()))
        booked += 1
    log(f"appointments: {booked} created")

    references = BaseDAO(database, RecordReference)
    if not references.find_one_by(patient_id=patients[0].patient_id):
        references.save(RecordReference(patient_id=patients[0].patient_id, source_system="Lab system",
                                        external_ref="LAB-2026-000123",
                                        access_policy=RecordAccessPolicy.PATIENT_AND_TREATING_DOCTOR.value))


def seed_knowledge(database, config, clinic, admin_user):
    try:
        module = importlib.import_module("backend.services.knowledge_governance_service")
    except ModuleNotFoundError:
        log("knowledge documents skipped: the feature/db-ai-rag slice is not merged yet")
        return
    admin = Actor.of(admin_user.user_id, Role.CLINIC_ADMIN, clinic.clinic_id)
    governance = module.KnowledgeGovernanceService.build(database, config, lambda: "seed-script")
    existing = {document.title for document in governance.list_documents(admin)}
    documents = BaseDAO(database, KnowledgeDocument)
    for title, target, content in DOCUMENTS:
        if title in existing:
            log(f"document '{title}' exists")
            continue
        draft = governance.ingest_document(admin, {"title": title, "content": content})
        if target in (PublicationStatus.PUBLISHED, "EXPIRED"):
            governance.publish_document(admin, draft.document_id)
        if target == "EXPIRED":
            with database.transaction():
                document = documents.find_by_id(draft.document_id)
                document.expires_at = utcnow() - timedelta(days=30)
                documents.update(document)
        label = "PUBLISHED then expired" if target == "EXPIRED" else target.value
        log(f"document '{title}' -> {label}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Idempotent seed for the Doctor Appointment & Patient Portal.")
    parser.add_argument("--config", default=None, help="development | testing | production")
    parser.add_argument("--apply-schema", action="store_true", help="Run deployment/schema.sql before seeding.")
    args = parser.parse_args(argv)
    load_environment()
    config = load_config(args.config)
    database = Database(config["DATABASE_URL"])
    password = os.environ.get("SEED_DEFAULT_PASSWORD", config["SEED_DEFAULT_PASSWORD"])
    try:
        if args.apply_schema:
            database.apply_sql_script((PROJECT_ROOT / "deployment" / "schema.sql").read_text())
            log("schema applied")
        with database.transaction():
            clinics, doctors, patients, admin_user = seed_people(database, password)
            seed_schedule(database, clinics, doctors, patients)
        seed_knowledge(database, config, clinics[0], admin_user)
    finally:
        database.dispose()
    log("done")
    log(f"demo password for every account: {password}")
    for email in [ADMIN[0]] + [item[0] for item in DOCTORS] + [item[0] for item in PATIENTS]:
        log(f"  {email}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
