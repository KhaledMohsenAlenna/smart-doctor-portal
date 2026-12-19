"""AssistantActionsController: the confirmation endpoints behind the assistant's proposal buttons.

Every route is a two-step write (confirm_then_apply): the first POST shows the exact summary (patient, doctor, date,
time) and writes nothing; only the second POST with a signed token for the same user, action and target writes.
The parameters chosen in chat (new slot, specialty, doctor details) travel inside the signed token, so they cannot
be changed between review and write. Roles are checked here (403) and again by the services, which also keep every
record in scope (own appointments, own clinic) and write the audit log.

Doctor slot and reschedule-request proposals use the doctor copilot's routes, and admin deactivation / ticket replies
use the admin copilot's routes: they already follow the same gate.

POST /assistant/actions/book/<slot_id>                       patient
POST /assistant/actions/cancel/<appointment_id>              patient
POST /assistant/actions/reschedule/<appointment_id>          patient   (form: slot_id)
POST /assistant/actions/specialty                            admin     (form: name)
POST /assistant/actions/doctor                               admin     (form: full_name, specialty_id, email)
POST /assistant/actions/doctor/<doctor_id>/specialty         admin     (form: specialty_id)
"""
from flask import Blueprint, current_app, request, url_for

from ..daos.appointment_dao import AppointmentDAO
from ..i18n import current_language
from ..middleware.auth import require_actor, role_required
from ..models import Role, User, utcnow
from ..models.exceptions import ConflictException, NotFoundException, ValidationException
from ..services import arabic_display as ar
from ..services.booking_service import BookingService
from ..services.doctor_directory_service import DoctorDirectoryService
from .phase5_support import confirm_then_apply, register_status_pages
from .responses import database

assistant_actions_bp = Blueprint("assistant_actions", __name__, url_prefix="/assistant/actions")
register_status_pages(assistant_actions_bp)

PASSWORD_FIELD = "temporary_password"


def _dashboard():
    return url_for("chat.dashboard", _anchor="assistant")


def _admin_back():
    return url_for("admin_ops.copilot_page", _anchor="assistant-tools")


def _arabic():
    """The review page speaks the language of the chat (the button sends lang=ar) or of the site."""
    return request.form.get("lang") == "ar" or current_language() == "ar"


def _form_int(name):
    try:
        return int(request.form.get(name, ""))
    except ValueError:
        raise ValidationException(f"'{name}' is missing.")


# ---------- patient ----------
@assistant_actions_bp.post("/book/<int:slot_id>")
@role_required(Role.PATIENT)
def book(slot_id):
    booking, actor = BookingService(database(), current_app.config), require_actor()

    def preview():
        patient = booking.patient_for(actor)
        details = booking.slot_details(slot_id)  # 409 SLOT_UNAVAILABLE when it was taken meanwhile
        doctor, slot = details["doctor"], details["slot"]
        if _arabic():
            return {"title": "حجز ميعاد",
                    "summary": [f"المريض: {ar.person(patient.full_name)}",
                                f"الدكتور: {ar.person(doctor['full_name'])} ({ar.specialty(doctor['specialty'])})",
                                f"العيادة: {ar.clinic(doctor['clinic'])}", f"اليوم: {ar.day(slot['date'])} ({slot['date']})",
                                f"الساعة: {ar.clock(slot['time'])} ({doctor['timezone']})"],
                    "warnings": ["الميعاد مش هيتحجز غير لما تأكّد. وتقدر تلغيه بعدين في المدة المسموحة للإلغاء."]}
        return {"title": "Book an appointment",
                "summary": [f"Patient: {patient.full_name}", f"Doctor: {doctor['full_name']} ({doctor['specialty']})",
                            f"Clinic: {doctor['clinic']}", f"Date: {slot['date']}",
                            f"Time: {slot['time']} ({doctor['timezone']})"],
                "warnings": ["The time is reserved only when you confirm. You can cancel it later inside the clinic's "
                             "cancellation window."]}

    return confirm_then_apply("assistant.book", slot_id, preview=preview,
                              apply=lambda payload: booking.book(actor, slot_id),
                              submit_url=url_for("assistant_actions.book", slot_id=slot_id), back_url=_dashboard(),
                              success="Appointment booked.")


