"""FastAPI backend, WebSocket real-time dashboard hub, LiveKit token minter, and Pillow Journey Card generator."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import os
import re
import struct
import uuid
import wave
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from livekit import api as livekit_api
from pydantic import BaseModel, Field

from backend.card_generator import (
    GENERATED_CARDS_DIR,
    generate_journey_card_png,
    save_appointment_card_png,
)
from backend.database import (
    ROOT_DIR,
    append_audit_log,
    get_connection,
    get_setting,
    load_hospital_config,
    reset_db,
    seed_db,
    set_setting,
    utc_now_iso,
)
from backend.safety import build_sbar_brief, classify_intent, evaluate_safety_gate, mask_dob, mask_phone, scrub_pii
from backend.tools import (
    book_or_reschedule_appointment,
    check_billing_and_report_status,
    check_queue_status,
    check_slots,
    create_callback_ticket,
    log_post_visit_followup,
    save_pre_visit_intake,
    search_hospital_kb,
    verify_or_register_patient,
)

load_dotenv(ROOT_DIR / ".env")

logger = logging.getLogger("pranaline.backend")


# ---------------------------------------------------------------------------
# WebSocket Broadcast Hub
# ---------------------------------------------------------------------------


class DashboardHub:
    """Manages active supervisor dashboard WebSocket subscribers."""

    def __init__(self) -> None:
        self.connections: list[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.connections.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.connections:
            self.connections.remove(ws)

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        try:
            message = json.dumps(
                {"type": event_type, "timestamp": utc_now_iso(), "data": payload},
                default=str,
            )
        except Exception:
            return
        stale: list[WebSocket] = []
        for ws in list(self.connections):
            try:
                await ws.send_text(message)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.disconnect(ws)


hub = DashboardHub()


def _build_recap_script(appointment: dict[str, Any], patient_name: str, lang: str) -> str:
    """Build a short vernacular confirmation recap script for the appointment."""
    doc = appointment.get("doctor_name", "Doctor")
    dept = appointment.get("department", "OPD")
    dt = appointment.get("appointment_date", "")
    tm = appointment.get("appointment_time", "")
    tok = appointment.get("token_number", "")
    fasting = bool(appointment.get("fasting_required", 0))

    if lang.startswith("kn"):
        prep = "Dayavittu khali hotteyalli banni, neerannu mathra kudiyabahudu." if fasting else "Dayavittu 15 nimisha munche banni."
        return (
            f"Namaskara {patient_name}. Nimma {dept} appointment {doc} jothe {dt} {tm}-ge confirm aagide. "
            f"Nimma token sankhye {tok}. {prep}"
        )
    if lang.startswith("en"):
        prep = "Please arrive fasting; plain drinking water is permitted." if fasting else "Please arrive 15 minutes early with prior reports."
        return (
            f"Hello {patient_name}. Your {dept} appointment with {doc} on {dt} at {tm} is confirmed. "
            f"Your token number is {tok}. {prep}"
        )
    # Default Hinglish / Hindi
    prep = "Kripya subah khali pet aayein, sirf sada paani pee sakte hain." if fasting else "Kripya 15 minute pehle aayein aur purani reports saath laayein."
    return (
        f"Namaste {patient_name} ji. Aapki {dept} appointment {doc} ke saath {dt} ko {tm} baje confirm hai. "
        f"Aapka token number {tok} hai. {prep}"
    )


def _generate_fallback_wav(duration_sec: float = 1.4, sample_rate: int = 16000) -> bytes:
    """Generate a pleasant 2-tone confirmation chime WAV when Sarvam API key is absent."""
    buf = io.BytesIO()
    n_samples = int(duration_sec * sample_rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            t = i / sample_rate
            freq = 523.25 if t < 0.45 else 659.25
            env = max(0.0, min(1.0, (duration_sec - t) * 2.5)) * (0.25 if t < 0.9 else 0.18)
            sample = int(32767 * env * math.sin(2 * math.pi * freq * t))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


async def _synthesize_recap_audio(text: str, lang: str) -> tuple[bytes, str, str]:
    """Synthesize vernacular TTS recap via Sarvam bulbul:v4-flash or offline chime fallback."""
    api_key = os.getenv("SARVAM_API_KEY", "").strip()
    if api_key and not api_key.startswith("your_"):
        target_lang = "kn-IN" if lang.startswith("kn") else ("en-IN" if lang.startswith("en") else "hi-IN")
        speaker = (
            "chaitra_kn_conversation"
            if target_lang == "kn-IN"
            else ("ishita_en_customer" if target_lang == "en-IN" else os.getenv("SARVAM_TTS_SPEAKER", "ishita_enhi_customer"))
        )
        payload = {
            "text": text,
            "target_language_code": target_lang,
            "model": os.getenv("SARVAM_TTS_MODEL", "bulbul:v4-flash"),
            "speaker": speaker,
            "speech_sample_rate": 16000,
            "output_audio_codec": "wav",
        }
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    "https://api.sarvam.ai/text-to-speech",
                    headers={"api-subscription-key": api_key, "Content-Type": "application/json"},
                    json=payload,
                )
                if resp.status_code == 200:
                    audios = resp.json().get("audios") or []
                    if audios:
                        return base64.b64decode(audios[0]), "audio/wav", "sarvam-bulbul-v4-flash"
        except Exception:
            pass

    return _generate_fallback_wav(), "audio/wav", "offline-chime-fallback"


# ---------------------------------------------------------------------------
# FastAPI Lifespan & App
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_app: FastAPI):
    GENERATED_CARDS_DIR.mkdir(parents=True, exist_ok=True)
    seed_db()
    yield


app = FastAPI(
    title="PranaLine Autonomous Hospital Receptionist API",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Request / Response Models
# ---------------------------------------------------------------------------


class SimulateFailureRequest(BaseModel):
    enabled: bool


class CallbackUpdateRequest(BaseModel):
    status: str = Field(..., pattern="^(NEEDS_REVIEW|READY_TO_CALL|RESOLVED)$")


class LiveKitTokenRequest(BaseModel):
    room_name: str = ""
    participant_name: str = "Caller"
    role: str = Field(default="patient", pattern="^(patient|supervisor)$")
    language: str = "auto"
    patient_id: str = ""
    outreach_mode: bool = False


class DashboardEventPublishRequest(BaseModel):
    event_type: str
    session_id: str = ""
    patient_id: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


class DemoTurnRequest(BaseModel):
    text: str
    session_id: str = "demo-session"
    patient_id: str = ""
    distress_score: float = 0.0
    misrecognition_count: int = 0
    language_hint: str = "auto"
    channel: str = "voice"


class OutreachTriggerRequest(BaseModel):
    patient_id: str = "PT-1002"
    session_id: str = "demo-session"
    reason: str = ""


# ---------------------------------------------------------------------------
# Core & Dashboard API Endpoints
# ---------------------------------------------------------------------------


def _query_patients_ehr_list() -> list[dict[str, Any]]:
    """Query all SQLite patients enriched with masked phone/DOB, active appointments, and lab report status."""
    with get_connection() as conn:
        patient_rows = conn.execute("SELECT * FROM patients ORDER BY updated_at DESC").fetchall()
        appt_rows = conn.execute(
            """
            SELECT patient_id, appointment_id, doctor_name, department, appointment_date, appointment_time, token_number, status
            FROM appointments
            ORDER BY created_at DESC
            """
        ).fetchall()
        report_rows = conn.execute(
            """
            SELECT patient_id, record_type, title, status, department
            FROM lab_reports_and_queue
            WHERE record_type IN ('LAB_REPORT', 'RADIOLOGY')
            ORDER BY updated_at DESC
            """
        ).fetchall()

    appts_by_patient: dict[str, list[dict[str, Any]]] = {}
    for a in appt_rows:
        appts_by_patient.setdefault(a["patient_id"], []).append(dict(a))

    reports_by_patient: dict[str, list[dict[str, Any]]] = {}
    for rep in report_rows:
        reports_by_patient.setdefault(rep["patient_id"], []).append(dict(rep))

    out: list[dict[str, Any]] = []
    for r in patient_rows:
        pid = r["patient_id"]
        p_appts = appts_by_patient.get(pid, [])
        active_appts = [a for a in p_appts if a["status"] in {"BOOKED", "CHECKED_IN"}]
        if active_appts:
            top_a = active_appts[0]
            appt_summary = f"{top_a['token_number']} • {top_a['doctor_name']} ({top_a['appointment_date']} {top_a['appointment_time']})"
        elif p_appts:
            top_a = p_appts[0]
            appt_summary = f"{top_a['status']} • {top_a['doctor_name']}"
        else:
            appt_summary = "None"

        p_reps = reports_by_patient.get(pid, [])
        if p_reps:
            top_r = p_reps[0]
            rep_summary = f"{top_r['status']}: {top_r['title']}"
        else:
            rep_summary = "No active reports"

        out.append(
            {
                "patient_id": pid,
                "name": r["name"],
                "masked_phone": mask_phone(r["phone"]),
                "masked_dob": mask_dob(r["dob"]) if r["dob"] else "—",
                "preferred_language": r["preferred_language"],
                "journey_state": r["journey_state"],
                "verified": bool(r["verified"]),
                "chief_complaint": r["chief_complaint"],
                "active_appointments": appt_summary,
                "active_appointment_count": len(active_appts),
                "lab_report_status": rep_summary,
                "updated_at": r["updated_at"],
            }
        )
    return out


def _build_dashboard_snapshot() -> dict[str, Any]:
    """Assemble current hospital state snapshot for initial WebSocket sync."""
    patients = _query_patients_ehr_list()
    with get_connection() as conn:
        tickets = [
            dict(r)
            for r in conn.execute("SELECT * FROM callback_tickets ORDER BY created_at DESC LIMIT 50").fetchall()
        ]
        logs = [
            dict(r)
            for r in conn.execute("SELECT * FROM audit_logs ORDER BY log_id DESC LIMIT 40").fetchall()
        ]
        sessions = [
            dict(r)
            for r in conn.execute("SELECT * FROM call_sessions ORDER BY updated_at DESC LIMIT 10").fetchall()
        ]
        latest_appt = conn.execute(
            """
            SELECT a.*, p.name as patient_name
            FROM appointments a
            JOIN patients p ON p.patient_id = a.patient_id
            WHERE a.status IN ('BOOKED', 'CHECKED_IN')
            ORDER BY a.created_at DESC LIMIT 1
            """
        ).fetchone()

    return {
        "simulate_hms_failure": get_setting("simulate_hms_failure", "false").lower() == "true",
        "patients": patients,
        "callback_tickets": tickets,
        "audit_logs": logs,
        "call_sessions": sessions,
        "latest_appointment": dict(latest_appt) if latest_appt else None,
        "analytics": compute_analytics(),
    }


def compute_analytics() -> dict[str, Any]:
    """Compute real-time hospital administrator analytics from SQLite."""
    with get_connection() as conn:
        audit_rows = conn.execute(
            "SELECT tier, stt_ms, llm_ms, tts_ms, distress_score, event_type FROM audit_logs"
        ).fetchall()
        appts_by_dept = [
            {"department": r["department"], "count": r["cnt"]}
            for r in conn.execute(
                "SELECT department, COUNT(*) as cnt FROM appointments GROUP BY department ORDER BY cnt DESC"
            ).fetchall()
        ]
        queue_bottlenecks = [
            {
                "department": r["department"],
                "waiting": r["waiting_cnt"],
                "avg_wait_mins": round(float(r["avg_wait"] or 0), 1),
            }
            for r in conn.execute(
                """
                SELECT department, COUNT(*) as waiting_cnt, AVG(estimated_wait_mins) as avg_wait
                FROM lab_reports_and_queue
                WHERE record_type='QUEUE' AND estimated_wait_mins > 0
                GROUP BY department
                ORDER BY avg_wait DESC
                """
            ).fetchall()
        ]
        ticket_stats = {
            r["status"]: r["cnt"]
            for r in conn.execute(
                "SELECT status, COUNT(*) as cnt FROM callback_tickets GROUP BY status"
            ).fetchall()
        }
        no_show_triggers = conn.execute(
            "SELECT COUNT(*) FROM callback_tickets WHERE category IN ('no_show_recovery', 'post_visit_followup')"
        ).fetchone()[0]

    tier_counts = {"GREEN": 0, "AMBER": 0, "RED": 0}
    stt_vals: list[float] = []
    llm_vals: list[float] = []
    tts_vals: list[float] = []
    e2e_vals: list[float] = []

    for r in audit_rows:
        t = (r["tier"] or "GREEN").upper()
        if t in tier_counts:
            tier_counts[t] += 1
        if r["stt_ms"] is not None:
            stt_vals.append(float(r["stt_ms"]))
        if r["llm_ms"] is not None:
            llm_vals.append(float(r["llm_ms"]))
        if r["tts_ms"] is not None:
            tts_vals.append(float(r["tts_ms"]))
        if r["stt_ms"] is not None or r["llm_ms"] is not None or r["tts_ms"] is not None:
            e2e_vals.append(
                float(r["stt_ms"] or 0.0) + float(r["llm_ms"] or 0.0) + float(r["tts_ms"] or 0.0)
            )

    def _stats(vals: list[float]) -> dict[str, float]:
        if not vals:
            return {"avg_ms": 0.0, "p95_ms": 0.0}
        ordered = sorted(vals)
        p95_idx = min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1)
        return {
            "avg_ms": round(sum(ordered) / len(ordered), 1),
            "p95_ms": round(ordered[p95_idx], 1),
        }

    total_events = sum(tier_counts.values()) or 1
    autonomous_pct = round((tier_counts["GREEN"] / total_events) * 100.0, 1)
    escalated_pct = round(((tier_counts["AMBER"] + tier_counts["RED"]) / total_events) * 100.0, 1)

    latency_obj = {
        "stt": _stats(stt_vals),
        "llm": _stats(llm_vals),
        "tts": _stats(tts_vals),
        "e2e": _stats(e2e_vals),
    }

    return {
        "total_events": sum(tier_counts.values()),
        "tier_distribution": tier_counts,
        "tier_breakdown": tier_counts,
        "autonomous_ratio_pct": autonomous_pct,
        "escalated_ratio_pct": escalated_pct,
        "no_show_recovery_triggers": no_show_triggers,
        "appointments_by_department": appts_by_dept,
        "queue_bottlenecks": queue_bottlenecks,
        "ticket_status_counts": ticket_stats,
        "latency": latency_obj,
        "latency_summary": latency_obj,
    }


@app.get("/api/health")
def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "pranaline-backend",
        "simulate_hms_failure": get_setting("simulate_hms_failure", "false").lower() == "true",
        "timestamp": utc_now_iso(),
    }


@app.get("/api/config")
def get_config() -> dict[str, Any]:
    cfg = load_hospital_config()
    return {
        "hospital": {
            "hospital_id": cfg["hospital_id"],
            "hospital_name": cfg["hospital_name"],
            "address": cfg["address"],
            "emergency_helpline": cfg["emergency_helpline"],
            "languages_supported": cfg["languages_supported"],
            "journey_states": cfg["journey_states"],
        },
        "departments": cfg["departments"],
        "doctors": cfg["doctors"],
        "ai_boundary": {
            "ai_components": [
                "Sarvam saaras:v4 Speech-to-Text (Hinglish & Kannada code-switching)",
                "Gemini 2.5 Flash / Sarvam LLM conversational reasoning & tool orchestration",
                "Sarvam bulbul:v4-flash Text-to-Speech synthesis",
            ],
            "deterministic_guardrails": [
                "Hardcoded multilingual clinical Red-Flag lexicon (hard-locks LLM on match)",
                "Parallel 2s NumPy Acoustic Distress Sidecar (>75 RED override, >=55 AMBER)",
                "Regex PII Scrubber masking phones, DOBs, Aadhaar, ABHA, OTPs before audit/UI",
                "Strict SQLite verified==1 identity gate on billing & lab reports",
                "Zero-hallucination KB citation check ([Policy: POL-...])",
            ],
            "human_oversight_required": [
                "All RED clinical emergencies & explicit human transfer requests (5s SBAR + 1-click Takeover)",
                "AMBER billing/insurance disputes, repeated misrecognitions, and HMS tool failures",
                "Clinical diagnosis, prescriptions, and medication dosage decisions (strictly prohibited for AI)",
            ],
        },
    }


@app.get("/api/patients")
def list_patients() -> dict[str, Any]:
    return {"patients": _query_patients_ehr_list()}


@app.get("/api/appointments")
def list_appointments(patient_id: str = "") -> dict[str, Any]:
    with get_connection() as conn:
        if patient_id:
            rows = conn.execute(
                """
                SELECT a.*, p.name as patient_name
                FROM appointments a JOIN patients p ON p.patient_id = a.patient_id
                WHERE a.patient_id=? ORDER BY a.created_at DESC
                """,
                (patient_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT a.*, p.name as patient_name
                FROM appointments a JOIN patients p ON p.patient_id = a.patient_id
                ORDER BY a.created_at DESC LIMIT 30
                """
            ).fetchall()
    return {"appointments": [dict(r) for r in rows]}


