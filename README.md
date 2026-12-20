# Doctor Appointment & Patient Portal

CSAI 203 – Introduction to Software Engineering, Fall 2026 (Zewail City).

A web application for a medical clinic: patients register, search doctors and book, cancel or reschedule
appointments, and ask a clinic assistant that answers only from approved clinic documents; doctors
manage their working hours and daily schedule; clinic admins manage clinics, specialties, doctors and
the knowledge base the assistant uses.

## Team

| Name | ID |
| --- | --- |
| Khaled Mohsen | 202201198 |
| Mai Ayman | 202402454 |
| Ebraheem Elkasaby (representative) | 202402153 |
| Khaled Walid | 202202143 |

## Architecture

Monolithic Flask application following MVC:

```
src/backend/models        entities, enums, domain exceptions, Argon2id passwords (Model)
src/backend/daos          database access, one DAO per table       (Model)
src/backend/services      business rules and transactions          (Model)
src/backend/adapters      embedding strategies, LLM / e-mail / SMS adapters, provider health
src/backend/controllers   Blueprints in domain packages: auth, patient, doctor, admin,
                          operations (+ common helpers)            (Controller)
src/backend/services/jobs.py  background jobs (reminders, dispatch, expiry, slots, retention)
src/backend/middleware    session actor, role checks, CSRF, rate limits (429)
src/frontend/views        Jinja2 templates                         (View)
src/frontend/css          style sheet                              (View)
deployment/               schema.sql, seed.py, docker-compose.yml, .env.example, docker-entrypoint.sh
docs/                     Design Document, Phase 4 + Phase 5 traceability, FinalReport.pdf
Dockerfile                production image (gunicorn)
.github/workflows/ci.yml  tests + 80% coverage gate + Docker build/smoke test on every push and PR
tests/                    unit and integration tests (pytest)
```

`app.py` is an application factory `create_app(config_name)` with `development`, `testing` and
`production` configurations; it registers every Blueprint returned by `controllers.discover_blueprints()`.
Data access goes only through the DAOs (Repository pattern); `tests/unit/test_architecture.py` checks these rules.

## Run

### Option A – quick local run (SQLite, no Docker)

Needs Python 3.11 or newer. In PowerShell, inside the project folder:

```powershell
python -m venv .venv
.venv\Scripts\pip install Flask SQLAlchemy python-dotenv pytest
$env:DATABASE_URL="sqlite:///portal_dev.db"
.venv\Scripts\python deployment/seed.py
.venv\Scripts\flask --app "src.backend.app:create_app('development')" run
```

On macOS / Linux use `.venv/bin/...` and `export DATABASE_URL=sqlite:///portal_dev.db`.

### Option B – PostgreSQL + pgvector (project database)

Needs Docker Desktop.

```bash
cp deployment/.env.example .env
docker compose -f deployment/docker-compose.yml --env-file .env up -d
pip install -r requirements.txt
python deployment/seed.py --apply-schema
flask --app "src.backend.app:create_app('development')" run
```

Open http://localhost:5000. Demo accounts (password `ClinicCare2026`):

| Role | Email |
| --- | --- |
| Patient | mona.hassan@example.test |
| Doctor | dr.ahmed@cliniccare.test |
| Clinic admin | admin@cliniccare.test |

The assistant works without any API key (it answers with the matching sentences of the clinic
documents, "Extractive Mode"). With a usable `GROQ_API_KEY`, `OPENAI_API_KEY` or `GEMINI_API_KEY`, the LLM writes the answer from
the same documents. `LLM_PROVIDER` picks the first provider; with `LLM_AUTO_FALLBACK=true` (default) every other
provider that has a key is tried next. `EMBEDDING_BACKEND=hash|gemini|openai` picks the retrieval embedding.
Never commit or zip `.env`.

### Option C – Docker image

```bash
docker build -t smart-doctor-portal .
docker run -p 5000:5000 -e SECRET_KEY=change-me-32-characters-minimum -e DATABASE_URL=sqlite:////app/data/portal.db smart-doctor-portal
```

The container seeds the demo data on start (`SEED_ON_START=false` to skip). `docker compose -f deployment/docker-compose.yml up`
starts the app together with PostgreSQL.

### Blueprints

```bash
flask --app "src.backend.app:create_app('development')" blueprints   # package, blueprint, URL prefix, routes
```

`create_app()` finds every Blueprint in the domain packages `controllers/auth`, `patient`, `doctor`, `admin` and
`operations` (`discover_blueprints()`), so a new controller module is registered without editing the factory.

### Background jobs

```bash
flask --app "src.backend.app:create_app('development')" jobs run            # all jobs
flask --app "src.backend.app:create_app('development')" jobs run reminders dispatch
```

Admins can also run them from `/admin/reports` (Run jobs). Without `SMTP_HOST` messages go to a development outbox (log).

### Tests

```powershell
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\pytest --cov=src/backend
```

449 tests (171 unit in 13 files + 279 Flask `test_client` integration in 15 files) on an in-memory SQLite database;
no server needed.
Coverage is 92% overall and 92% for controllers and DAOs; CI fails below 80% and shows the table in the job summary.

## Screens

| Screen (Design Doc) | Route | Role |
| --- | --- | --- |
| S1 Login / Register | `/login`, `/register` | everyone |
| S2 Find a doctor, free times | `/doctors`, `/doctors/<id>` | everyone |
| S3 Confirm booking, reschedule | `/book/<slot>`, `/appointments/<id>/reschedule` | PATIENT |
| S4 Patient dashboard + assistant, my appointments | `/dashboard`, `/appointments` | PATIENT |
| S5 Doctor workspace | `/doctor/workspace` | DOCTOR |
| S6 Knowledge base, clinics & doctors | `/admin/knowledge`, `/admin/clinics` | CLINIC_ADMIN |
| Verify e-mail, forgot / reset password | `/verify-email/<token>`, `/forgot-password`, `/reset-password/<token>` | everyone |
| Profile, change password | `/profile` | signed in |
| Notifications inbox, medical records | `/my/notifications`, `/records` | PATIENT, DOCTOR |
| Time off | `/doctor/time-off` | DOCTOR |
| Users, booking policy, schedule exceptions, reports | `/admin/users`, `/admin/policy`, `/admin/exceptions`, `/admin/reports` | CLINIC_ADMIN |

Feature-to-requirement mapping: [Phase 4](docs/Phase4_Traceability.md), [Phase 5](docs/Phase5_Traceability.md).

## Documents

- [Design Document](docs/Design_Document.pdf)
- [Phase 4 traceability report](docs/Phase4_Traceability.md)
- [Phase 5 traceability](docs/Phase5_Traceability.md)
- [Final Report (Phase 5)](docs/FinalReport.pdf)

## Git workflow

Every member works on their own branch, opens a pull request with a clear description and merges
into `main`. Branches are never deleted after merging.
