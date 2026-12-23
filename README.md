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

### Option B – Docker Compose (PostgreSQL + pgvector, app, worker)

Needs Docker Desktop.

```bash
cp deployment/.env.example .env          # set SECRET_KEY; change POSTGRES_PORT if 5432 is taken
docker compose -f deployment/docker-compose.yml --env-file .env up -d --build
docker compose -f deployment/docker-compose.yml --env-file .env exec app python deployment/seed.py
```

* `db` – PostgreSQL 16 with pgvector.
* `app` – runs `deployment/migrate.py` (versioned, advisory-locked migrations: `deployment/schema.sql` is
  the baseline, then `deployment/migrations/NNNN_*.sql`, recorded in `schema_migrations`), then gunicorn.
* `worker` – `python -m backend.worker`: sends queued notifications (e-mail / SMS / WhatsApp, with retries),
  queues 24-hour reminders and purges expired chats, confirmation nonces and sessions.

To run the app on the host against the containerised database instead:
`pip install -r requirements.txt`, `python deployment/migrate.py`, `python deployment/seed.py`, then
`flask --app "src.backend.app:create_app('development')" run`.

Open http://localhost:5000. `deployment/seed.py` creates development accounts (password from
`SEED_DEFAULT_PASSWORD`); they are listed in the seed script only and never shown on the sign-in page.
Never run the seed against a production database.

The assistant works without any API key (it answers with the matching sentences of the clinic
documents). With a Groq, OpenAI or Gemini key the LLM writes the answer from the same documents;
providers fail over within `LLM_TOTAL_BUDGET_SECONDS`.

### Roles and screens

| Role | Home | What they do |
| --- | --- | --- |
| Patient | `/dashboard` | Assistant (text and voice), find a doctor (filter by insurance), book for themself or a family member, waitlist with held offers, cancel / reschedule |
| Doctor | `/doctor/workspace` | Day schedule with check-in and no-show risk, working hours, slots, time off (never cancels silently), AI copilot |
| Reception (`SUPPORT`) | `/reception` | Today's queue, check-in, phone / walk-in registration and booking on behalf (two-step confirmation), schedule-conflict queue |
| Clinic admin | `/admin/knowledge` | Knowledge base, clinics and doctors, reception accounts, insurance contracts, operations, support queue |

Every write goes through a review page and is audited; every page and query is scoped to the user's clinic.

### Production checklist

* `FLASK_CONFIG=production` and a random `SECRET_KEY` of 32+ characters (the app refuses to start otherwise).
* HTTPS in front of the app, `TRUSTED_PROXY_COUNT` set to the number of proxies, `PUBLIC_BASE_URL` set.
* More than one gunicorn worker or host: `RATE_LIMIT_BACKEND=redis` and `REDIS_URL`.
* Real notification senders: `NOTIFY_EMAIL_BACKEND=smtp` (+ `SMTP_*`), optionally Twilio or WhatsApp Cloud.
* A non-default `POSTGRES_PASSWORD`.

### Tests

Fast run, in-memory SQLite (no server needed):

```powershell
.venv\Scripts\pytest
```

Full run on real PostgreSQL + pgvector inside Docker Compose, including the two-process double-booking
race tests (`tests/integration/test_concurrency_pg.py`):

```bash
docker compose -f deployment/docker-compose.yml up -d db
docker compose -f deployment/docker-compose.yml --profile test run --rm tests
```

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
