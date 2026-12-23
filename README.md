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
* `redis` – shared rate-limit counters (production refuses to start without it; nothing is persisted).
* `app` – runs `deployment/migrate.py` (versioned, advisory-locked migrations: `deployment/schema.sql` is
  the baseline, then `deployment/migrations/NNNN_*.sql`, recorded in `schema_migrations`), then gunicorn
  (`deployment/gunicorn.conf.py`; the access log records paths without query strings, so link tokens never appear).
* `worker` – `python -m backend.worker`: sends queued notifications (e-mail / SMS / WhatsApp, with retries),
  queues 24-hour reminders and purges expired chats, confirmation nonces and sessions. Every pass stamps
  `worker_heartbeats`; the container healthcheck (`python -m backend.worker --check`), `/api/v1/health/worker`
  (503 when stale, failing or missing) and the badge on the admin Operations page show a worker that died.
* `backup` (profile `ops`) – `deployment/backup.sh` with the same pg16 client as the server (see Backups below).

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
* `RATE_LIMIT_BACKEND=redis` and a reachable `REDIS_URL`: production fails fast at start-up otherwise (gunicorn
  runs several processes; in-memory windows would multiply every limit). `RATE_LIMIT_ALLOW_MEMORY=true` only for a
  single-process deployment.
* Real notification senders: `NOTIFY_EMAIL_BACKEND=smtp` (+ `SMTP_*`), optionally Twilio or WhatsApp Cloud. The
  console sender never logs message bodies (codes, links) outside development.
* A non-default `POSTGRES_PASSWORD`; a nightly `backup` run plus a monthly restore drill; off-site, encrypted copies.
* An uptime monitor on `/api/v1/health/worker`.
* Privacy: set `PRIVACY_CONTROLLER_NAME` / `PRIVACY_CONTACT_EMAIL`, have counsel review `/privacy` (English and
  Arabic), and decide `EXTERNAL_AI_ENABLED` (see Privacy below).
* Dependencies are pinned (`requirements.txt`, full lock in `deployment/constraints.txt`).

### Privacy (Egypt PDPL, Law 151 of 2020)

* Registration records two required consents (privacy notice, explicit consent to process health data) and one
  optional choice (outside AI providers) with the notice version, time, IP and browser (`consents`, append-only).
  Reception records verbal consent with the receptionist's id. Patients who have not accepted the current notice
  version are sent to `/privacy/consent` before anything else.
* `/privacy` – the notice in English and Arabic (RTL). `/account/privacy` – the patient's consent history, the AI
  switch, **Download my data** (JSON, password re-check, rate-limited, audited) and **Delete my account** (two-step
  with password: identity wiped, chats deleted, future appointments cancelled and released to the waitlist,
  de-identified visit records kept, audited). `/admin/privacy` – desk requests for the clinic's own patients.
* External-AI kill switch: `EXTERNAL_AI_ENABLED=false` (installation), the clinic switch on `/admin/privacy`
  (two-step, audited), or the patient's own choice. When off, no LLM / speech-to-text / text-to-speech call is made:
  the assistant quotes the approved documents, `/api/v1/voice/config` reports `local_only`, and `voice.js` skips
  the browser's cloud speech recognition and reads aloud with on-device voices only.

### Backups and restore

```bash
docker compose -f deployment/docker-compose.yml --profile ops run --rm backup backup     # ./backups/portal-<UTC>.dump + .sha256
docker compose -f deployment/docker-compose.yml --profile ops run --rm backup list
docker compose -f deployment/docker-compose.yml --profile ops run --rm backup drill      # restore into a scratch db and compare
# disaster recovery (stop app and worker first; replaces the live database):
docker compose -f deployment/docker-compose.yml --profile ops run --rm -e CONFIRM=yes backup restore portal-<UTC>.dump
```

`pg_dump` custom format, checksum-verified, readability-checked, kept `BACKUP_RETENTION_DAYS` days (default 14).
The drill restores into `portal_restore_drill`, checks the pgvector extension, `schema_migrations` and that every
table exists, prints live vs restored row counts, then drops the scratch database. CI runs backup + drill on every
push. `backups/` and `*.dump` are git-ignored: dumps contain patient data.

### Tests

Fast run, in-memory SQLite (no server needed):

```powershell
.venv\Scripts\pytest
```

Full run on real PostgreSQL + pgvector inside Docker Compose, including the two-process double-booking
race tests (`tests/integration/test_concurrency_pg.py`):

```bash
docker compose -f deployment/docker-compose.yml up -d db redis
docker compose -f deployment/docker-compose.yml --profile test run --rm tests
```

CI (`.github/workflows/ci.yml`) runs the suite on SQLite, then on PostgreSQL + pgvector with Redis: migrations
applied twice (idempotency), pgvector and every migration checked, the seed run twice, the full suite, and the backup
restore drill.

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
