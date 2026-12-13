# PranaLine — Autonomous Voice AI Hospital Receptionist

Voice-first AI hospital receptionist built with a cascaded **STT → LLM → TTS** pipeline (`LiveKit + Sarvam Saaras v4 + Gemini Flash + Sarvam Bulbul v4`) paired with a **Parallel Acoustic Distress Sidecar**, persistent **6-stage SQLite patient state machine**, **deterministic PII masking**, and a **React Supervisor & Analytics Console**.

## Architecture
- `backend/` — FastAPI server, SQLite EHR/appointments store, regex PII scrubber, Pillow visual journey card generator, and WebSocket hub.
- `agent/` — LiveKit voice worker, parallel acoustic prosody/distress scorer (`0–100`), KB-grounded tools, and SBAR escalation lock.
- `frontend/` — React + Vite multi-role interface (`Live Desk`, `Callbacks & Audit`, `Analytics & Evals`).
- `evals/` — Automated 50-scenario evaluation suite across 7 clinical and operational categories.

## Quick Start
1. Copy `.env.example` to `.env` and add your LiveKit, Sarvam, and Gemini keys.
2. Start Backend: `cd backend && uvicorn main:app --host 127.0.0.1 --port 8000`
3. Start Voice Agent: `cd agent && python agent.py dev`
4. Start Frontend: `cd frontend && npm install && npm run dev`
