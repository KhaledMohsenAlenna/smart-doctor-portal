# ClinicCare — Smart Doctor & Patient Portal

An AI-powered healthcare appointment and clinic management platform built with **Python (Flask)** and **PostgreSQL (`pgvector`)**. ClinicCare combines atomic appointment scheduling, role-based clinical workflows, and a bilingual (Arabic and English) Hybrid Retrieval-Augmented Generation (RAG) assistant with real-time voice interaction.

---

## System Architecture

The application enforces a strict **MVC + Service/DAO + Adapter** architecture to separate HTTP routing, business logic, data persistence, and external AI/speech providers.

```text
+-------------------------------------------------------------------+
|                     Presentation Layer (Views)                    |
|   Patient Portal  |  AI Chat & Voice UI  |  Doctor & Admin Views  |
+---------------------------------+---------------------------------+
                                  |
+---------------------------------v---------------------------------+
|                        Controller Layer                           |
|   Auth  |  Booking  |  Doctor  |  Clinic Admin  |  Chat & RAG     |
+---------------------------------+---------------------------------+
                                  |
+---------------------------------v---------------------------------+
|                          Service Layer                            |
|  Booking & Schedule Rules  |  Knowledge Governance  |  Audit Log  |
|  Hybrid RAG Assistant      |  Admin AI Copilot      |  Support    |
+----------------+---------------------------------+----------------+
                 |                                 |
+----------------v----------------+ +--------------v----------------+
|         Adapter Layer           | |          DAO Layer            |
|  - Groq / Gemini LLM Failover   | |  - 21 Domain DAOs + BaseDAO   |
|  - pgvector Hybrid Retriever    | |  - Transactional Boundaries   |
|  - Gemini STT & Edge-TTS        | |  - Append-Only Audit Events   |
+----------------+----------------+ +--------------+----------------+
                 |                                 |
                 +----------------+----------------+
                                  |
+---------------------------------v---------------------------------+
|                 PostgreSQL 16 + pgvector Database                 |
|     21 Normalized Tables  |  Partial Unique Booking Indexes       |
+-------------------------------------------------------------------+
```

---

## Core Capabilities

### 1. Bilingual Hybrid RAG & Multi-LLM Assistant (`/assistant`)
* **Grounded Policy Q&A:** Combines dense semantic vector retrieval (`pgvector` + `gemini-embedding-001`) with lexical matching to answer patient questions strictly from approved clinic knowledge documents.
* **Resilient Multi-Provider Inference:** Routes primary inference through **Groq (`llama-3.1-8b-instant`)** with automatic failover to **Google Gemini (`gemini-2.5-flash`)** to guarantee uptime.
* **Conversational Actions:** Allows patients to search doctors, book new slots, reschedule, or cancel existing appointments directly through natural conversation in Arabic or English.

### 2. Real-Time Voice Interaction Pipeline (STT & TTS)
* **Speech-to-Text (STT):** Transcribes bilingual voice messages and live voice sessions using Google Gemini.
* **Text-to-Speech (TTS):** Synthesizes natural Arabic (`ar-EG-SalmaNeural`) and English (`en-US-AriaNeural`) speech responses via Edge-TTS for hands-free calls and message playback.

### 3. Knowledge Governance (`/admin/knowledge`)
* Provides an administrative lifecycle workflow to draft, review, approve, and publish clinic policy documents.
* Automatically chunks approved documents and indexes their vector embeddings into `pgvector`.

### 4. Administrative AI Copilot & Support Queue (`/admin/copilot`, `/admin/support`)
* **Admin Copilot:** Enables administrators to onboard doctors, open clinical schedule slots, and query operational metrics using natural-language commands.
* **Human Escalation Queue:** Automatically routes unresolved or complex patient conversations from the AI assistant to a dedicated administrative support queue.

### 5. Clinical Operations & Atomic Scheduling (`/doctors`, `/book`, `/dashboard`, `/doctor/workspace`, `/admin/clinics`)
* **Concurrency-Safe Booking:** Enforces database-level transactional locks and partial unique indexes to eliminate double-booking race conditions.
* **Doctor Workspace:** Enables physicians to manage daily appointments, consultation statuses, and availability windows.
* **Security & Traceability:** Implements session authentication, role-based access control (`Patient`, `Doctor`, `Admin`), and an append-only audit trail.

---

