-- 0003: a chat session / support ticket belongs to a clinic, so each clinic's staff see only their own queue.
-- NULL (rows written before this migration) means the deployment's DEFAULT_CLINIC_ID.
ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS clinic_id INTEGER REFERENCES clinics(clinic_id);
CREATE INDEX IF NOT EXISTS ix_chat_sessions_clinic ON chat_sessions (clinic_id);
