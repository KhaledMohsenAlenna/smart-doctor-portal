# Traceability — Khaled Walid (from the team's Phase 4 / Phase 5 tables)

| UC | FR group | Feature | Controller -> Service | Screen | Tests | Phase |
|---|---|---|---|---|---|---|
| UC-01 | FR-001 - FR-008 | Patient registration (unique e-mail, password rules) | AuthController -> AuthService.register_patient | S1 /register | test_auth_api | 4 |
| UC-03 | FR-001 - FR-008 | Login, lock after 5 wrong passwords for 15 min | AuthController -> AuthService.login | S1 /login | test_auth_api | 4 |
| UC-04 | FR-001 - FR-008 | Logout | AuthController -> AuthService.record_logout | all | test_auth_api | 4 |
| UC-07 | FR-001 - FR-008 | Search doctors by clinic, specialty, name | BookingController -> BookingService.search_doctors | S2 /doctors | test_booking_api | 4 |
| UC-02 | FR-001 - FR-008 | Verify e-mail with a one-time link (48 h), resend | AccountController -> AccountService.send_verification / verify_email | S7 /verify-email/<token> | test_phase5_use_cases | 5 |
| UC-05 | FR-001 - FR-008 | Request a password reset (same reply for unknown e-mails, 60 min) | AccountController -> AccountService.request_password_reset | S1 /forgot-password | test_phase5_use_cases, test_rate_limiting | 5 |
| UC-06 | FR-001 - FR-008 | Set a new password with the reset link (unlocks the account, single use) | AccountController -> AccountService.reset_password | S1 /reset-password/<token> | test_phase5_use_cases | 5 |
| NFR | — | Rate limits (429), CSRF, role checks, Argon2id | middleware/rate_limit.py, middleware/auth.py, models/passwords.py | — | test_rate_limiting, test_rate_limit, test_password_hashing | 5 |
