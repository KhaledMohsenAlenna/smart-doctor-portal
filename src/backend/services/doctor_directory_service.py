"""DoctorDirectoryService (search part, UC-07). Other methods (profile, admin
catalog) are added by their owners in the same class/file later."""
from datetime import date, datetime, time, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from src.backend.daos.clinic_dao import ClinicDAO
from src.backend.daos.doctor_dao import DoctorDAO
from src.backend.daos.specialty_dao import SpecialtyDAO
from src.backend.exceptions import ValidationException

MAX_PAGE_SIZE = 50


def _iso_utc(dt):
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else None


class DoctorDirectoryService:
    def __init__(self, doctors=None, clinics=None, specialties=None):
        self.doctors = doctors or DoctorDAO()
        self.clinics = clinics or ClinicDAO()
        self.specialties = specialties or SpecialtyDAO()

    @staticmethod
    def _int(value, field, minimum=1, maximum=None, default=None):
        if value in (None, ""):
            return default
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValidationException(f"{field} must be a number.")
        if n < minimum or (maximum is not None and n > maximum):
            raise ValidationException(f"{field} is out of range.")
        return n

    @staticmethod
    def _day_window_utc(day: date, tz_name: str):
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
        start = datetime.combine(day, time.min, tzinfo=tz)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
        to_utc = lambda d: d.astimezone(timezone.utc).replace(tzinfo=None)
        return to_utc(start), to_utc(end)

    def search_doctors(self, criteria: dict, now=None) -> dict:
        now = now or datetime.utcnow()
        specialty_id = self._int(criteria.get("specialty_id"), "specialty_id")
        clinic_id = self._int(criteria.get("clinic_id"), "clinic_id")
        page = self._int(criteria.get("page"), "page", default=1)
        page_size = self._int(criteria.get("page_size"), "page_size",
                              maximum=MAX_PAGE_SIZE, default=10)
        name = (criteria.get("q") or "").strip()
        if len(name) > 100:
            raise ValidationException("Search text is too long.")

        date_windows = None
        raw_date = (criteria.get("date") or "").strip()
        if raw_date:
            try:
                day = date.fromisoformat(raw_date)
            except ValueError:
                raise ValidationException("date must be YYYY-MM-DD.")
            date_windows = {c.clinic_id: self._day_window_utc(day, c.timezone)
                            for c in self.clinics.list_active()
                            if clinic_id is None or c.clinic_id == clinic_id}

        rows, total = self.doctors.search(
            specialty_id=specialty_id, clinic_id=clinic_id, name=name or None,
            now=now, date_windows=date_windows, page=page, page_size=page_size)

        items = [{
            "doctor_id": d.doctor_id,
            "full_name": d.full_name,
            "bio": d.bio,
            "specialty": {"id": s.specialty_id, "name": s.name},
            "clinic": {"id": c.clinic_id, "name": c.name, "timezone": c.timezone},
            "next_slot_utc": _iso_utc(next_start),
        } for d, s, c, next_start in rows]

        return {"items": items, "page": page, "page_size": page_size, "total": total}

    def get_search_filters(self) -> dict:
        return {
            "specialties": [{"id": s.specialty_id, "name": s.name}
                            for s in self.specialties.list_all()],
            "clinics": [{"id": c.clinic_id, "name": c.name}
                        for c in self.clinics.list_active()],
        }
