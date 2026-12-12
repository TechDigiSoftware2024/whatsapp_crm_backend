# WhatsApp CRM Backend

FastAPI backend for TechDigi WhatsApp CRM (WhatsApp Cloud API, automations, flows, AI/RAG).

## Stack
- FastAPI + Uvicorn
- Supabase (Auth JWT verify + Postgres via service role)
- Meta WhatsApp Cloud API v21.0
- Optional OpenAI (GPT fallback; RAG/FAQ work without it)

## Setup
```bash
python -m venv .venv
# Windows:
.\.venv\Scripts\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

Fill `.env` with your Supabase + Meta credentials (see `.env.example`).

## Run
```bash
uvicorn main:app --reload --port 8000
```

- Health: http://localhost:8000/api/health
- Docs: http://localhost:8000/api/docs

## Tests
```bash
pytest -v
```

## Notes
- Frontend is in a separate repository.
- Apply Supabase SQL migrations from the main project `supabase/migrations/` (including AI/RAG migrations) in your Supabase project.
- Do not commit `.env`.
