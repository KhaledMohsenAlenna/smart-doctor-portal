# Phase 4 – Traceability of implemented features

Replace every `FR-0__` with the exact number from our SRS and write each owner's name.
Phase 4 needs at least 10 functional requirements; 17 use cases below are implemented and tested.

| Use case | FR (SRS) | Feature | Owner | Controller → Service | Screen | Tests |
|---|---|---|---|---|---|---|
| UC-01 | FR-0__ | Patient registration (unique email, password rules) | | AuthController → AuthService.register_patient | S1 `/register` | test_auth_api |
| UC-03 | FR-0__ | Login, lock after 5 wrong passwords for 15 min | | AuthController → AuthService.login | S1 `/login` | test_auth_api |
| UC-04 | FR-0__ | Logout | | AuthController → AuthService.record_logout | all | test_auth_api |
| UC-07 | FR-0__ | Search doctors by clinic, specialty, name | | BookingController → BookingService.search_doctors | S2 `/doctors` | test_booking_api |
| UC-09 | FR-0__ | Free slots of a doctor inside the booking horizon | | BookingController → BookingService.available_slots | S2 `/doctors/<id>` | test_booking_api |
| UC-10 | FR-0__ | Book a slot (row lock, max active appointments, notification queued) | | BookingController → BookingService.book | S3 `/book/<slot>` | test_booking_api |
| UC-11 | FR-0__ | My appointments, upcoming and past | | BookingController → BookingService.my_appointments | S4 `/appointments` | test_booking_api |
| UC-12 | FR-0__ | Cancel outside the 24 h window, slot released | | BookingController → BookingService.cancel | S4 | test_booking_api |
| UC-13 | FR-0__ | Reschedule in one transaction, max 2 times, same doctor | | BookingController → BookingService.reschedule | S3 | test_booking_api |
| UC-17 | FR-0__ | Patient assistant answers only from published documents, cites sources, refuses medical advice and emergencies | | ChatController → AssistantService.ask | S4 `/dashboard` | test_assistant_api, test_assistant_rules |
| UC-18 | FR-0__ | Hand the conversation to clinic staff | | ChatController → AssistantService.request_handoff | S4 | test_assistant_api |
| UC-31 | FR-0__ | Knowledge drafts: add, edit, delete, chunk + embed | | KnowledgeAdminController → KnowledgeGovernanceService | S6 `/admin/knowledge` | test_assistant_api |
| UC-32 | FR-0__ | Publish / unpublish; expired documents never used | | KnowledgeAdminController → KnowledgeGovernanceService.publish_document | S6 | test_assistant_api |
| UC-19 | FR-0__ | Doctor day schedule | Ebraheem | ScheduleController → ScheduleService.day_schedule | S5 | test_schedule_api |
| UC-20 | FR-0__ | Mark appointment Completed / No-show (own, after start) | Ebraheem | ScheduleController → ScheduleService.update_status | S5 | test_schedule_api |
| UC-21 | FR-0__ | Weekly working hours with overlap check | Ebraheem | ScheduleController → ScheduleService.set_working_hours | S5 | test_schedule_api |
| UC-40 | FR-0__ | Generate slots in clinic time zone, stored in UTC, no duplicates | Ebraheem | ScheduleController → ScheduleService.generate_slots | S5 | test_schedule_api, test_schedule_rules |
| UC-25 | FR-0__ | Manage clinics (own clinic only, time-zone check) | Ebraheem | AdminCatalogController → DoctorDirectoryService.save_clinic | S6 `/admin/clinics` | test_catalog_api |
| UC-26 | FR-0__ | Manage doctors (login + profile, activate / deactivate) | Ebraheem | AdminCatalogController → DoctorDirectoryService.save_doctor | S6 | test_catalog_api |
| UC-27 | FR-0__ | Manage specialties (unique names) | Ebraheem | AdminCatalogController → DoctorDirectoryService.save_specialty | S6 | test_catalog_api |

## Planned for Phase 5

| Use case | Feature |
|---|---|
| UC-22 | Doctor time off (OPEN → BLOCKED, BOOKED kept, SCHEDULE_CHANGED notification) |
| UC-40 | SlotGenerationJob (automatic daily run) |
| UC-28, 29 | Users and roles, booking policy screens |
| UC-30, 33 | Schedule exceptions, reports |
| UC-35 | Admin copilot |
| — | Notification sender job (e-mail / SMS) for the queued notifications |

## Decisions made during implementation

- Every change is written to `audit_events` (append-only) with the request id.
- Another user's appointment or document answers 404, so ids of other users are not revealed; a doctor changing another doctor's appointment gets 403.
- Login gives the same message for an unknown email and a wrong password.
- Booking locks the slot row (`SELECT ... FOR UPDATE`); the partial unique index `uq_appointments_active_slot` is the last guard against double booking.
- Clinic rules come from `booking_policies` (defaults: cancel window 24 h, 2 reschedules, 3 active appointments, 30 days ahead).
- Slot length is the configuration value `SLOT_MINUTES` (default 30); the data dictionary has no column for it.
- Weekday numbering: 0 = Monday … 6 = Sunday (Python convention).
- The assistant retrieves chunks by cosine similarity of 384-dimension embeddings (pgvector column). The default embedder is a dependency-free hashing model; Gemini is optional and only rewrites the retrieved text.
- The stack is PostgreSQL 16 + pgvector instead of MySQL 8 from the Design Document (Section 3.3), because the assistant stores embeddings in the same database. SQLite is supported for local runs and tests.
- Notifications are queued as PENDING rows; sending them is Phase 5.
