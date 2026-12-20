# Phase 5 – Traceability of the features added after Phase 4

The Phase 4 table ([Phase4_Traceability.md](Phase4_Traceability.md)) still holds. The rows below cover every other
use case of the Design Document (UC numbers as in its use case table). Together the two tables cover all 41 use
cases of the SRS.

**FR column.** The Design Document groups the SRS requirements (Appendix I, Traceability):
FR-001 – FR-008 identity, profile, directory and discovery; FR-009 – FR-020 availability and appointment lifecycle;
FR-021 – FR-036 doctor / admin workflows, records, notifications and operations; FR-037 – FR-052 patient RAG, admin
copilot and knowledge governance. Each use case is listed under its group.

**Owner.** The member responsible in the team workload plan (screens S1 – S13).

| Use case | FR group (SRS) | Feature | Owner (workload plan) | Controller → Service | Screen | Tests |
|---|---|---|---|---|---|---|
| UC-02 | FR-001 – FR-008 | Verify e-mail with a one-time link (48 h), resend | Khaled Walid | auth/AccountController → AccountService.send_verification / verify_email | S7 `/verify-email/<token>` | test_phase5_use_cases |
| UC-05 | FR-001 – FR-008 | Request a password reset (same reply for unknown e-mails, link valid 60 min) | Khaled Walid | auth/AccountController → AccountService.request_password_reset | S1 `/forgot-password` | test_phase5_use_cases, test_rate_limiting |
| UC-06 | FR-001 – FR-008 | Set a new password with the reset link (unlocks the account, link used once) | Khaled Walid | auth/AccountController → AccountService.reset_password | S1 `/reset-password/<token>` | test_phase5_use_cases |
| UC-08 | FR-001 – FR-008 | Doctor public profile (bio, specialty, clinic; booking hidden for inactive doctors) | Mai Ayman | doctor/AvailabilityController → BookingService.doctor_profile | S8 `/api/v1/doctors/<id>/profile` | test_phase5_use_cases |
| UC-14 | FR-021 – FR-036 | Notification inbox of the signed-in user | Mai Ayman | auth/AccountController → AccountService.notifications | S4 `/my/notifications` | test_phase5_use_cases |
| UC-15 | FR-001 – FR-008 | View and edit profile, change password | Mai Ayman | auth/AccountController → AccountService.update_profile / change_password | S9 `/profile` | test_phase5_use_cases, test_password_hashing |
| UC-16 | FR-021 – FR-036 | Patient sees own visible record references | Mai Ayman | auth/AccountController → RecordService.records_for | S4 `/records` | test_phase5_use_cases |
| UC-22 | FR-021 – FR-036 | Doctor time off: OPEN slots blocked, booked ones reported to admins (SCHEDULE_CHANGED) | Ebraheem Elkasaby | doctor/AvailabilityController → AvailabilityService.add_time_off | S5 `/doctor/time-off` | test_phase5_use_cases |
| UC-23 | FR-021 – FR-036 | Treating doctor views record references of their patients | Ebraheem Elkasaby | auth/AccountController → RecordService.records_for | S5 `/records` | test_phase5_use_cases |
| UC-24 | FR-001 – FR-008 | Doctor edits own bio | Mai Ayman | auth/AccountController → AccountService.update_profile | S9 `/profile` | test_phase5_use_cases |
| UC-28 | FR-021 – FR-036 | Users of the clinic: activate / deactivate / unlock, promote to DOCTOR with specialty and clinic (never yourself) | Ebraheem Elkasaby | admin/ClinicManagementController → ClinicManagementService | S10 `/admin/users` | test_phase5_use_cases |
| UC-29 | FR-021 – FR-036 | Booking policy with limits per field | Ebraheem Elkasaby | admin/ClinicManagementController → ClinicManagementService.save_policy | S11 `/admin/policy` | test_phase5_use_cases |
| UC-30 | FR-021 – FR-036 | Schedule exceptions: booked appointments inside time off → cancel (patient notified) or keep | Ebraheem Elkasaby | admin/ClinicManagementController → AvailabilityService.resolve_exception | S6 `/admin/exceptions` | test_phase5_use_cases |
| UC-33 | FR-021 – FR-036 | Reports (appointments by status / doctor, no-show rate), CSV export | Ebraheem Elkasaby | admin/ClinicManagementController → ClinicManagementService.report | S6 `/admin/reports` | test_phase5_use_cases |
| UC-34 | FR-021 – FR-036 | Audit log, append-only, scoped to the admin's clinic | Khaled Mohsen | operations/OpsController → OpsViewsService.audit_log | S12 `/ops/audit-log` | test_phase5_views |
| UC-35 | FR-037 – FR-052 | Admin copilot: drafts a reply or change, applied only after the admin approves | Khaled Mohsen | admin/AdminOpsController → copilot service | S6 `/admin/copilot` | test_phase5_views, test_hybrid_assistant |
| UC-36 | FR-037 – FR-052 | Support staff reply to a handoff ticket (row lock, 409 on a parallel reply) | Khaled Mohsen | operations/SupportController → support service | S13 support queue | test_support_contact, test_assistant_api |
| UC-37 | FR-021 – FR-036 | Notification dispatch job with retry back-off, FAILED after max attempts; EMAIL and SMS channels | Mai Ayman | jobs.NotificationDispatchJob (CLI `flask jobs run dispatch`) | S6 `/admin/reports` → Run jobs | test_phase5_use_cases, test_messaging_strategy |
| UC-38 | FR-021 – FR-036 | 24 h appointment reminders (idempotent) | Mai Ayman | jobs.ReminderJob | — | test_phase5_use_cases |
| UC-39 | FR-037 – FR-052 | Knowledge document expiry recorded once in the audit log | Khaled Mohsen | jobs.DocumentExpiryJob | — | test_phase5_use_cases |
| UC-40 | FR-021 – FR-036 | Automatic slot generation over the booking horizon (skips time off) | Ebraheem Elkasaby | jobs.SlotGenerationJob | — | test_phase5_use_cases, test_schedule_rules |
| UC-41 | FR-037 – FR-052 | Chat retention (keeps sessions with an open staff ticket) | Khaled Mohsen | jobs.ChatRetentionJob | — | test_phase5_use_cases |

