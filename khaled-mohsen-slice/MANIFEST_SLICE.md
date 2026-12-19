# Slice manifest: Khaled Mohsen

Scope from the team plan: database foundation, AI/RAG, knowledge governance, handoff, audit, screens S4, S6, S12, S13.
All files are the team's versions from the original project upload, before the later fix patches.
This slice does not run alone: it imports models, DAOs and middleware owned by other members. Run it inside the full project.

## Included
- `deployment/schema.sql`
- `deployment/seed.py`
- `src/backend/daos/database.py`
- `src/backend/daos/base_dao.py`
- `src/backend/daos/audit_event_dao.py`
- `src/backend/daos/knowledge_dao.py`
- `src/backend/daos/chat_dao.py`
- `src/backend/models/base.py`
- `src/backend/models/audit_event.py`
- `src/backend/models/knowledge.py`
- `src/backend/models/chat.py`
- `src/backend/adapters/embedding.py`
- `src/backend/adapters/llm_client.py`
- `src/backend/services/assistant_service.py`
- `src/backend/services/knowledge_governance_service.py`
- `src/backend/services/audit_service.py`
- `src/backend/controllers/chat_controller.py`
- `src/backend/controllers/knowledge_admin_controller.py`
- `src/frontend/views/patient_dashboard.html`
- `src/frontend/views/my_appointments.html`
- `src/frontend/views/knowledge_admin.html`
- `src/frontend/css/style.css`
- `tests/conftest.py`
- `tests/unit/test_assistant_rules.py`
- `tests/integration/test_assistant_api.py`

## Not included: written by an AI assistant (Claude), not by the slice owner
These files are in the full project.
- `src/backend/services/safety_rules.py`
- `src/backend/services/grounding.py`
- `src/backend/adapters/text_normalizer.py`
- `deployment/reindex.py`
- `tests/unit/test_safety_rules.py`
- `tests/unit/test_grounding.py`
- `tests/integration/test_regressions.py`

The full project also has AI-written edits to these included files, so the copies here differ from it:
- `src/backend/adapters/embedding.py`
- `src/backend/adapters/llm_client.py`
- `src/backend/daos/base_dao.py`
- `src/backend/daos/knowledge_dao.py`
- `src/backend/models/knowledge.py`
- `src/backend/services/assistant_service.py`
- `src/backend/services/knowledge_governance_service.py`
- `tests/conftest.py`
- `tests/integration/test_assistant_api.py`
- `tests/unit/test_assistant_rules.py`

## Not included: ownership to confirm
- `src/frontend/views/clinic_setup.html` (S6): the plan gives S6 to Khaled, the traceability report lists the feature under Ebraheem

## Missing from the project
- S12 audit log view, and `audit_controller.py`
- S13 support queue view, `support_controller.py`, `handoff_service.py` (only the patient's handoff request exists)
- `admin_copilot_controller.py` and the copilot view in S6
- `src/backend/jobs/` (DocumentExpiryJob, ChatRetentionJob)
- `support_staff` table and clinic scoping of handoffs