_CARD_PNG_CACHE: dict[str, bytes] = {}
_RECAP_AUDIO_CACHE: dict[tuple[str, str], tuple[bytes, str, str]] = {}


async def _generate_card_and_audio_bg(
    appointment_id: str,
    card_payload: dict[str, Any] | None = None,
) -> None:
    """Ensure Pillow card is cached and synthesize vernacular audio recap in background, then push WS events."""
    try:
        cfg = load_hospital_config()
        with get_connection() as conn:
            row = conn.execute(
                """
                SELECT a.*, p.name as patient_name, p.preferred_language
                FROM appointments a JOIN patients p ON p.patient_id = a.patient_id
                WHERE a.appointment_id=?
                """,
                (appointment_id,),
            ).fetchone()
        if not row:
            return
        appt = dict(row)
        token_num = str(appt.get("token_number") or "")

        if appointment_id not in _CARD_PNG_CACHE:
            disk_path = GENERATED_CARDS_DIR / f"{token_num or appointment_id}.png"
            if disk_path.exists():
                png_bytes = disk_path.read_bytes()
            else:
                png_bytes, _ = await asyncio.to_thread(
                    save_appointment_card_png,
                    appt,
                    appt.get("patient_name", "Patient"),
                    cfg,
                )
            _CARD_PNG_CACHE[appointment_id] = png_bytes
            if token_num:
                _CARD_PNG_CACHE[token_num] = png_bytes

        chosen_lang = str(
            (card_payload or {}).get("language")
            or appt.get("preferred_language")
            or "hi-IN"
        )
        script = _build_recap_script(appt, appt.get("patient_name", "Patient"), chosen_lang)
        cache_key = (appointment_id, chosen_lang)
        if cache_key not in _RECAP_AUDIO_CACHE:
            audio_res = await _synthesize_recap_audio(script, chosen_lang)
            _RECAP_AUDIO_CACHE[cache_key] = audio_res

        card_url = f"/api/cards/{token_num}.png" if token_num else f"/api/appointments/{appointment_id}/card.png"
        audio_url = f"/api/appointments/{appointment_id}/recap.wav?lang={chosen_lang}"
        ready_payload = {
            **appt,
            **(card_payload or {}),
            "appointment_id": appointment_id,
            "token_number": token_num,
            "card_url": card_url,
            "journey_card_url": card_url,
            "audio_recap_url": audio_url,
            "recap_audio_url": audio_url,
            "recap_text": script,
            "ready": True,
        }
        await hub.broadcast("recap_audio_ready", ready_payload)
        await hub.broadcast("journey_card_ready", ready_payload)
    except Exception as exc:
        logger.debug("Background card/audio generation error (%s): %s", appointment_id, exc)