## Features beyond the Design Document (the 5 new FRs of SRS v2.0, bonus)

| New FR | Feature | Where | Tests |
|---|---|---|---|
| FR-053 | Voice question to the assistant (speech to text) | patient/voice_controller.py | test_voice_and_ui, test_speech_client |
| FR-054 | Spoken answers and voice-only mode | patient/voice_controller.py | test_voice_and_ui, test_hybrid_assistant |
| FR-055 | Bilingual (Arabic / English) interface and answers | services/query_understanding.py, i18n | test_hybrid_assistant, test_query_understanding |
| FR-056 | Doctor AI copilot | doctor/doctor_copilot_controller.py | test_phase5_views, test_voice_and_ui |
| FR-057 | Contact the clinic admin from every role | operations/support_controller.py | test_support_contact |

## Non-functional requirements (NFR-001 – NFR-019) that the tests check

- Security: passwords stored as Argon2id hashes (`models/passwords.py`); rate limits with 429 on sign-in,
  password reset and the assistant (`middleware/rate_limit.py`); CSRF on every form and JSON write; role checks
  (403 / 404 without revealing other users' ids); account lock after 5 wrong passwords; hashed one-time tokens;
  production refuses to start without `SECRET_KEY` and `DATABASE_URL`.
- Reliability: notification retries with back-off, idempotent jobs, AI provider circuit breaker with fallback to
  extractive answers.
- Integrity: row lock on booking and rescheduling, partial unique index against double booking.
- Maintainability: layered MVC enforced by `tests/unit/test_architecture.py`; coverage ≥ 80% enforced in CI.
- Portability: one Docker image, SQLite or PostgreSQL by `DATABASE_URL`.
