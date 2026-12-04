# Doctor Appointment & Patient Portal - Phase 4 end-to-end (S1-S7)

PostgreSQL 16 + pgvector, Flask MVC (controllers -> services -> DAOs -> models), Jinja2 views, free Gemini 2.5 Flash with an offline fallback.

## Run

```bash
cp deployment/.env.example .env
docker compose -f deployment/docker-compose.yml --env-file .env up -d
pip install -r requirements.txt -r requirements-speech.txt
python deployment/seed.py
flask --app "src.backend.app:create_app('development')" run
pytest
```

Open http://localhost:5000 and log in. Every demo account uses the password `ClinicCare2026` (also shown on the login page in development):

| Email | Role | Lands on |
| --- | --- | --- |
| mona.hassan@example.test | PATIENT | S4 dashboard + assistant |
| omar.adel@example.test | PATIENT | S4 dashboard + assistant |
| dr.ahmed@cliniccare.test | DOCTOR (Downtown) | S7 workspace |
| dr.sara@cliniccare.test | DOCTOR (Nasr City) | S7 workspace |
| admin@cliniccare.test | CLINIC_ADMIN (Downtown) | S6 admin console |

Seed data: 2 clinics, 3 specialties, open slots for the next 10 days, 2 booked appointments, and 5 knowledge documents in ClinicCare Downtown: 3 PUBLISHED (cancellation policy, clinic hours, booking steps and insurance), 1 DRAFT (parking) and 1 published-but-expired (Ramadan hours, never retrievable).

Set `GEMINI_API_KEY` (free key from Google AI Studio) to use Gemini 2.5 Flash for answers, the admin copilot and speech-to-text. Without a key everything still works offline: grounded quoting for answers, a rule-based copilot, and browser speech recognition. Text-to-speech uses edge-tts, then pyttsx3, then the browser.

## Screens

| Screen | Route | Role |
| --- | --- | --- |
| S1 Login / Register | /login, /register, POST /logout | everyone |
| S2 Doctor search | /doctors | PATIENT |
| S3 Booking | /appointments/book/{slot_id} | PATIENT (transaction + `uq_appointments_active_slot`, 409 on conflict, audited) |
| S4 Dashboard + assistant | /dashboard | PATIENT |
| S5 Clinics and specialties | /admin/clinics | CLINIC_ADMIN |
| S6 Admin console + AI copilot + doctor toggle | /admin/knowledge | CLINIC_ADMIN |
| S7 Doctor workspace | /doctor/workspace | DOCTOR |

## Role rules in the assistant

- **Patient**: read-only. Chat writes only `chat_sessions` / `chat_messages`. Booking, cancelling or editing requests are refused (audited `ASSISTANT_WRITE_DENIED`). "My appointments" questions are answered from the database, filtered by the session patient's `patient_id`. Asking about other patients returns 403 (audited `PATIENT_SCOPE_VIOLATION`). Questions about drafts, unpublished or expired documents are refused. Clinical questions are refused before any LLM call. Retrieval is limited to the selected clinic, PUBLISHED and non-expired documents, then checked again in PostgreSQL. Retrieved text is passed as untrusted data. Any citation not in the verified set triggers an abstention with the staff-handoff prompt.
- **Clinic admin copilot**: reads a snapshot of its own clinic (documents, appointment counts, doctors, specialties). It proposes at most one write from an allow-list (create/update draft, publish/unpublish, activate/deactivate doctor), and nothing runs until the admin presses Confirm. It runs in one transaction, re-checks clinic scope, and records `ADMIN_AI_DB_WRITE`.

## File groups and commits

### Group A - shared DB foundation (Commit 1, `main`)

Everything here is used by more than one slice, so it lives on `main`. This includes the entity DAOs, `audit_service.py`, `base.html` and `style.css`, which both your slice and the teammates' screens import.

```bash
git checkout main && git pull
git add .gitignore README.md requirements.txt requirements-speech.txt pytest.ini deployment/
git add src/backend/__init__.py src/backend/app.py src/backend/models/ src/backend/middleware/
git add src/backend/controllers/__init__.py src/backend/services/__init__.py src/backend/adapters/__init__.py
git add src/backend/daos/__init__.py src/backend/daos/database.py src/backend/daos/base_dao.py
git add src/backend/daos/user_dao.py src/backend/daos/patient_dao.py src/backend/daos/doctor_dao.py
git add src/backend/daos/clinic_admin_dao.py src/backend/daos/clinic_dao.py src/backend/daos/specialty_dao.py
git add src/backend/daos/booking_policy_dao.py src/backend/daos/slot_dao.py src/backend/daos/appointment_dao.py
git add src/backend/daos/audit_event_dao.py src/backend/services/audit_service.py
git add src/frontend/views/base.html src/frontend/css/style.css
git commit -m "Add PostgreSQL 16 + pgvector schema, 21 models, shared DAOs, audit service, app factory and seed"
git push origin main
```

### Group B - personal slice (Commits 2 and 3, `feature/db-ai-rag`)

```bash
git checkout -b feature/db-ai-rag
git add src/backend/daos/knowledge_document_dao.py src/backend/daos/knowledge_chunk_dao.py
git add src/backend/daos/chat_session_dao.py src/backend/daos/chat_message_dao.py
git add src/backend/adapters/llm_adapter.py src/backend/adapters/vector_index_adapter.py src/backend/adapters/speech_adapter.py
git add src/backend/services/knowledge_governance_service.py src/backend/services/knowledge_assistant_service.py
git add src/backend/services/knowledge_admin_copilot_service.py
git commit -m "Add pgvector RAG core, Gemini adapters, scoped patient assistant and admin copilot services"

git add src/backend/controllers/knowledge_admin_controller.py src/backend/controllers/chat_controller.py
git add src/frontend/views/patient_dashboard.html src/frontend/views/chat_widget.html src/frontend/views/knowledge_admin.html
git add tests/unit/test_part1_rag_governance.py
git commit -m "Add S4 patient dashboard and assistant, S6 admin console with AI copilot, voice and tests"
git push -u origin feature/db-ai-rag
```

### Group C - teammates' screens (S1, S2, S3, S5, S7; not on your branch)

```
src/backend/controllers/auth_controller.py        src/backend/services/auth_service.py
src/backend/controllers/booking_controller.py     src/backend/services/booking_service.py
src/backend/controllers/doctor_controller.py      src/backend/services/doctor_workspace_service.py
src/backend/controllers/clinic_admin_controller.py src/backend/services/clinic_setup_service.py
src/frontend/views/login.html  register.html  doctor_search.html  appointment_booking.html
src/frontend/views/doctor_workspace.html  clinic_setup.html
```

Each teammate copies their pair of controller + service + view onto their own branch. `app.py` registers every Blueprint it finds, and the navigation bar shows only the screens that exist, so each branch runs on its own.
