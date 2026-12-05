# Report Traceability — Khaled Walid (Auth & Doctor Search)
FR numbers follow the SRS ranges quoted in the design document (FR-001 to FR-008: identity, profile, directory).
Replace the FR-xxx column with the exact IDs from the SRS before submitting.

| Feature | UC | Phase | Code |
|---|---|---|---|
| Register patient (role forced to PATIENT, bcrypt, verification token hashed) | UC-01 | 4 | AuthController.register, AuthService.register |
| Login + lockout after 5 failures + generic error | UC-03 | 4 | AuthController.login, AuthService.authenticate |
| Logout (session revoked) | UC-04 | 4 | AuthController.logout, AuthService.logout |
| Auth / Role / CSRF middleware (whole system) | — | 4 | middleware/auth_middleware.py |
| Search doctors (active doctor + clinic only, nearest slot, date/specialty/clinic/name filters, pagination) | UC-07 | 4 | DoctorSearchController, DoctorDirectoryService.search_doctors, DoctorDAO.search |
| Verify e-mail by link (S7) | UC-02 | 5 (deferred) | token created in AuthService.register |
| Request / set new password | UC-05, UC-06 | 5 (deferred) | — |
| Rate limiting, security tests | — | 5 (deferred) | — |
