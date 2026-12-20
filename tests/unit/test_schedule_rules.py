"""Unit tests for schedule rules in the models and ScheduleService (no database)."""
from datetime import date, datetime, time, timedelta

import pytest

from backend.models import Appointment, AppointmentStatus, AvailabilitySlot, SlotStatus, WorkingHours
from backend.models.exceptions import InvalidStateException, ValidationException
from backend.services.schedule_service import compute_slot_times, find_overlap


def hours(weekday, start, end, doctor_id=1):
    return WorkingHours(doctor_id=doctor_id, weekday=weekday, start_time=time(*start), end_time=time(*end))


# ---------- working hours (UC-21) ----------
def test_overlapping_hours_on_same_day_are_detected():
    assert hours(0, (9, 0), (13, 0)).overlaps(hours(0, (12, 0), (15, 0)))


def test_touching_hours_do_not_overlap():
    assert not hours(0, (9, 0), (12, 0)).overlaps(hours(0, (12, 0), (15, 0)))


def test_same_hours_on_different_days_do_not_overlap():
    assert not hours(0, (9, 0), (13, 0)).overlaps(hours(1, (9, 0), (13, 0)))


def test_find_overlap_returns_the_clashing_pair():
    first, second = find_overlap([hours(6, (9, 0), (12, 0)), hours(0, (9, 0), (12, 0)), hours(6, (11, 0), (14, 0))])
    assert (first.weekday, second.weekday) == (6, 6)


def test_end_before_start_is_rejected():
    with pytest.raises(ValidationException):
        hours(0, (14, 0), (9, 0)).validate()


# ---------- slot generation (UC-40) ----------
def test_slots_are_built_in_clinic_time_and_saved_in_utc():
    # 2026-12-07 is a Monday; Cairo is UTC+2 in December.
    slots = compute_slot_times([hours(0, (9, 0), (11, 0))], date(2026, 12, 7), 1, "Africa/Cairo", 30)
    assert len(slots) == 4
    assert slots[0] == (datetime(2026, 12, 7, 7, 0), datetime(2026, 12, 7, 7, 30))


def test_days_without_working_hours_get_no_slots():
    slots = compute_slot_times([hours(0, (9, 0), (10, 0))], date(2026, 12, 5), 7, "Africa/Cairo", 30)
    assert len(slots) == 2 and all(start.date() == date(2026, 12, 7) for start, _ in slots)


def test_partial_slot_at_end_of_shift_is_not_created():
    assert len(compute_slot_times([hours(0, (9, 0), (10, 15))], date(2026, 12, 7), 1, "UTC", 30)) == 2


# ---------- appointment status (UC-20) and slot rules ----------
def appointment_at(start):
    appointment = Appointment(status=AppointmentStatus.BOOKED)
    appointment.slot = AvailabilitySlot(starts_at=start, ends_at=start + timedelta(minutes=30))
    return appointment


def test_doctor_can_complete_started_appointment():
    appointment = appointment_at(datetime(2026, 12, 7, 9, 0))
    appointment.complete(now=datetime(2026, 12, 7, 9, 10))
    assert appointment.status == AppointmentStatus.COMPLETED


def test_appointment_cannot_be_closed_before_it_starts():
    with pytest.raises(InvalidStateException):
        appointment_at(datetime(2026, 12, 7, 9, 0)).mark_no_show(now=datetime(2026, 12, 7, 8, 0))


def test_terminal_status_cannot_change_again():
    appointment = appointment_at(datetime(2026, 12, 7, 9, 0))
    appointment.complete(now=datetime(2026, 12, 7, 10, 0))
    with pytest.raises(InvalidStateException):
        appointment.mark_no_show(now=datetime(2026, 12, 7, 10, 0))


def test_time_off_blocks_only_open_slots():
    open_slot = AvailabilitySlot(status=SlotStatus.OPEN, version=0)
    booked_slot = AvailabilitySlot(status=SlotStatus.BOOKED, version=1)
    assert open_slot.block_if_open() and open_slot.status == SlotStatus.BLOCKED
    assert not booked_slot.block_if_open() and booked_slot.status == SlotStatus.BOOKED