## Technology Stack

| Layer | Technologies |
| :--- | :--- |
| **Backend Framework** | Python 3.11+, Flask, SQLAlchemy |
| **Database & Vector Store** | PostgreSQL 16, `pgvector`, Psycopg |
| **LLM & Embeddings** | Groq API (`llama-3.1-8b-instant`), Google Gemini API (`gemini-2.5-flash`, `gemini-embedding-001`) |
| **Speech Pipeline** | Google Gemini (STT), Edge-TTS (TTS) |
| **Frontend** | HTML5, CSS3, Vanilla JavaScript (Web Audio / MediaRecorder API) |
| **Testing & Deployment** | Pytest, Docker Compose |

---

## Repository Structure

```text
smart-doctor-portal/
├── deployment/
│   ├── .env.example                 # Environment variable template
│   ├── docker-compose.yml           # PostgreSQL 16 + pgvector container setup
│   ├── schema.sql                   # Relational schema & vector indexes (21 tables)
│   └── seed.py                      # Initial clinic, doctor, patient, and policy seed data
├── src/
│   ├── backend/
│   │   ├── adapters/                # LLM failover, vector search, and STT/TTS adapters
│   │   ├── controllers/             # HTTP route handlers and request validation
│   │   ├── daos/                    # Data Access Objects isolating SQL queries
│   │   ├── middleware/              # Authentication, RBAC guards, and error handlers
│   │   ├── models/                  # SQLAlchemy domain models and enums
│   │   ├── services/                # Business logic, RAG orchestration, and audit services
│   │   └── app.py                   # Flask application factory
│   └── frontend/
│       ├── css/                     # Application stylesheets
│       └── views/                   # Jinja2 HTML templates
├── tests/
│   ├── unit/                        # Unit tests for RAG governance, support, and services
│   └── e2e_verify.py                # End-to-end integration verification suite
├── pytest.ini
└── requirements.txt
```

---

## Local Setup & Installation

### 1. Clone the Repository and Configure Environment
```bash
git clone [https://github.com/KhaledMohsenAlenna/smart-doctor-portal.git](https://github.com/KhaledMohsenAlenna/smart-doctor-portal.git)
cd smart-doctor-portal
python -m venv .venv
```

Activate the virtual environment:
* **Windows:** `.venv\Scripts\activate`
* **Linux / macOS:** `source .venv/bin/activate`

Install dependencies:
```bash
pip install -r requirements.txt
```

### 2. Configure Environment Variables
Copy the example configuration file and add your API keys:
```bash
cp deployment/.env.example .env
```

Update `.env` with your credentials:
```env
DATABASE_URL=postgresql+psycopg://portal:portal_dev_password@localhost:5432/portal
GROQ_API_KEY=your_groq_api_key
GEMINI_API_KEY=your_gemini_api_key
GEMINI_MODEL=gemini-2.5-flash
EMBEDDING_BACKEND=gemini
STT_ENGINE=gemini
TTS_ENGINE=edge-tts
```

### 3. Start PostgreSQL (`pgvector`) and Seed the Database
```bash
docker compose -f deployment/docker-compose.yml up -d
psql -U portal -d portal -h localhost -p 5432 -f deployment/schema.sql
python deployment/seed.py
```

### 4. Run the Application
```bash
python -m src.backend.app
```
The portal will be available at `http://127.0.0.1:5001`.

---

## Running Tests

Execute the automated unit and integration test suite using `pytest`:
```bash
pytest
```

---

## Module Ownership & Branch Structure

| Contributor | Branch | Assigned Modules & Responsibilities |
| :--- | :--- | :--- |
| **Khaled Mohsen** | `feature/ai-rag-assistant` | Database Architecture (21 tables + `pgvector`), Bilingual Hybrid RAG, Groq/Gemini Failover, Voice STT/TTS, Knowledge Governance, Admin Copilot, Support Queue |
| **Ibrahim El-Qasaby** | `feature/doctor-workspace-integration` | System Integration, Doctor Workspace, Clinic Administration, Audit Trail, E2E Verification |
| **May Ayman** | `feature/booking-patient-portal` | Atomic Appointment Booking, Rescheduling/Cancellation Flows, Patient Dashboard |
| **Khaled Walid** | `feature/auth-doctor-search` | Authentication, Account Activation, Role-Based Access Control, Doctor Directory & Search |
