# Phase 5 – Traceability of the features added after Phase 4

The Phase 4 table ([Phase4_Traceability.md](Phase4_Traceability.md)) still holds. The rows below cover the
remaining use cases of the Design Document. Fill the `FR (SRS)` column with the numbers of our SRS and the owner
of each row (the member whose branch / pull request delivers it).

| Use case | FR (SRS) | Feature | Owner | Controller → Service | Screen | Tests |
|---|---|---|---|---|---|---|
| UC-02 | FR-0__ | Verify e-mail with a one-time link (48 h), resend | | auth/AccountController → AccountService.send_verification / verify_email | `/verify-email/<token>` | test_phase5_use_cases |
| UC-06 | FR-0__ | Request a password reset (same reply for unknown e-mails, link valid 60 min) | | auth/AccountController → AccountService.request_password_reset | `/forgot-password` | test_phase5_use_cases |
| UC-07 | FR-0__ | Choose a new password with the reset link (unlocks the account, link used once) | | auth/AccountController → AccountService.reset_password | `/reset-password/<token>` | test_phase5_use_cases |
| UC-10 | FR-0__ | Doctor public profile (bio, specialty, clinic) | | doctor/AvailabilityController → BookingService.doctor_profile | `/api/v1/doctors/<id>/profile` | test_phase5_use_cases |
| UC-16 | FR-0__ | Notification inbox of the signed-in user | | auth/AccountController → AccountService.notifications | `/my/notifications` | test_phase5_use_cases |
| UC-17 | FR-0__ | Profile view / edit, change password; patient sees own visible record references | | auth/AccountController → AccountService, RecordService | `/profile`, `/records` | test_phase5_use_cases |
| UC-22 | FR-0__ | Doctor time off: OPEN slots blocked, booked ones reported to admins (SCHEDULE_CHANGED) | | doctor/AvailabilityController → AvailabilityService.add_time_off | `/doctor/time-off` | test_phase5_use_cases |
| UC-23 | FR-0__ | Treating doctor views record references of their patients | | auth/AccountController → RecordService.records_for | `/records` | test_phase5_use_cases |
| UC-24 | FR-0__ | Doctor edits own bio | | auth/AccountController → AccountService.update_profile | `/profile` | test_phase5_use_cases |
| UC-28 | FR-0__ | Users of the clinic: activate / deactivate / unlock (never yourself) | | admin/ClinicManagementController → ClinicManagementService | `/admin/users` | test_phase5_use_cases |
| UC-29 | FR-0__ | Booking policy with limits per field | | admin/ClinicManagementController → ClinicManagementService.save_policy | `/admin/policy` | test_phase5_use_cases |
| UC-30 | FR-0__ | Schedule exceptions: booked appointments inside time off → cancel (patient notified) or keep | | admin/ClinicManagementController → AvailabilityService.resolve_exception | `/admin/exceptions` | test_phase5_use_cases |
| UC-33 | FR-0__ | Reports (appointments by status / doctor, no-show rate), CSV export | | admin/ClinicManagementController → ClinicManagementService.report | `/admin/reports` | test_phase5_use_cases |
| UC-37 | FR-0__ | Notification dispatch job with retry back-off, FAILED after max attempts | | jobs.NotificationDispatchJob (CLI `flask jobs run dispatch`) | `/admin/reports` → Run jobs | test_phase5_use_cases |
| UC-38 | FR-0__ | 24 h appointment reminders (idempotent) | | jobs.ReminderJob | — | test_phase5_use_cases |
| UC-39 | FR-0__ | Knowledge document expiry recorded once in the audit log | | jobs.DocumentExpiryJob | — | test_phase5_use_cases |
| UC-40 | FR-0__ | Automatic slot generation over the booking horizon (skips time off) | | jobs.SlotGenerationJob | — | test_phase5_use_cases, test_schedule_rules |
| UC-41 | FR-0__ | Chat retention (keeps sessions with an open staff ticket) | | jobs.ChatRetentionJob | — | test_phase5_use_cases |

## Features beyond the Design Document (candidates for the 5 new FRs of SRS v2)

| Feature | Where | Tests |
|---|---|---|
| Voice input / spoken answers for the assistant (STT / TTS) | patient/voice_controller.py | test_voice_and_ui |
| Doctor AI copilot (day summary from the doctor's own appointments) | doctor/doctor_copilot_controller.py | test_hybrid_assistant, test_phase5_views |
| Admin operations console: audit log, notification queue, system errors | operations/ops_controller.py | test_phase5_views |
| Contact-admin support tickets for every role | operations/support_controller.py | test_support_contact |
| Bilingual (Arabic / English) assistant with typo-tolerant query understanding | services/query_understanding.py | test_query_understanding |


## Non-functional checks that the tests cover

- Security: CSRF on every form and JSON write, role checks (403 / 404 without revealing other users' ids),
  account lock after 5 wrong passwords, hashed one-time tokens, production refuses to start without `SECRET_KEY`.
- Reliability: notification retries with back-off, idempotent jobs, AI provider circuit breaker with fallback to
  extractive answers.
- Maintainability: layered MVC enforced by `tests/unit/test_architecture.py`; coverage ≥ 80% enforced in CI.
- Portability: one Docker image, SQLite or PostgreSQL by `DATABASE_URL`.