def _appointment_summary(view, patient_name):
    if _arabic():
        return [f"المريض: {ar.person(patient_name)}",
                f"الدكتور: {ar.person(view['doctor'])} ({ar.specialty(view['specialty'])})",
                f"العيادة: {ar.clinic(view['clinic'])}", f"اليوم: {ar.day(view['date'])} ({view['date']})",
                f"الساعة: {ar.clock(view['time'])} ({view['timezone']})"]
    return [f"Patient: {patient_name}", f"Doctor: {view['doctor']} ({view['specialty']})",
            f"Clinic: {view['clinic']}", f"Date: {view['date']}", f"Time: {view['time']} ({view['timezone']})"]


@assistant_actions_bp.post("/cancel/<int:appointment_id>")
@role_required(Role.PATIENT)
def cancel(appointment_id):
    booking, actor = BookingService(database(), current_app.config), require_actor()

    def preview():
        patient = booking.patient_for(actor)
        view = booking.get_appointment(actor, appointment_id)  # 404 for another patient's appointment
        if not view["can_cancel"]:
            raise ConflictException(f"This appointment can no longer be cancelled online (less than "
                                    f"{view['cancel_window_hours']} hours before, or not booked).")
        if _arabic():
            return {"title": "إلغاء ميعاد", "summary": _appointment_summary(view, patient.full_name),
                    "warnings": ["الميعاد هيبقى متاح لمرضى تانيين، ومش هينفع ترجّعه."]}
        return {"title": "Cancel an appointment", "summary": _appointment_summary(view, patient.full_name),
                "warnings": ["The time is released for other patients. This cannot be undone."]}

    return confirm_then_apply("assistant.cancel", appointment_id, preview=preview,
                              apply=lambda payload: booking.cancel(actor, appointment_id, "Cancelled in the assistant"),
                              submit_url=url_for("assistant_actions.cancel", appointment_id=appointment_id),
                              back_url=_dashboard(), success="Appointment cancelled.")


@assistant_actions_bp.post("/reschedule/<int:appointment_id>")
@role_required(Role.PATIENT)
def reschedule(appointment_id):
    booking, actor = BookingService(database(), current_app.config), require_actor()
    token_step = bool(request.form.get("confirm_token"))
    slot_id = None if token_step else _form_int("slot_id")

    def preview():
        patient = booking.patient_for(actor)
        view = booking.get_appointment(actor, appointment_id)
        if not view["can_reschedule"]:
            raise ConflictException("This appointment can no longer be rescheduled online.")
        new = booking.slot_details(slot_id)
        if new["doctor"]["doctor_id"] != view["doctor_id"]:
            raise ValidationException("A reschedule keeps the same doctor. Book a new appointment instead.")
        if _arabic():
            return {"title": "تأجيل ميعاد",
                    "summary": _appointment_summary(view, patient.full_name)[:3]
                    + [f"من: {ar.when(view['date'], view['time'])}",
                       f"إلى: {ar.when(new['slot']['date'], new['slot']['time'])} ({new['doctor']['timezone']})"],
                    "warnings": ["الميعاد القديم هيتلغي والجديد هيتحجز مع بعض لما تأكّد."]}
        return {"title": "Reschedule an appointment",
                "summary": _appointment_summary(view, patient.full_name)[:3]
                + [f"From: {view['date']} {view['time']}", f"To: {new['slot']['date']} {new['slot']['time']} "
                                                           f"({new['doctor']['timezone']})"],
                "warnings": ["The old time is released and the new one reserved together when you confirm."]}

    return confirm_then_apply("assistant.reschedule", appointment_id, preview=preview,
                              apply=lambda payload: booking.reschedule(actor, appointment_id, payload.get("slot_id")),
                              submit_url=url_for("assistant_actions.reschedule", appointment_id=appointment_id),
                              back_url=_dashboard(), success="Appointment rescheduled.", payload={"slot_id": slot_id})