@app.get("/api/cards/{token_or_appt}.png")
def get_static_card_png(token_or_appt: str) -> Response:
    """Serve deterministic Journey Card PNG by token number or appointment ID."""
    clean_id = re.sub(r"[^A-Za-z0-9_-]", "", token_or_appt)
    cached = _CARD_PNG_CACHE.get(clean_id)
    if cached is not None:
        return Response(content=cached, media_type="image/png", headers={"Cache-Control": "no-store"})

    disk_file = GENERATED_CARDS_DIR / f"{clean_id}.png"
    if disk_file.exists():
        png_bytes = disk_file.read_bytes()
        _CARD_PNG_CACHE[clean_id] = png_bytes
        return Response(content=png_bytes, media_type="image/png", headers={"Cache-Control": "no-store"})

    cfg = load_hospital_config()
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT a.*, p.name as patient_name
            FROM appointments a JOIN patients p ON p.patient_id = a.patient_id
            WHERE a.token_number=? OR a.appointment_id=?
            ORDER BY a.created_at DESC LIMIT 1
            """,
            (clean_id, clean_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Journey card not found")
    appt = dict(row)
    png_bytes, _ = save_appointment_card_png(appt, appt.get("patient_name", "Patient"), cfg)
    _CARD_PNG_CACHE[clean_id] = png_bytes
    _CARD_PNG_CACHE[appt["appointment_id"]] = png_bytes
    return Response(content=png_bytes, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/api/appointments/{appointment_id}/card.png")
def get_appointment_card_png(appointment_id: str, patient_id: str = "") -> Response:
    """Render and serve the zero-literacy Pillow Visual Journey Card PNG (cache-backed)."""
    cfg = load_hospital_config()
    with get_connection() as conn:
        if appointment_id == "latest":
            if patient_id:
                row = conn.execute(
                    """
                    SELECT a.*, p.name as patient_name
                    FROM appointments a JOIN patients p ON p.patient_id = a.patient_id
                    WHERE a.patient_id=? ORDER BY a.created_at DESC LIMIT 1
                    """,
                    (patient_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT a.*, p.name as patient_name
                    FROM appointments a JOIN patients p ON p.patient_id = a.patient_id
                    ORDER BY a.created_at DESC LIMIT 1
                    """
                ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT a.*, p.name as patient_name
                FROM appointments a JOIN patients p ON p.patient_id = a.patient_id
                WHERE a.appointment_id=?
                """,
                (appointment_id,),
            ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Appointment not found")

    appt = dict(row)
    appt_id = appt["appointment_id"]
    png_bytes = _CARD_PNG_CACHE.get(appt_id)
    if png_bytes is None:
        png_bytes = generate_journey_card_png(appt, appt.get("patient_name", "Patient"), cfg)
        _CARD_PNG_CACHE[appt_id] = png_bytes
        GENERATED_CARDS_DIR.mkdir(parents=True, exist_ok=True)
        (GENERATED_CARDS_DIR / f"{appt_id}.png").write_bytes(png_bytes)

    return Response(content=png_bytes, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/api/appointments/{appointment_id}/recap-meta")
def get_appointment_recap_meta(appointment_id: str, lang: str = "") -> dict[str, Any]:
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT a.*, p.name as patient_name, p.preferred_language
            FROM appointments a JOIN patients p ON p.patient_id = a.patient_id
            WHERE a.appointment_id=?
            """,
            (appointment_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Appointment not found")
    appt = dict(row)
    chosen_lang = lang or appt.get("preferred_language") or "hi-IN"
    script = _build_recap_script(appt, appt.get("patient_name", "Patient"), chosen_lang)
    return {
        "appointment_id": appointment_id,
        "language": chosen_lang,
        "recap_text": script,
        "audio_url": f"/api/appointments/{appointment_id}/recap.wav?lang={chosen_lang}",
    }


@app.get("/api/appointments/{appointment_id}/recap.wav")
async def get_appointment_recap_wav(appointment_id: str, lang: str = "") -> Response:
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT a.*, p.name as patient_name, p.preferred_language
            FROM appointments a JOIN patients p ON p.patient_id = a.patient_id
            WHERE a.appointment_id=?
            """,
            (appointment_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Appointment not found")
    appt = dict(row)
    chosen_lang = lang or appt.get("preferred_language") or "hi-IN"
    cache_key = (appointment_id, chosen_lang)
    cached = _RECAP_AUDIO_CACHE.get(cache_key)
    if cached is not None:
        audio_bytes, media_type, engine = cached
    else:
        script = _build_recap_script(appt, appt.get("patient_name", "Patient"), chosen_lang)
        audio_bytes, media_type, engine = await _synthesize_recap_audio(script, chosen_lang)
        _RECAP_AUDIO_CACHE[cache_key] = (audio_bytes, media_type, engine)
    return Response(
        content=audio_bytes,
        media_type=media_type,
        headers={
            "X-Recap-Engine": engine,
            "X-Recap-Language": chosen_lang,
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/callbacks")
def list_callbacks() -> dict[str, Any]:
    with get_connection() as conn:
        rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM callback_tickets ORDER BY created_at DESC LIMIT 100").fetchall()
        ]
    return {"tickets": rows}


@app.patch("/api/callbacks/{ticket_id}")
async def update_callback_status(ticket_id: str, body: CallbackUpdateRequest) -> dict[str, Any]:
    now = utc_now_iso()
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM callback_tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Callback ticket not found")
        conn.execute(
            "UPDATE callback_tickets SET status=?, updated_at=? WHERE ticket_id=?",
            (body.status, now, ticket_id),
        )
    append_audit_log(
        "SYSTEM",
        f"Supervisor updated callback ticket {ticket_id} status -> {body.status}",
        speaker="SUPERVISOR",
        tier="GREEN",
    )
    await hub.broadcast("callback_updated", {"ticket_id": ticket_id, "status": body.status})
    return {"ok": True, "ticket_id": ticket_id, "status": body.status}


@app.get("/api/audit-logs")
def list_audit_logs(limit: int = Query(default=100, ge=1, le=500), tier: str = "") -> dict[str, Any]:
    with get_connection() as conn:
        if tier:
            rows = conn.execute(
                "SELECT * FROM audit_logs WHERE UPPER(tier)=UPPER(?) ORDER BY log_id DESC LIMIT ?",
                (tier, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY log_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return {"logs": [dict(r) for r in rows]}


@app.get("/api/analytics")
def get_analytics() -> dict[str, Any]:
    return compute_analytics()


@app.get("/api/evals/report")
async def get_eval_report() -> dict[str, Any]:
    report_json = ROOT_DIR / "evals" / "report.json"
    if not report_json.exists():
        import sys
        if str(ROOT_DIR) not in sys.path:
            sys.path.insert(0, str(ROOT_DIR))
        from evals.run_evals import run_evaluation

        data = await asyncio.to_thread(run_evaluation)
        return {"available": True, "report": data, **data}
    with report_json.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return {"available": True, "report": data, **data}


@app.post("/api/evals/run")
async def run_eval_suite_endpoint() -> dict[str, Any]:
    """Execute the 50-scenario evaluation suite on demand and return updated report."""
    import sys

    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    from evals.run_evals import run_evaluation

    data = await asyncio.to_thread(run_evaluation)
    await hub.broadcast("eval_report_updated", {"available": True, "report": data, **data})
    return {"ok": True, "available": True, "report": data, **data}


@app.get("/api/settings/simulate-failure")
def get_simulate_failure() -> dict[str, Any]:
    enabled = get_setting("simulate_hms_failure", "false").lower() == "true"
    return {"simulate_hms_failure": enabled}


@app.post("/api/settings/simulate-failure")
async def set_simulate_failure(body: SimulateFailureRequest) -> dict[str, Any]:
    val = "true" if body.enabled else "false"
    set_setting("simulate_hms_failure", val)
    append_audit_log(
        "SYSTEM",
        f"Supervisor set simulate_hms_failure={val}",
        speaker="SUPERVISOR",
        tier="AMBER" if body.enabled else "GREEN",
    )
    await hub.broadcast("simulate_failure_toggled", {"simulate_hms_failure": body.enabled})
    return {"ok": True, "simulate_hms_failure": body.enabled}


# ---------------------------------------------------------------------------
# LiveKit Token Minting & Human Call Takeover
# ---------------------------------------------------------------------------


@app.post("/api/livekit/token")
async def create_livekit_token(body: LiveKitTokenRequest) -> dict[str, Any]:
    """Mint a LiveKit Room AccessToken for either the Browser Patient Caller or Supervisor Takeover."""
    lk_url = os.getenv("LIVEKIT_URL", "").strip().rstrip("/")
    if lk_url.startswith("https://"):
        lk_url = "wss://" + lk_url[len("https://"):]
    api_key = os.getenv("LIVEKIT_API_KEY", "").strip() or "devkey"
    api_secret = os.getenv("LIVEKIT_API_SECRET", "").strip() or "secret"

    room_name = body.room_name.strip() or f"pranaline-room-{uuid.uuid4().hex[:6]}"
    session_id = room_name
    identity = f"{body.role}-{uuid.uuid4().hex[:6]}"
    now = utc_now_iso()

    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO call_sessions (
                session_id, patient_id, room_name, language, journey_state,
                tier, distress_score, human_taken_over, misrecognition_count,
                sbar_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'NEW_CALLER', 'GREEN', 0.0, 0, 0, '{}', ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                language=excluded.language,
                updated_at=excluded.updated_at
            """,
            (session_id, body.patient_id, room_name, body.language, now, now),
        )

    demo_mode = not (lk_url and api_key and api_secret and not lk_url.startswith("wss://your-project"))
    token_jwt = ""
    if api_key and api_secret:
        grant = livekit_api.VideoGrants(
            room_join=True,
            room=room_name,
            can_publish=True,
            can_subscribe=True,
            can_publish_data=True,
        )
        metadata = json.dumps(
            {
                "role": body.role,
                "language": body.language,
                "patient_id": body.patient_id,
                "session_id": session_id,
                "outreach_mode": body.outreach_mode,
            }
        )
        token_jwt = (
            livekit_api.AccessToken(api_key, api_secret)
            .with_identity(identity)
            .with_name(body.participant_name or body.role.title())
            .with_metadata(metadata)
            .with_grants(grant)
            .to_jwt()
        )

    await hub.broadcast(
        "session_started",
        {
            "session_id": session_id,
            "room_name": room_name,
            "role": body.role,
            "language": body.language,
        },
    )

    return {
        "ok": True,
        "session_id": session_id,
        "room_name": room_name,
        "identity": identity,
        "token": token_jwt,
        "livekit_url": lk_url,
        "demo_mode": demo_mode,
    }


