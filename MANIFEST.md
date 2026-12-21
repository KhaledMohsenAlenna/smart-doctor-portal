# Khaled Walid — files of my slice (final project: smart-doctor-portal)

Source: `smart-doctor-portal-main` (final version). Ownership comes from the team's own
`docs/Phase4_Traceability.md` and `docs/Phase5_Traceability.md` ("Owner (workload plan)" column).

My use cases: UC-01 Register, UC-02 Verify e-mail, UC-03 Login + lockout, UC-04 Logout,
UC-05 Request password reset, UC-06 Set new password, UC-07 Search doctors.
Plus: Auth / Role / CSRF middleware and rate limiting (429).
Screens: S1 (login, register, forgot/reset password), S2 (doctor search), S7 (verify e-mail).

IMPORTANT: these files import models / DAOs / helpers written by teammates, so they only RUN inside the
full project. Copy the contents of each folder into the repo root (paths are the repo paths).

## 1_owned/  — files that are 100% mine (safe to upload as they are)
| File | What it is |
|---|---|
| src/backend/controllers/auth/auth_controller.py | S1 pages + /api/v1/auth (register, login, logout, me) — UC-01/03/04 |
| src/backend/services/auth_service.py | register_patient, login (lockout, same message), record_logout, session_identity |
| src/backend/middleware/auth.py | session actor, login_required, role_required, CSRF (form token + API header) |
| src/backend/middleware/rate_limit.py | fixed-window rate limiter, 429 + Retry-After |
| src/backend/models/passwords.py | Argon2id hashing, legacy-hash upgrade, dummy hash |
| src/backend/daos/user_dao.py | UserDAO |
| src/backend/daos/auth_token_dao.py | AuthTokenDAO (verify / reset tokens, hash only) |
| src/frontend/views/login.html, register.html, forgot_password.html, reset_password.html | S1 views |
| src/frontend/views/doctor_search.html | S2 view |
| tests/integration/test_auth_api.py | UC-01/03/04 tests |
| tests/integration/test_rate_limiting.py | 429 tests (the assistant-limit test belongs to Khaled Mohsen's area) |
| tests/unit/test_password_hashing.py, tests/unit/test_rate_limit.py | unit tests |

## 2_shared/ — files that CONTAIN my part but also teammates' code (do NOT overwrite main with them blindly)
| File | My part inside it |
|---|---|
| controllers/auth/account_controller.py | verify_email, resend_verification, forgot_password, reset_password, api_verify_email / forgot / reset (profile, notifications, records are Mai's / Ebraheem's) |
| services/account_service.py | _issue_token, _consume_token, send_verification, verify_email, request_password_reset, check_reset_token, reset_password (profile / notifications are Mai's) |
| controllers/patient/booking_controller.py | doctor_search page + api_search_doctors (booking is Mai's) |
| services/booking_service.py | search_filters, search_doctors, doctor_view (booking logic is Mai's) |
| daos/doctor_dao.py | search_discoverable |
| models/account.py | User and AuthToken classes |
| tests/integration/test_phase5_use_cases.py | UC-02 / UC-05 / UC-06 tests (verify e-mail, forgot + reset password) |
| tests/integration/test_pages_auth_and_catalog.py | the register / login / logout page tests (catalog tests are Ebraheem's) |
| tests/integration/test_booking_api.py | test_search_and_free_slots_are_public |
| tests/conftest.py | shared fixtures used by every test |

## Notes for honesty in the discussion
- Login state is a signed Flask cookie session (HttpOnly, SameSite=Lax, 8 h), re-checked against the database on every request.
  The `sessions` table / Session model from the Design Document exists but is not used for login.
- Account lock answers 423 (not 429). 429 is only for rate limiting.
- account_controller.py's header comment numbers the reset use cases UC-06 / UC-07; the traceability tables say UC-05 / UC-06.
