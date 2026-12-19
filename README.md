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
src/backend/models        entities, enums, domain exceptions      (Model)
src/backend/daos          database access, one DAO per table       (Model)
src/backend/services      business rules and transactions          (Model)
src/backend/adapters      embeddings and the optional Gemini client
src/backend/controllers   Blueprints: pages and /api/v1 JSON API   (Controller)
src/backend/middleware    session actor, role checks, CSRF
src/frontend/views        Jinja2 templates                         (View)
src/frontend/css          style sheet                              (View)
deployment/               schema.sql, seed.py, docker-compose.yml, .env.example
docs/                     Design Document, Phase 4 traceability
tests/                    unit and integration tests (pytest)
```

`app.py` registers every Blueprint found in `controllers/`.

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
documents). With `GEMINI_API_KEY` set and `google-genai` installed, Gemini writes the answer from
the same documents.

### Tests

```powershell
.venv\Scripts\pytest
```

124 tests on an in-memory SQLite database; no server needed.

## Screens

| Screen (Design Doc) | Route | Role |
| --- | --- | --- |
| S1 Login / Register | `/login`, `/register` | everyone |
| S2 Find a doctor, free times | `/doctors`, `/doctors/<id>` | everyone |
| S3 Confirm booking, reschedule | `/book/<slot>`, `/appointments/<id>/reschedule` | PATIENT |
| S4 Patient dashboard + assistant, my appointments | `/dashboard`, `/appointments` | PATIENT |
| S5 Doctor workspace | `/doctor/workspace` | DOCTOR |
| S6 Knowledge base, clinics & doctors | `/admin/knowledge`, `/admin/clinics` | CLINIC_ADMIN |

Feature-to-requirement mapping: [docs/Phase4_Traceability.md](docs/Phase4_Traceability.md).

## Documents

- [Design Document](docs/Design_Document.pdf)
- [Phase 4 traceability report](docs/Phase4_Traceability.md)

## Git workflow

Every member works on their own branch, opens a pull request with a clear description and merges
into `main`. Branches are never deleted after merging.
