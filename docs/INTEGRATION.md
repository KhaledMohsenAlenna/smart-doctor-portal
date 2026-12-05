# Integration notes — Khaled Walid (branch `feature/auth-directory`) — Phase 4

## 1) What the team leader must add to `create_app()`
```python
from src.backend.extensions import db            # keep ONE shared `db` in the project
from src.backend.middleware import init_auth_middleware, register_error_handlers
from src.backend.controllers.auth_controller import auth_bp
from src.backend.controllers.doctor_search_controller import doctor_search_bp

db.init_app(app)
init_auth_middleware(app)          # request id + session loading + CSRF
register_error_handlers(app)       # unified JSON errors (skip if you already have yours)
app.register_blueprint(auth_bp)
app.register_blueprint(doctor_search_bp)
```
Config keys used (all have defaults): `SECRET_KEY` (required, from env), `SESSION_TTL_HOURS=8`,
`MAX_FAILED_LOGINS=5`, `LOCK_MINUTES=15`, `BCRYPT_ROUNDS=12`, `COOKIE_SECURE` (True on HTTPS).

## 2) Protecting other members' endpoints
```python
from src.backend.middleware import login_required, roles_required, current_user
@bp.post("/appointments")
@login_required                      # or @roles_required("PATIENT")
def book(): patient_user = current_user()   # identity ALWAYS from the session
```
Front-end: every non-GET request must send header `X-CSRF-Token` = value of the `csrf_token` cookie
(`src/frontend/js/api.js` already does it; reuse `api()` in all pages).
`GET /api/v1/auth/me` returns `{user:{role,...}}` for the dynamic Navbar (401 for guests).

## 3) Files that overlap with other members (merge carefully)
| My file | Owner of the final version | What to do |
|---|---|---|
| `daos/base_dao.py` | Khaled Mohsen (BaseDAO) | delete mine, make my DAOs inherit his; keep `transaction()` helper or map to his |
| `models/*.py` (user, patient, doctor, clinic, specialty, availability_slot, ...) | whoever owns the table | I only defined columns used by my slice, names follow the data dictionary |
| `exceptions.py`, `middleware/error_handlers.py` | Ebraheem (unified errors) | keep one version |
| `extensions.py`, `dev_app.py` | Ebraheem (`create_app`) | `dev_app.py` is temporary, delete after merge |
| `services/doctor_directory_service.py` | shared class | others add `get_profile`, `save_doctor`... to the same class |
| `controllers/doctor_search_controller.py` | mine | separate file from Mai's `DoctorController` (profile/slots) to avoid conflicts |

## 4) Endpoints delivered (Phase 4)
| Method | Path | Auth | Screen / UC |
|---|---|---|---|
| POST | /api/v1/auth/register | public | S1 / UC-01 |
| POST | /api/v1/auth/login | public | S1 / UC-03 |
| POST | /api/v1/auth/logout | session + CSRF | S1 / UC-04 |
| GET | /api/v1/auth/me | session | Navbar |
| GET | /api/v1/doctors?specialty_id&clinic_id&q&date&page&page_size | public | S2 / UC-07 |
| GET | /api/v1/doctors/filters | public | S2 dropdowns |

Run tests: `pip install -r requirements.txt && pytest --cov=src`.

## 5) Deferred to Phase 5 (mine)
S7 e-mail verification endpoint + page (token is already created and stored hashed at register),
forgot/reset password (generic reply), rate limiting (429) and security tests.