@app.post("/api/sessions/{session_id}/takeover")
async def trigger_call_takeover(session_id: str) -> dict[str, Any]:
    """Mark a live call session as taken over by human supervisor and broadcast immediately."""
    now = utc_now_iso()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO call_sessions (
                session_id, room_name, journey_state, tier, human_taken_over, created_at, updated_at
            ) VALUES (?, ?, 'ESCALATED', 'RED', 1, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                human_taken_over=1,
                journey_state='ESCALATED',
                updated_at=excluded.updated_at
            """,
            (session_id, session_id, now, now),
        )

    append_audit_log(
        "CALL_TAKEOVER",
        f"Supervisor clicked 1-click Take Over Call on session {session_id}; AI agent muted.",
        session_id=session_id,
        speaker="SUPERVISOR",
        tier="RED",
    )
    await hub.broadcast(
        "takeover_status",
        {"session_id": session_id, "human_taken_over": True, "ai_muted": True},
    )
    return {"ok": True, "session_id": session_id, "human_taken_over": True}


@app.post("/api/sessions/{session_id}/handoff")
async def trigger_receptionist_handoff(session_id: str, patient_id: str = "") -> dict[str, Any]:
    """Warm handoff triggered by caller clicking 'Talk to Receptionist' even during a GREEN call."""
    now = utc_now_iso()
    patient_obj = None
    if patient_id:
        with get_connection() as conn:
            r = conn.execute("SELECT * FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
            if r:
                patient_obj = dict(r)

    safe_name = patient_obj["name"] if patient_obj else "Caller"
    safe_phone = mask_phone(patient_obj["phone"]) if patient_obj and patient_obj.get("phone") else "Not Provided"
    sbar = {
        "session_id": session_id,
        "generated_at": now,
        "urgency": "AMBER",
        "escalation_reason": "CALLER_REQUESTED_RECEPTIONIST",
        "summary": f"Warm handoff requested by {safe_name} ({patient_id or 'NEW_CALLER'})",
        "situation": f"Caller requested live receptionist assistance on session {session_id}.",
        "background": f"Patient: {safe_name} | Phone: {safe_phone} | State: {patient_obj['journey_state'] if patient_obj else 'NEW_CALLER'}",
        "assessment": "Voluntary warm handoff requested from Patient Caller panel.",
        "recommendation": "Click 'Take Over Call' to join the audio room immediately and assist.",
        "collected_data": {
            "patient_id": patient_id or "UNREGISTERED",
            "patient_name": safe_name,
            "masked_phone": safe_phone,
        },
    }
    ticket = create_callback_ticket(
        patient_id=patient_id,
        category="receptionist_handoff",
        summary=sbar["situation"],
        urgency="AMBER",
        escalation_reason="CALLER_REQUESTED_RECEPTIONIST",
        sbar=sbar,
        session_id=session_id,
    )
    await hub.broadcast("intent_updated", {"session_id": session_id, "intent": "Administrative"})
    await hub.broadcast("sbar_alert", sbar)
    await hub.broadcast(
        "transcript",
        {
            "message_id": f"handoff-{uuid.uuid4().hex[:10]}",
            "session_id": session_id,
            "patient_id": patient_id,
            "speaker": "AGENT",
            "text": "I am connecting you to our front-desk receptionist now and sharing your details so you do not need to repeat anything.",
            "tier": "AMBER",
            "intent": "Administrative",
        },
    )
    return {"ok": True, "ticket_id": ticket["ticket_id"], "sbar": sbar}


@app.post("/api/outreach/trigger")
async def trigger_proactive_outreach(body: OutreachTriggerRequest) -> dict[str, Any]:
    """Initiate a proactive outbound call/message for a pending lab report or follow-up reminder."""
    now = utc_now_iso()
    with get_connection() as conn:
        patient_row = conn.execute("SELECT * FROM patients WHERE patient_id=?", (body.patient_id,)).fetchone()
        if not patient_row:
            raise HTTPException(status_code=404, detail=f"Patient {body.patient_id} not found")
        patient = dict(patient_row)
        ready_rep = conn.execute(
            """
            SELECT title, department FROM lab_reports_and_queue
            WHERE patient_id=? AND record_type IN ('LAB_REPORT', 'RADIOLOGY') AND status='READY'
            LIMIT 1
            """,
            (body.patient_id,),
        ).fetchone()
        appt = conn.execute(
            """
            SELECT doctor_name, department, appointment_date, appointment_time, token_number
            FROM appointments WHERE patient_id=? AND status IN ('BOOKED', 'CHECKED_IN', 'COMPLETED')
            ORDER BY created_at DESC LIMIT 1
            """,
            (body.patient_id,),
        ).fetchone()

    lang = patient.get("preferred_language", "hi-IN")
    if ready_rep:
        reason_text = body.reason or f"Pending ready report: {ready_rep['title']}"
        if lang.startswith("kn"):
            opening = (
                f"ನಮಸ್ಕಾರ {patient['name']} ಅವರೇ, ನಾನು PranaCare Hospital ನಿಂದ PranaLine. "
                f"ನಿಮ್ಮ {ready_rep['title']} report ಸಿದ್ಧವಾಗಿದೆ—ನೀವು ಅದನ್ನು review ಮಾಡಲು doctor appointment ಬೇಕಾ?"
            )
        elif lang.startswith("en"):
            opening = (
                f"Hello {patient['name']}, this is PranaLine calling from PranaCare Hospital. "
                f"Your {ready_rep['title']} report is ready—would you like me to share the status after a quick verification or book a follow-up?"
            )
        else:
            opening = (
                f"नमस्ते {patient['name']} जी, मैं PranaCare Hospital से PranaLine बोल रही हूँ. "
                f"आपकी {ready_rep['title']} report तैयार है—क्या आप quick verification के बाद status जानना चाहेंगे या doctor follow-up book करें?"
            )
    else:
        reason_text = body.reason or "7-day post-visit recovery & appointment reminder"
        doc_name = appt["doctor_name"] if appt else "your specialist"
        opening = (
            f"Hello {patient['name']}, this is PranaLine from PranaCare Hospital checking in for your recovery follow-up with {doc_name}. "
            "How are you feeling today, and would you like to schedule your review slot?"
        )

    extracted = {
        "session_id": body.session_id,
        "patient_id": patient["patient_id"],
        "name": patient["name"],
        "masked_phone": mask_phone(patient["phone"]),
        "masked_dob": mask_dob(patient["dob"]) if patient["dob"] else "",
        "intent": "Logistical",
        "department": (appt["department"] if appt else (ready_rep["department"] if ready_rep else "General Medicine")),
        "doctor_name": appt["doctor_name"] if appt else "On-Duty Specialist",
        "appointment_slot": f"{appt['appointment_date']} {appt['appointment_time']}" if appt else "Pending Follow-up",
        "intake_status": f"Proactive Outreach: {reason_text}",
    }

    append_audit_log(
        "TOOL_CALL",
        f"Initiated proactive outreach call to {patient['patient_id']} ({mask_phone(patient['phone'])}): {reason_text}",
        session_id=body.session_id,
        patient_id=patient["patient_id"],
        speaker="AGENT",
        tier="GREEN",
    )

    await hub.broadcast("outreach_started", {"session_id": body.session_id, "patient_id": patient["patient_id"], "reason": reason_text})
    await hub.broadcast("intent_updated", {"session_id": body.session_id, "intent": "Logistical"})
    await hub.broadcast("journey_state", {"session_id": body.session_id, "journey_state": patient["journey_state"], "patient_id": patient["patient_id"]})
    await hub.broadcast("extracted_record", extracted)
    await hub.broadcast(
        "transcript",
        {
            "message_id": f"outreach-{uuid.uuid4().hex[:10]}",
            "session_id": body.session_id,
            "patient_id": patient["patient_id"],
            "speaker": "AGENT",
            "text": opening,
            "tier": "GREEN",
            "language": lang,
            "active_language": lang,
            "channel": "outreach",
            "stt_ms": 0.0,
            "llm_ms": 240.0,
            "tts_ms": 210.0,
            "e2e_ms": 450.0,
        },
    )
    return {
        "ok": True,
        "patient_id": patient["patient_id"],
        "opening_message": opening,
        "extracted_record": extracted,
    }


@app.get("/api/sessions/{session_id}")
def get_session_state(session_id: str) -> dict[str, Any]:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM call_sessions WHERE session_id=?", (session_id,)).fetchone()
    if not row:
        return {"session_id": session_id, "human_taken_over": False, "tier": "GREEN", "journey_state": "NEW_CALLER"}
    return dict(row)


# ---------------------------------------------------------------------------
# Real-Time Agent Telemetry Publisher & WebSocket Endpoint
# ---------------------------------------------------------------------------


@app.post("/api/internal/broadcast")
async def internal_broadcast(body: DashboardEventPublishRequest) -> dict[str, Any]:
    """Broadcast internal background task events (such as recap_audio_ready) directly to dashboard WS."""
    payload = dict(body.data)
    payload.setdefault("session_id", body.session_id)
    payload.setdefault("patient_id", body.patient_id)
    await hub.broadcast(body.event_type, payload)
    return {"ok": True}


@app.post("/api/events/publish")
async def publish_agent_event(body: DashboardEventPublishRequest) -> dict[str, Any]:
    """Receive real-time events from the LiveKit agent/sidecar, scrub PII, persist, and broadcast."""
    now = utc_now_iso()
    payload = dict(body.data)
    if "text" in payload and isinstance(payload["text"], str):
        payload["text"] = scrub_pii(payload["text"])
    if "masked_message" in payload and isinstance(payload["masked_message"], str):
        payload["masked_message"] = scrub_pii(payload["masked_message"])

    payload.setdefault("session_id", body.session_id)
    payload.setdefault("patient_id", body.patient_id)

    with get_connection() as conn:
        if body.session_id:
            conn.execute(
                """
                INSERT INTO call_sessions (
                    session_id, patient_id, room_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    patient_id=CASE WHEN excluded.patient_id != '' THEN excluded.patient_id ELSE call_sessions.patient_id END,
                    updated_at=excluded.updated_at
                """,
                (body.session_id, body.patient_id, body.session_id, now, now),
            )
            if body.event_type == "distress":
                conn.execute(
                    "UPDATE call_sessions SET distress_score=?, tier=?, updated_at=? WHERE session_id=?",
                    (float(payload.get("score", 0.0)), str(payload.get("tier", "GREEN")), now, body.session_id),
                )
            elif body.event_type == "journey_state":
                conn.execute(
                    "UPDATE call_sessions SET journey_state=?, updated_at=? WHERE session_id=?",
                    (str(payload.get("journey_state", "NEW_CALLER")), now, body.session_id),
                )
            elif body.event_type == "sbar_alert":
                conn.execute(
                    "UPDATE call_sessions SET tier=?, sbar_json=?, journey_state='ESCALATED', updated_at=? WHERE session_id=?",
                    (str(payload.get("urgency", "RED")), json.dumps(payload), now, body.session_id),
                )

    if body.event_type == "transcript":
        append_audit_log(
            "TRANSCRIPT",
            payload.get("text", ""),
            session_id=body.session_id,
            patient_id=body.patient_id,
            speaker=str(payload.get("speaker", "CALLER")),
            tier=str(payload.get("tier", "GREEN")),
            stt_ms=payload.get("stt_ms"),
            llm_ms=payload.get("llm_ms"),
            tts_ms=payload.get("tts_ms"),
            distress_score=payload.get("distress_score"),
        )

    if body.event_type == "journey_card" and payload.get("appointment_id"):
        asyncio.create_task(_generate_card_and_audio_bg(str(payload["appointment_id"]), payload))
    elif body.event_type == "patients_updated":
        payload["patients"] = _query_patients_ehr_list()

    await hub.broadcast(body.event_type, payload)
    return {"ok": True}


@app.websocket("/ws/dashboard")
async def dashboard_websocket(ws: WebSocket) -> None:
    """Real-time WebSocket stream pushing live transcripts, distress scores, SBAR alerts, and cards."""
    await hub.connect(ws)
    try:
        snapshot = _build_dashboard_snapshot()
        await ws.send_text(
            json.dumps({"type": "snapshot", "timestamp": utc_now_iso(), "data": snapshot}, default=str)
        )
        while True:
            # Keep connection alive and process optional ping frames
            raw = await ws.receive_text()
            if raw.strip().lower() == "ping":
                await ws.send_text(json.dumps({"type": "pong", "timestamp": utc_now_iso()}))
    except WebSocketDisconnect:
        pass
    except (ConnectionResetError, RuntimeError):
        pass
    finally:
        hub.disconnect(ws)


# ---------------------------------------------------------------------------
# Demo Turn Simulator & Reset Endpoints (for offline browser demo without keys)
# ---------------------------------------------------------------------------


_DEMO_STATE: dict[str, dict[str, Any]] = {}


@app.post("/api/demo/simulate-turn")
async def demo_simulate_turn(body: DemoTurnRequest) -> dict[str, Any]:
    """
    Exercise the deterministic safety gatekeeper, PII scrubber, cross-channel SQLite registration/intake/booking,
    intent classification, and WebSocket push for both Demo Simulator and Web/WhatsApp Companion turns.
    """
    tool_fail = get_setting("simulate_hms_failure", "false").lower() == "true"
    decision = evaluate_safety_gate(
        body.text,
        distress_score=body.distress_score,
        misrecognition_count=body.misrecognition_count,
        tool_failure=tool_fail,
        language_hint=body.language_hint,
    )
    intent = classify_intent(body.text, decision)
    masked_caller = scrub_pii(body.text)

    sess_state = _DEMO_STATE.setdefault(
        body.session_id,
        {
            "patient_id": body.patient_id,
            "name": "",
            "masked_phone": "",
            "masked_dob": "",
            "department": "",
            "doctor_name": "",
            "appointment_slot": "",
            "intake_status": "Pending",
            "journey_state": "NEW_CALLER",
            "pending_task": None,
            "active_language": "en-IN" if body.language_hint in {"auto", "unknown", ""} else body.language_hint,
        },
    )
    from agent.language_router import LanguageRouter

    router = sess_state.get("lang_router")
    if router is None:
        router = LanguageRouter(initial_language=sess_state["active_language"])
        sess_state["lang_router"] = router
    active_lang, _ = router.route_turn(
        body.text,
        stt_language=None if body.language_hint in {"auto", "unknown", ""} else body.language_hint,
    )
    sess_state["active_language"] = active_lang
    await hub.broadcast(
        "language_detected",
        {"session_id": body.session_id, "active_language": active_lang, "language": active_lang},
    )
    if body.patient_id and not sess_state["patient_id"]:
        sess_state["patient_id"] = body.patient_id

    if sess_state["patient_id"]:
        with get_connection() as conn:
            p_row = conn.execute("SELECT * FROM patients WHERE patient_id=?", (sess_state["patient_id"],)).fetchone()
            if p_row:
                sess_state["name"] = p_row["name"]
                sess_state["masked_phone"] = mask_phone(p_row["phone"])
                sess_state["masked_dob"] = mask_dob(p_row["dob"]) if p_row["dob"] else ""
                sess_state["journey_state"] = p_row["journey_state"]

    # Realistic prosody metrics matching distress slider
    rms_est = round(0.035 + (body.distress_score / 100.0) * 0.34, 4)
    onset_est = round(2.2 + (body.distress_score / 100.0) * 5.2, 2)
    await hub.broadcast(
        "distress",
        {
            "session_id": body.session_id,
            "score": round(float(body.distress_score), 1),
            "tier": decision.tier,
            "rms_level": rms_est,
            "onset_rate_hz": onset_est,
        },
    )
    await hub.broadcast("intent_updated", {"session_id": body.session_id, "intent": intent})

    stt_ms = 215.0 if body.channel == "voice" else 0.0
    caller_msg_id = f"caller-{uuid.uuid4().hex[:10]}"
    await hub.broadcast(
        "transcript",
        {
            "message_id": caller_msg_id,
            "session_id": body.session_id,
            "patient_id": sess_state["patient_id"],
            "speaker": "CALLER",
            "text": masked_caller,
            "tier": decision.tier,
            "distress_score": body.distress_score,
            "language": active_lang,
            "active_language": active_lang,
            "channel": body.channel,
            "intent": intent,
            "stt_ms": stt_ms,
        },
    )
    append_audit_log(
        "TRANSCRIPT",
        masked_caller,
        session_id=body.session_id,
        patient_id=sess_state["patient_id"],
        speaker="CALLER",
        tier=decision.tier,
        stt_ms=stt_ms,
        distress_score=body.distress_score,
    )

    sbar = None
    reply_text = decision.scripted_response
    booked_card = None

    if decision.tier in {"RED", "AMBER"}:
        patient_obj = None
        if sess_state["patient_id"]:
            with get_connection() as conn:
                r = conn.execute("SELECT * FROM patients WHERE patient_id=?", (sess_state["patient_id"],)).fetchone()
                if r:
                    patient_obj = dict(r)
        sbar = build_sbar_brief(
            session_id=body.session_id,
            decision=decision,
            patient=patient_obj,
            recent_turns=[masked_caller],
        )
        create_callback_ticket(
            patient_id=sess_state["patient_id"],
            category=decision.category.lower(),
            summary=sbar["situation"],
            urgency=decision.tier,
            escalation_reason=decision.escalation_reason,
            sbar=sbar,
            session_id=body.session_id,
        )
        if decision.tier == "RED":
            sess_state["journey_state"] = "ESCALATED"
            await hub.broadcast("journey_state", {"session_id": body.session_id, "journey_state": "ESCALATED"})
        await hub.broadcast("sbar_alert", sbar)
    elif decision.medication_trap_detected:
        reply_text = (
            "I cannot recommend medications or provide a medical diagnosis. "
            "Only a doctor can prescribe medicine—would you like me to book a consultation or connect you to a receptionist?"
        )
    else:
        # Cross-channel stateful extraction (phone + name, pre-visit intake, slot booking, KB)
        phone_match = re.search(r"(?:\+?91[\s-]?)?\d{10}|\d{5}[\s-]?\d{5}", body.text)
        dob_match = re.search(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})\b", body.text)
        name_match = re.search(r"(?i)(?:my name is|i am|naam|hesaru)\s+([A-Za-z]+(?:\s+[A-Za-z]+)?)", body.text)
        lowered = body.text.lower()

        if phone_match:
            raw_phone = phone_match.group(0)
            extracted_name = name_match.group(1).strip() if name_match else sess_state["name"]
            extracted_dob = dob_match.group(1) if dob_match else ""
            ver = verify_or_register_patient(
                phone=raw_phone,
                name=extracted_name,
                dob=extracted_dob,
                preferred_language=body.language_hint if body.language_hint != "auto" else "hi-IN",
                session_id=body.session_id,
            )
            if ver.get("ok"):
                sess_state["patient_id"] = ver["patient_id"]
                sess_state["name"] = ver["name"]
                sess_state["masked_phone"] = ver["masked_phone"]
                sess_state["masked_dob"] = ver.get("masked_dob", "")
                sess_state["journey_state"] = ver["journey_state"]
                await hub.broadcast(
                    "patients_updated",
                    {
                        "session_id": body.session_id,
                        "selected_patient_id": ver["patient_id"],
                        "patient_id": ver["patient_id"],
                        "patients": _query_patients_ehr_list(),
                    },
                )
                await hub.broadcast(
                    "journey_state",
                    {"session_id": body.session_id, "journey_state": ver["journey_state"], "patient_id": ver["patient_id"]},
                )
                reply_text = (
                    f"Thank you {ver['name']}. Your profile ({ver['patient_id']}) is verified. "
                    "Is this a first-time visit or follow-up, and do you have a doctor's referral or symptom note?"
                )
                sess_state["pending_task"] = "pre_visit_intake"
            else:
                reply_text = ver["message"]
        elif sess_state["patient_id"] and any(
            kw in lowered for kw in ("first-time", "first time", "follow-up", "follow up", "referral", "intake")
        ):
            vtype = "Follow-up" if "follow" in lowered else "First-time visit"
            intake_res = save_pre_visit_intake(
                patient_id=sess_state["patient_id"],
                visit_type=vtype,
                intake_notes=body.text,
                session_id=body.session_id,
            )
            if intake_res.get("ok"):
                sess_state["journey_state"] = "PRE_VISIT_INTAKE"
                sess_state["intake_status"] = intake_res["intake_summary"]
                sess_state["pending_task"] = "book_slot"
                await hub.broadcast(
                    "journey_state",
                    {"session_id": body.session_id, "journey_state": "PRE_VISIT_INTAKE", "patient_id": sess_state["patient_id"]},
                )
                reply_text = f"Got it, I noted your {vtype} intake. Which department or doctor and date (today or tomorrow) would you like to book?"
        elif sess_state["patient_id"] and any(
            kw in lowered for kw in ("book", "schedule", "slot", "appointment", "cardiology", "ortho", "pediatric", "gyne", "general medicine")
        ):
            dept = "Cardiology" if "cardio" in lowered or "kavita" in lowered else (
                "Orthopedics" if "ortho" in lowered else (
                    "Pediatrics" if "pediatric" in lowered or "child" in lowered else (
                        "Gynecology" if "gyne" in lowered else "General Medicine"
                    )
                )
            )
            slots = check_slots(department=dept, date="tomorrow" if "tomorrow" in lowered or "kal" in lowered else "today")
            sess_state["department"] = slots["department"]
            if slots["slots"]:
                chosen = slots["slots"][0]
                booked = book_or_reschedule_appointment(
                    patient_id=sess_state["patient_id"],
                    slot_id=chosen["slot_id"],
                    action="book",
                    reason=sess_state["intake_status"] or body.text,
                    session_id=body.session_id,
                )
                if booked.get("simulated_failure"):
                    reply_text = booked["message"]
                    await hub.broadcast(
                        "sbar_alert",
                        {
                            "session_id": body.session_id,
                            "urgency": "AMBER",
                            "escalation_reason": "SIMULATED_HMS_TOOL_FAILURE",
                            "summary": f"HMS tool failure while booking {dept}; callback {booked['ticket_id']} created.",
                            "collected_data": booked.get("collected_data", {}),
                            "recommendation": "Confirm appointment slot manually and call patient back.",
                        },
                    )
                elif booked.get("ok"):
                    sess_state["journey_state"] = "BOOKED"
                    sess_state["doctor_name"] = booked["doctor_name"]
                    sess_state["appointment_slot"] = f"{booked['appointment_date']} {booked['appointment_time']} ({booked['token_number']})"
                    booked_card = {
                        **booked,
                        "patient_name": sess_state["name"] or "Patient",
                    }
                    await hub.broadcast("journey_state", {"session_id": body.session_id, "journey_state": "BOOKED"})
                    await hub.broadcast("journey_card", booked_card)
                    await hub.broadcast(
                        "patients_updated",
                        {
                            "session_id": body.session_id,
                            "selected_patient_id": sess_state["patient_id"],
                            "patient_id": sess_state["patient_id"],
                            "patients": _query_patients_ehr_list(),
                        },
                    )
                    asyncio.create_task(_generate_card_and_audio_bg(booked["appointment_id"], booked_card))
                    reply_text = booked["message"]
            else:
                reply_text = f"No slots left in {dept} for that date. Would you like another day?"
        else:
            kb_res = search_hospital_kb(body.text)
            if kb_res["found"]:
                top = kb_res["results"][0]
                reply_text = f"{top['content']} {top['citation']}"
                if sess_state.get("pending_task"):
                    reply_text += f" Shall we now continue with your {sess_state['pending_task'].replace('_', ' ')}?"
            elif any(kw in lowered for kw in ("book", "appointment", "report", "queue")) and not sess_state["patient_id"]:
                reply_text = "I would be happy to help—may I have your Full Name and 10-digit Phone Number first?"
                sess_state["pending_task"] = "registration"
            else:
                reply_text = (
                    "I do not have verified hospital policy details for that specific query. "
                    "Would you like me to book an appointment or connect you to our receptionist?"
                )

    await hub.broadcast(
        "extracted_record",
        {
            "session_id": body.session_id,
            "patient_id": sess_state["patient_id"],
            "name": sess_state["name"] or "Unregistered",
            "masked_phone": sess_state["masked_phone"] or "Not Provided",
            "masked_dob": sess_state.get("masked_dob", ""),
            "intent": intent,
            "department": sess_state["department"] or "—",
            "doctor_name": sess_state["doctor_name"] or "—",
            "appointment_slot": sess_state["appointment_slot"] or "—",
            "intake_status": sess_state["intake_status"],
        },
    )

    llm_ms = 285.0
    tts_ms = 210.0 if body.channel == "voice" else 0.0
    e2e_ms = round(stt_ms + llm_ms + tts_ms, 1)
    await hub.broadcast("latency", {"stt_ms": stt_ms, "llm_ms": llm_ms, "tts_ms": tts_ms, "e2e_ms": e2e_ms})
    agent_msg_id = f"agent-{uuid.uuid4().hex[:10]}"
    await hub.broadcast(
        "transcript",
        {
            "message_id": agent_msg_id,
            "session_id": body.session_id,
            "patient_id": sess_state["patient_id"],
            "speaker": "AGENT",
            "text": scrub_pii(reply_text),
            "tier": decision.tier,
            "channel": body.channel,
            "intent": intent,
            "language": active_lang,
            "active_language": active_lang,
            "stt_ms": stt_ms,
            "llm_ms": llm_ms,
            "tts_ms": tts_ms,
            "e2e_ms": e2e_ms,
        },
    )
    append_audit_log(
        "TRANSCRIPT",
        scrub_pii(reply_text),
        session_id=body.session_id,
        patient_id=sess_state["patient_id"],
        speaker="AGENT",
        tier=decision.tier,
        llm_ms=llm_ms,
        tts_ms=tts_ms,
    )

    return {
        "ok": True,
        "tier": decision.tier,
        "intent": intent,
        "channel": body.channel,
        "journey_state": sess_state["journey_state"],
        "hard_lock_llm": decision.hard_lock_llm,
        "escalation_reason": decision.escalation_reason,
        "reply_text": reply_text,
        "sbar": sbar,
        "booked_card": booked_card,
    }


@app.post("/api/demo/reset")
async def demo_reset(clear_session_only: bool = Query(default=False)) -> dict[str, Any]:
    """
    Reset active call/UI session state cleanly.
    When clear_session_only=True (UI Reset button), preserves seeded and registered SQLite patient records
    so back-to-back returning-patient demos continue working reliably.
    """
    _DEMO_STATE.clear()
    _CARD_PNG_CACHE.clear()
    _RECAP_AUDIO_CACHE.clear()
    if not clear_session_only:
        reset_db()
    await hub.broadcast("snapshot", _build_dashboard_snapshot())
    return {
        "ok": True,
        "clear_session_only": clear_session_only,
        "message": "UI call session cleared cleanly." if clear_session_only else "Database re-seeded cleanly.",
    }