# ---------- admin ----------
@assistant_actions_bp.post("/specialty")
@role_required(Role.CLINIC_ADMIN)
def add_specialty():
    directory, actor = DoctorDirectoryService(database()), require_actor()
    name = None if request.form.get("confirm_token") else " ".join((request.form.get("name") or "").split())[:80]

    def preview():
        directory.admin_profile(actor)
        if not name:
            raise ValidationException("Name the specialty.")
        if any(item.name.lower() == name.lower() for item in directory.list_specialties()):
            raise ConflictException(f"Specialty '{name}' already exists.")
        return {"title": "Add a specialty", "summary": [f"New specialty: {name}"],
                "warnings": ["Specialties are shared by all clinics of the portal."]}

    return confirm_then_apply("assistant.specialty.add", "new", preview=preview,
                              apply=lambda payload: directory.save_specialty(actor, {"name": payload.get("name")}),
                              submit_url=url_for("assistant_actions.add_specialty"), back_url=_admin_back(),
                              success="Specialty added.", payload={"name": name})


@assistant_actions_bp.post("/doctor")
@role_required(Role.CLINIC_ADMIN)
def add_doctor():
    directory, actor = DoctorDirectoryService(database()), require_actor()
    step_two = bool(request.form.get("confirm_token"))
    fields = {} if step_two else {
        "full_name": " ".join((request.form.get("full_name") or "").split())[:120],
        "specialty_id": _form_int("specialty_id"),
        "email": User.normalize_email(request.form.get("email"))[:255]}

    def preview():
        profile = directory.admin_profile(actor)
        specialty = next((item for item in directory.list_specialties()
                          if item.specialty_id == fields["specialty_id"]), None)
        if not fields["full_name"] or specialty is None or "@" not in fields["email"]:
            raise ValidationException("A doctor needs a full name, an existing specialty and an e-mail.")
        return {"title": "Add a doctor",
                "summary": [f"Doctor: {fields['full_name']}", f"Specialty: {specialty.name}",
                            f"Sign-in e-mail: {fields['email']}", f"Clinic: #{profile.clinic_id} (yours)"],
                "warnings": ["A doctor account is created with the temporary password you type below. "
                             "The doctor should change it after the first sign-in."]}

    def apply(payload):
        return directory.save_doctor(actor, {**payload, "password": request.form.get(PASSWORD_FIELD) or ""})

    return confirm_then_apply("assistant.doctor.add", "new", preview=preview, apply=apply,
                              submit_url=url_for("assistant_actions.add_doctor"), back_url=_admin_back(),
                              success="Doctor added.", payload=fields, password_field=PASSWORD_FIELD)


@assistant_actions_bp.post("/doctor/<int:doctor_id>/specialty")
@role_required(Role.CLINIC_ADMIN)
def change_doctor_specialty(doctor_id):
    directory, actor = DoctorDirectoryService(database()), require_actor()
    specialty_id = None if request.form.get("confirm_token") else _form_int("specialty_id")

    def own_doctor():
        doctor = next((item for item in directory.list_doctors(actor) if item.doctor_id == doctor_id), None)
        if doctor is None:
            raise NotFoundException("Doctor not found.")  # other clinics look the same as missing
        return doctor

    def preview():
        doctor = own_doctor()
        specialty = next((item for item in directory.list_specialties() if item.specialty_id == specialty_id), None)
        if specialty is None:
            raise ValidationException("The selected specialty does not exist.")
        future = len(AppointmentDAO(database()).find_booked_for_doctor_after(doctor_id, utcnow()))
        warnings = ["Patients will find the doctor under the new specialty."]
        if future:
            warnings.insert(0, f"{future} upcoming booked appointment(s) keep their time; tell those patients.")
        return {"title": "Change a doctor's specialty",
                "summary": [f"Doctor: {doctor.full_name}", f"From: {doctor.specialty.name}", f"To: {specialty.name}"],
                "warnings": warnings}

    def apply(payload):
        doctor = own_doctor()
        return directory.save_doctor(actor, {"full_name": doctor.full_name, "specialty_id": payload.get("specialty_id"),
                                             "bio": doctor.bio}, doctor_id)

    return confirm_then_apply("assistant.doctor.specialty", doctor_id, preview=preview, apply=apply,
                              submit_url=url_for("assistant_actions.change_doctor_specialty", doctor_id=doctor_id),
                              back_url=_admin_back(), success="Doctor updated.",
                              payload={"specialty_id": specialty_id})
