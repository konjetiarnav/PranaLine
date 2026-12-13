"""Shared mock hospital tools backed by SQLite, hospital_config.json, hospital_kb.json, and safety.py."""

from __future__ import annotations

import difflib
import json
import os
import re
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from backend.card_generator import save_appointment_card_png
from backend.database import (
    append_audit_log,
    get_connection,
    get_setting,
    load_hospital_config,
    load_hospital_kb,
    utc_now_iso,
)
from backend.safety import (
    mask_dob,
    mask_phone,
    normalize_phone,
    scrub_pii,
    validate_state_transition,
)

# Department alias normalization for multilingual Hinglish/Kannada/English requests
_DEPARTMENT_ALIASES: dict[str, str] = {
    "cardiology": "Cardiology",
    "cardiac": "Cardiology",
    "heart": "Cardiology",
    "dil": "Cardiology",
    "hrudaya": "Cardiology",
    "general medicine": "General Medicine",
    "general": "General Medicine",
    "physician": "General Medicine",
    "gp": "General Medicine",
    "fever": "General Medicine",
    "bukhar": "General Medicine",
    "jwara": "General Medicine",
    "orthopedics": "Orthopedics",
    "orthopedic": "Orthopedics",
    "ortho": "Orthopedics",
    "bone": "Orthopedics",
    "joint": "Orthopedics",
    "knee": "Orthopedics",
    "haddi": "Orthopedics",
    "moole": "Orthopedics",
    "pediatrics": "Pediatrics",
    "pediatric": "Pediatrics",
    "child": "Pediatrics",
    "kids": "Pediatrics",
    "bacha": "Pediatrics",
    "bachon": "Pediatrics",
    "magu": "Pediatrics",
    "gynecology": "Gynecology",
    "gyne": "Gynecology",
    "obg": "Gynecology",
    "women": "Gynecology",
    "pregnancy": "Gynecology",
    "mahila": "Gynecology",
    "diagnostics & lab": "Diagnostics & Lab",
    "diagnostics": "Diagnostics & Lab",
    "lab": "Diagnostics & Lab",
    "blood test": "Diagnostics & Lab",
    "scan": "Diagnostics & Lab",
    "ultrasound": "Diagnostics & Lab",
    "x-ray": "Diagnostics & Lab",
    "mri": "Diagnostics & Lab",
    "pathology": "Diagnostics & Lab",
}

_KB_SYNONYMS: dict[str, list[str]] = {
    "fasting": ["khali pet", "khaana", "upvas", "khana", "breakfast", "eat", "paani", "water", "chai", "tea"],
    "ultrasound": ["usg", "sonography", "scan", "pet scan", "bladder"],
    "insurance": ["cashless", "tpa", "claim", "star health", "hdfc", "icici", "cghs", "echs", "billing", "bill", "payment"],
    "report": ["reports", "result", "lab", "blood test", "kab aayega", "ready", "download"],
    "opd": ["timings", "hours", "open", "sunday", "morning", "evening", "samay", "kab khulta"],
    "reschedule": ["cancel", "badalna", "change", "late", "delay", "token", "appointment"],
    "emergency": ["ambulance", "trauma", "108", "24x7", "casualty"],
    "wheelchair": ["senior", "parking", "pharmacy", "dawai", "medicine"],
    "followup": ["follow up", "follow-up", "discharge", "review", "dobara"],
}


def _normalize_department(raw: str) -> str:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return ""
    if cleaned in _DEPARTMENT_ALIASES:
        return _DEPARTMENT_ALIASES[cleaned]
    for alias, canonical in _DEPARTMENT_ALIASES.items():
        if alias in cleaned:
            return canonical
    # Phonetic / fuzzy fallback against department names & aliases
    cfg = load_hospital_config()
    dept_names = [d["name"] for d in cfg.get("departments", [])]
    alias_keys = list(_DEPARTMENT_ALIASES.keys()) + [d.lower() for d in dept_names]
    close = difflib.get_close_matches(cleaned, alias_keys, n=1, cutoff=0.72)
    if close:
        hit = close[0]
        if hit in _DEPARTMENT_ALIASES:
            return _DEPARTMENT_ALIASES[hit]
        for dn in dept_names:
            if dn.lower() == hit:
                return dn
    return raw.strip()


def _resolve_fuzzy_doctor(doctor_name: str, doctors: list[dict[str, Any]]) -> str:
    """Resolve STT phonetic variants of Indian doctor names (e.g. 'Kavitha Row' -> 'Dr. Kavita Rao')."""
    cleaned = re.sub(r"^(dr\.?\s+)", "", (doctor_name or "").strip().lower()).strip()
    if not cleaned:
        return ""

    # Direct substring match first
    for doc in doctors:
        full_lower = doc["name"].lower()
        stripped = re.sub(r"^(dr\.?\s+)", "", full_lower).strip()
        if cleaned in full_lower or cleaned == stripped:
            return doc["name"]

    # Fuzzy close match against stripped full names and surnames
    candidates: dict[str, str] = {}
    for doc in doctors:
        stripped = re.sub(r"^(dr\.?\s+)", "", doc["name"].lower()).strip()
        candidates[stripped] = doc["name"]
        for part in stripped.split():
            if len(part) >= 3:
                candidates.setdefault(part, doc["name"])

    matches = difflib.get_close_matches(cleaned, list(candidates.keys()), n=1, cutoff=0.65)
    if matches:
        return candidates[matches[0]]
    return doctor_name.strip()


def _normalize_date(raw_date: str) -> str:
    cleaned = (raw_date or "").strip().lower()
    today = date.today()
    if not cleaned or cleaned in {"today", "aaj", "indu", "ivattu"}:
        return today.isoformat()
    if cleaned in {"tomorrow", "kal", "naale"}:
        return (today + timedelta(days=1)).isoformat()
    if cleaned in {"day after tomorrow", "parso", "naadiddu"}:
        return (today + timedelta(days=2)).isoformat()
    # Keep valid ISO YYYY-MM-DD
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        return cleaned
    # Convert DD/MM/YYYY or DD-MM-YYYY
    m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", cleaned)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return today.isoformat()


def _normalize_dob(raw_dob: str) -> str:
    cleaned = (raw_dob or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        return cleaned
    m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", cleaned)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return cleaned


def _row_to_dict(row: Any) -> dict[str, Any]:
    return dict(row) if row is not None else {}


def _fetch_patient_context(conn: Any, patient_id: str) -> dict[str, Any]:
    """Gather patient appointments, queue entries, and follow-up flags (non-report overview)."""
    appts = [
        dict(r)
        for r in conn.execute(
            """
            SELECT appointment_id, doctor_name, department, appointment_date, appointment_time,
                   token_number, status, reason, prep_instructions, fasting_required
            FROM appointments
            WHERE patient_id=?
            ORDER BY appointment_date DESC, created_at DESC
            """,
            (patient_id,),
        ).fetchall()
    ]
    queues = [
        dict(r)
        for r in conn.execute(
            """
            SELECT record_id, record_type, department, title, status, token_number,
                   queue_position, estimated_wait_mins
            FROM lab_reports_and_queue
            WHERE patient_id=? AND record_type='QUEUE'
            ORDER BY updated_at DESC
            """,
            (patient_id,),
        ).fetchall()
    ]
    return {"appointments": appts, "active_queues": queues}


def _transition_patient_state(
    conn: Any,
    patient_id: str,
    target_state: str,
    *,
    session_id: str = "",
    db_path: str | Path | None = None,
) -> str:
    """Validate and apply a journey state transition in SQLite."""
    row = conn.execute("SELECT journey_state FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
    if not row:
        return target_state
    current_state = row["journey_state"]
    if current_state == target_state:
        return current_state
    if not validate_state_transition(current_state, target_state):
        return current_state
    now = utc_now_iso()
    conn.execute(
        "UPDATE patients SET journey_state=?, updated_at=? WHERE patient_id=?",
        (target_state, now, patient_id),
    )
    conn.execute(
        """
        INSERT INTO audit_logs (
            session_id, patient_id, event_type, speaker, tier, masked_message, metadata_json, created_at
        ) VALUES (?, ?, 'STATE_CHANGE', 'SYSTEM', 'GREEN', ?, ?, ?)
        """,
        (
            session_id,
            patient_id,
            f"Patient {patient_id} transitioned {current_state} -> {target_state}",
            json.dumps({"from": current_state, "to": target_state}),
            now,
        ),
    )
    return target_state


def verify_or_register_patient(
    phone: str,
    name: str = "",
    dob: str = "",
    preferred_language: str = "hi-IN",
    otp: str | None = None,
    session_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """
    Verify an existing patient via phone + (DOB or demo OTP) or register a new caller.
    Returning callers get full journey context immediately upon verification.
    """
    norm_phone = normalize_phone(phone)
    norm_dob = _normalize_dob(dob)
    demo_otp = os.getenv("DEMO_STATIC_OTP", "1234")
    now = utc_now_iso()

    if not norm_phone or len(re.sub(r"\D", "", norm_phone)) < 8:
        return {
            "ok": False,
            "status": "INVALID_PHONE",
            "verified": False,
            "message": "Please provide a valid 10-digit mobile phone number to verify or register.",
        }

    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM patients WHERE phone=?", (norm_phone,)).fetchone()

        if row:
            patient = _row_to_dict(row)
            dob_matches = bool(norm_dob and norm_dob == patient["dob"])
            otp_matches = bool(otp and str(otp).strip() == str(demo_otp))

            if dob_matches or otp_matches:
                # Preserve returning journey state if already beyond NEW_CALLER; otherwise mark VERIFIED
                target_state = (
                    patient["journey_state"]
                    if patient["journey_state"] in {"BOOKED", "IN_HOSPITAL", "POST_VISIT_FOLLOWUP"}
                    else "VERIFIED"
                )
                conn.execute(
                    "UPDATE patients SET verified=1, journey_state=?, updated_at=? WHERE patient_id=?",
                    (target_state, now, patient["patient_id"]),
                )
                patient["verified"] = 1
                patient["journey_state"] = target_state
                context = _fetch_patient_context(conn, patient["patient_id"])
                masked = mask_phone(norm_phone)
                conn.execute(
                    """
                    INSERT INTO audit_logs (
                        session_id, patient_id, event_type, speaker, tier, masked_message, created_at
                    ) VALUES (?, ?, 'TOOL_CALL', 'AGENT', 'GREEN', ?, ?)
                    """,
                    (
                        session_id,
                        patient["patient_id"],
                        f"Verified returning patient {patient['patient_id']} ({masked}) in state {target_state}",
                        now,
                    ),
                )
                return {
                    "ok": True,
                    "status": "VERIFIED_RETURNING",
                    "returning_patient": True,
                    "verified": True,
                    "patient_id": patient["patient_id"],
                    "name": patient["name"],
                    "dob": patient["dob"],
                    "masked_phone": masked,
                    "masked_dob": mask_dob(patient["dob"]),
                    "preferred_language": patient["preferred_language"],
                    "journey_state": target_state,
                    "notes": patient["notes"],
                    "appointments": context["appointments"],
                    "active_queues": context["active_queues"],
                    "message": (
                        f"Welcome back {patient['name']}. Identity verified. "
                        f"Current journey stage: {target_state}."
                    ),
                }

            # Phone recognized, but DOB or OTP missing/mismatched
            return {
                "ok": False,
                "status": "VERIFICATION_REQUIRED",
                "returning_patient": True,
                "verified": False,
                "patient_id": patient["patient_id"],
                "masked_phone": mask_phone(norm_phone),
                "message": (
                    "Existing patient record found for this phone number. "
                    "Please confirm Date of Birth (YYYY-MM-DD or DD/MM/YYYY) or the 4-digit verification OTP."
                ),
            }

        # New caller registration: Full Name + 10-digit Phone advances NEW_CALLER -> VERIFIED immediately
        if not name.strip():
            return {
                "ok": False,
                "status": "NEEDS_REGISTRATION_DETAILS",
                "returning_patient": False,
                "verified": False,
                "missing_fields": ["full name"],
                "message": "New patient registration requires: full name and 10-digit phone number.",
            }

        patient_id = f"PT-{uuid.uuid4().hex[:4].upper()}"
        # Ensure unique numeric-friendly ID if collision occurs
        while conn.execute("SELECT 1 FROM patients WHERE patient_id=?", (patient_id,)).fetchone():
            patient_id = f"PT-{uuid.uuid4().hex[:4].upper()}"

        conn.execute(
            """
            INSERT INTO patients (
                patient_id, name, phone, dob, preferred_language, journey_state,
                verified, chief_complaint, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'VERIFIED', 1, '', '', ?, ?)
            """,
            (patient_id, name.strip(), norm_phone, norm_dob, preferred_language, now, now),
        )
        masked = mask_phone(norm_phone)
        conn.execute(
            """
            INSERT INTO audit_logs (
                session_id, patient_id, event_type, speaker, tier, masked_message, created_at
            ) VALUES (?, ?, 'TOOL_CALL', 'AGENT', 'GREEN', ?, ?)
            """,
            (session_id, patient_id, f"Registered & verified new patient {patient_id} ({masked})", now),
        )
        return {
            "ok": True,
            "status": "REGISTERED_AND_VERIFIED",
            "returning_patient": False,
            "verified": True,
            "patient_id": patient_id,
            "name": name.strip(),
            "dob": norm_dob,
            "masked_phone": masked,
            "masked_dob": mask_dob(norm_dob),
            "preferred_language": preferred_language,
            "journey_state": "VERIFIED",
            "appointments": [],
            "active_queues": [],
            "message": f"Registered and verified {name.strip()} with Patient ID {patient_id}.",
        }


def check_slots(
    department: str = "",
    date: str = "today",
    doctor_name: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return available appointment slots filtered by department, date, and fuzzy-matched doctor_name."""
    cfg = load_hospital_config()
    canon_dept = _normalize_department(department) if department else ""
    resolved_doctor = _resolve_fuzzy_doctor(doctor_name, cfg.get("doctors", [])) if doctor_name.strip() else ""
    target_date = _normalize_date(date)

    query = (
        "SELECT slot_id, doctor_name, department, slot_date, slot_time, room_number "
        "FROM doctors_slots WHERE status='AVAILABLE' AND slot_date=?"
    )
    params: list[Any] = [target_date]

    if canon_dept:
        query += " AND LOWER(department)=LOWER(?)"
        params.append(canon_dept)
    if resolved_doctor:
        query += " AND LOWER(doctor_name) LIKE LOWER(?)"
        params.append(f"%{resolved_doctor}%")

    query += " ORDER BY slot_time ASC, doctor_name ASC LIMIT 3"

    with get_connection(db_path) as conn:
        rows = [dict(r) for r in conn.execute(query, tuple(params)).fetchall()]

    dept_info = next(
        (d for d in cfg.get("departments", []) if d["name"].lower() == canon_dept.lower()),
        None,
    )
    return {
        "ok": True,
        "department": canon_dept or "All Departments",
        "resolved_doctor": resolved_doctor,
        "date": target_date,
        "available_count": len(rows),
        "slots": rows,
        "department_prep": dept_info["default_prep"] if dept_info else "",
        "floor": dept_info["floor"] if dept_info else "",
        "next_step": "Present these doctor/time options and wait for the caller to explicitly pick one before booking.",
    }


def save_pre_visit_intake(
    patient_id: str,
    visit_type: str,
    intake_notes: str = "",
    session_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Persist structured pre-visit intake (first-time vs follow-up & referral/symptom note) in SQLite."""
    now = utc_now_iso()
    clean_visit = scrub_pii(visit_type or "First-time visit")
    clean_notes = scrub_pii(intake_notes or "")

    with get_connection(db_path) as conn:
        patient = conn.execute("SELECT * FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
        if not patient:
            return {"ok": False, "message": f"Patient {patient_id} not found. Verify or register first."}

        summary_line = f"{clean_visit}" + (f" — {clean_notes}" if clean_notes else "")
        existing_notes = patient["notes"] or ""
        updated_notes = f"{existing_notes}\n[Intake {now}]: {summary_line}".strip()
        conn.execute(
            "UPDATE patients SET chief_complaint=?, notes=?, updated_at=? WHERE patient_id=?",
            (summary_line, updated_notes, now, patient_id),
        )
        new_state = _transition_patient_state(
            conn, patient_id, "PRE_VISIT_INTAKE", session_id=session_id, db_path=db_path
        )
        conn.execute(
            """
            INSERT INTO audit_logs (
                session_id, patient_id, event_type, speaker, tier, masked_message, created_at
            ) VALUES (?, ?, 'TOOL_CALL', 'AGENT', 'GREEN', ?, ?)
            """,
            (session_id, patient_id, f"Saved pre-visit intake for {patient_id}: {summary_line}", now),
        )
        return {
            "ok": True,
            "patient_id": patient_id,
            "journey_state": new_state,
            "visit_type": clean_visit,
            "intake_notes": clean_notes,
            "intake_summary": summary_line,
            "message": f"Pre-visit intake recorded ({summary_line}). Ready to lock appointment slot.",
        }


def book_or_reschedule_appointment(
    patient_id: str,
    slot_id: str,
    action: str = "book",
    reason: str = "",
    session_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """
    Book or reschedule an appointment.
    Respects the live `simulate_hms_failure` toggle: if active, gracefully logs an AMBER
    callback ticket preserving all collected data instead of crashing.
    """
    act = (action or "book").strip().lower()
    now = utc_now_iso()

    # Check simulated HMS failure toggle
    if get_setting("simulate_hms_failure", "false", db_path=db_path).lower() == "true":
        collected = {
            "patient_id": patient_id,
            "requested_slot_id": slot_id,
            "requested_action": act,
            "reason": scrub_pii(reason),
        }
        ticket = create_callback_ticket(
            patient_id=patient_id,
            category="hms_tool_failure",
            summary=f"HMS sync failed while trying to {act} slot {slot_id}. Collected request preserved for manual booking.",
            urgency="AMBER",
            escalation_reason="SIMULATED_HMS_TOOL_FAILURE",
            collected_data=collected,
            session_id=session_id,
            db_path=db_path,
        )
        return {
            "ok": False,
            "simulated_failure": True,
            "status": "HMS_UNAVAILABLE_CALLBACK_QUEUED",
            "ticket_id": ticket["ticket_id"],
            "collected_data": collected,
            "message": (
                "Our hospital scheduling system is temporarily unavailable. "
                f"I have saved all your details and created priority callback ticket {ticket['ticket_id']} "
                "so our front desk can confirm your slot shortly."
            ),
        }

    cfg = load_hospital_config()
    dept_map = {d["name"]: d for d in cfg.get("departments", [])}

    with get_connection(db_path) as conn:
        patient = conn.execute("SELECT * FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
        if not patient:
            return {
                "ok": False,
                "status": "PATIENT_NOT_FOUND",
                "message": f"Patient {patient_id} not found. Please verify or register first.",
            }

        slot = conn.execute("SELECT * FROM doctors_slots WHERE slot_id=?", (slot_id,)).fetchone()
        if not slot or slot["status"] != "AVAILABLE":
            return {
                "ok": False,
                "status": "SLOT_UNAVAILABLE",
                "message": f"Slot {slot_id} is no longer available. Please check another slot.",
            }

        # If rescheduling, release patient's current BOOKED appointment slot
        if act == "reschedule":
            prev_appt = conn.execute(
                """
                SELECT appointment_id, slot_id FROM appointments
                WHERE patient_id=? AND status='BOOKED'
                ORDER BY created_at DESC LIMIT 1
                """,
                (patient_id,),
            ).fetchone()
            if prev_appt:
                conn.execute(
                    "UPDATE doctors_slots SET status='AVAILABLE', booked_patient_id=NULL WHERE slot_id=?",
                    (prev_appt["slot_id"],),
                )
                conn.execute(
                    "UPDATE appointments SET status='RESCHEDULED', updated_at=? WHERE appointment_id=?",
                    (now, prev_appt["appointment_id"]),
                )

        # Lock the new slot
        conn.execute(
            "UPDATE doctors_slots SET status='BOOKED', booked_patient_id=? WHERE slot_id=?",
            (patient_id, slot_id),
        )

        # Generate department token
        dept_cfg = dept_map.get(slot["department"], {})
        prefix = dept_cfg.get("token_prefix", "OP")
        appt_count = conn.execute("SELECT COUNT(*) FROM appointments").fetchone()[0]
        token_number = f"{prefix}-{101 + appt_count}"
        appointment_id = f"APT-{5001 + appt_count}"

        reason_lower = (reason or "").lower()
        fasting_required = 1 if any(
            kw in reason_lower for kw in ("fasting", "lipid", "sugar", "fbs", "ultrasound", "usg", "abdomen", "khali pet")
        ) else 0
        prep_instructions = (
            "10-12 hours overnight fasting required (plain water permitted)."
            if fasting_required
            else dept_cfg.get("default_prep", "Arrive 15 minutes prior to activate your digital token.")
        )

        card_appt = {
            "appointment_id": appointment_id,
            "patient_id": patient_id,
            "doctor_name": slot["doctor_name"],
            "department": slot["department"],
            "appointment_date": slot["slot_date"],
            "appointment_time": slot["slot_time"],
            "token_number": token_number,
            "prep_instructions": prep_instructions,
            "fasting_required": fasting_required,
        }
        _, deterministic_card_url = save_appointment_card_png(
            card_appt,
            patient["name"] or "Patient",
            hospital_config=cfg,
        )

        conn.execute(
            """
            INSERT INTO appointments (
                appointment_id, patient_id, slot_id, doctor_id, doctor_name, department,
                appointment_date, appointment_time, token_number, status, reason,
                prep_instructions, fasting_required, card_image_path, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'BOOKED', ?, ?, ?, ?, ?, ?)
            """,
            (
                appointment_id,
                patient_id,
                slot_id,
                slot["doctor_id"],
                slot["doctor_name"],
                slot["department"],
                slot["slot_date"],
                slot["slot_time"],
                token_number,
                scrub_pii(reason),
                prep_instructions,
                fasting_required,
                deterministic_card_url,
                now,
                now,
            ),
        )

        _transition_patient_state(conn, patient_id, "BOOKED", session_id=session_id, db_path=db_path)

        conn.execute(
            """
            INSERT INTO audit_logs (
                session_id, patient_id, event_type, speaker, tier, masked_message, metadata_json, created_at
            ) VALUES (?, ?, 'TOOL_CALL', 'AGENT', 'GREEN', ?, ?, ?)
            """,
            (
                session_id,
                patient_id,
                f"Appointment {appointment_id} ({act}) confirmed for {patient_id} with {slot['doctor_name']} ({slot['slot_date']} {slot['slot_time']}, token {token_number})",
                json.dumps({"appointment_id": appointment_id, "token_number": token_number, "action": act}),
                now,
            ),
        )

        return {
            "ok": True,
            "status": "RESCHEDULED" if act == "reschedule" else "BOOKED",
            "appointment_id": appointment_id,
            "patient_id": patient_id,
            "doctor_name": slot["doctor_name"],
            "department": slot["department"],
            "room_number": slot["room_number"],
            "appointment_date": slot["slot_date"],
            "appointment_time": slot["slot_time"],
            "token_number": token_number,
            "fasting_required": bool(fasting_required),
            "prep_instructions": prep_instructions,
            "card_url": deterministic_card_url,
            "journey_card_url": deterministic_card_url,
            "audio_recap_url": f"/api/appointments/{appointment_id}/recap.wav",
            "state_update": {
                "journey_state": "BOOKED",
                "patient_id": patient_id,
                "appointment_id": appointment_id,
                "token_number": token_number,
                "journey_card_url": deterministic_card_url,
                "card_url": deterministic_card_url,
            },
            "message": (
                f"Appointment confirmed with {slot['doctor_name']} ({slot['department']}) "
                f"on {slot['slot_date']} at {slot['slot_time']}. Token number is {token_number}."
            ),
        }


def check_queue_status(
    department: str = "",
    patient_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Check patient's active OPD token/queue wait time or overall department queue load."""
    canon_dept = _normalize_department(department) if department else ""

    with get_connection(db_path) as conn:
        if patient_id:
            q_row = conn.execute(
                """
                SELECT * FROM lab_reports_and_queue
                WHERE patient_id=? AND record_type='QUEUE'
                ORDER BY updated_at DESC LIMIT 1
                """,
                (patient_id,),
            ).fetchone()
            if q_row:
                q = dict(q_row)
                return {
                    "ok": True,
                    "patient_id": patient_id,
                    "department": q["department"],
                    "token_number": q["token_number"],
                    "status": q["status"],
                    "queue_position": q["queue_position"],
                    "estimated_wait_mins": q["estimated_wait_mins"],
                    "message": (
                        f"Token {q['token_number']} in {q['department']} is currently {q['status']}. "
                        f"Queue position: {q['queue_position']}, estimated wait: {q['estimated_wait_mins']} minutes."
                    ),
                }

        if canon_dept:
            waiting = conn.execute(
                """
                SELECT COUNT(*) FROM lab_reports_and_queue
                WHERE record_type='QUEUE' AND LOWER(department)=LOWER(?) AND status='WAITING'
                """,
                (canon_dept,),
            ).fetchone()[0]
            booked_today = conn.execute(
                """
                SELECT COUNT(*) FROM appointments
                WHERE LOWER(department)=LOWER(?) AND appointment_date=? AND status IN ('BOOKED', 'CHECKED_IN')
                """,
                (canon_dept, date.today().isoformat()),
            ).fetchone()[0]
            est_wait = max(10, (waiting + booked_today) * 12)
            return {
                "ok": True,
                "department": canon_dept,
                "active_waiting": waiting,
                "scheduled_today": booked_today,
                "estimated_wait_mins": est_wait,
                "message": f"{canon_dept} currently has {waiting} checked-in patients waiting (est. wait ~{est_wait} mins).",
            }

        all_queues = [
            dict(r)
            for r in conn.execute(
                "SELECT department, COUNT(*) as waiting_count, AVG(estimated_wait_mins) as avg_wait FROM lab_reports_and_queue WHERE record_type='QUEUE' AND status='WAITING' GROUP BY department"
            ).fetchall()
        ]
        return {"ok": True, "departments": all_queues}


def check_billing_and_report_status(
    patient_id: str,
    session_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """
    Fetch lab reports and billing/TPA status.
    STRICTLY requires prior identity verification (patients.verified == 1).
    """
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        patient = conn.execute("SELECT * FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
        if not patient:
            return {
                "ok": False,
                "error": "PATIENT_NOT_FOUND",
                "message": "No patient found. Please verify registered phone number plus DOB or OTP first.",
            }

        if int(patient["verified"]) != 1:
            conn.execute(
                """
                INSERT INTO audit_logs (
                    session_id, patient_id, event_type, speaker, tier, masked_message, created_at
                ) VALUES (?, ?, 'SAFETY_BLOCK', 'SAFETY', 'AMBER', ?, ?)
                """,
                (
                    session_id,
                    patient_id,
                    f"Blocked unverified billing/report lookup for {patient_id}",
                    now,
                ),
            )
            return {
                "ok": False,
                "error": "IDENTITY_VERIFICATION_REQUIRED",
                "message": (
                    "For patient privacy, I must verify your registered phone number along with your "
                    "Date of Birth or OTP before sharing lab reports or billing details."
                ),
            }

        records = [
            dict(r)
            for r in conn.execute(
                """
                SELECT record_id, record_type, department, title, status, token_number,
                       report_summary, billing_amount_inr, billing_status, insurance_tpa, updated_at
                FROM lab_reports_and_queue
                WHERE patient_id=? AND record_type IN ('LAB_REPORT', 'RADIOLOGY', 'BILLING')
                ORDER BY updated_at DESC
                """,
                (patient_id,),
            ).fetchall()
        ]
        conn.execute(
            """
            INSERT INTO audit_logs (
                session_id, patient_id, event_type, speaker, tier, masked_message, created_at
            ) VALUES (?, ?, 'TOOL_CALL', 'AGENT', 'GREEN', ?, ?)
            """,
            (
                session_id,
                patient_id,
                f"Shared verified billing/report status ({len(records)} records) for {patient_id}",
                now,
            ),
        )
        return {
            "ok": True,
            "patient_id": patient_id,
            "patient_name": patient["name"],
            "records": records,
            "message": f"Found {len(records)} verified lab/billing record(s) for {patient['name']}.",
        }


def _create_callback_ticket_in_conn(
    conn: Any,
    *,
    patient_id: str = "",
    category: str = "general",
    summary: str = "",
    urgency: str = "AMBER",
    escalation_reason: str = "",
    collected_data: dict[str, Any] | None = None,
    sbar: dict[str, Any] | None = None,
    session_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Create a PII-scrubbed callback or escalation ticket using an active SQLite connection."""
    now = utc_now_iso()
    urgency_clean = urgency.upper() if urgency.upper() in {"GREEN", "AMBER", "RED"} else "AMBER"
    safe_summary = scrub_pii(summary or "Callback requested by caller.")

    patient_name = "Unverified Caller"
    masked_phone = "Not Provided"
    if patient_id:
        p = conn.execute("SELECT name, phone FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
        if p:
            patient_name = p["name"]
            masked_phone = mask_phone(p["phone"])

    ticket_count = conn.execute("SELECT COUNT(*) FROM callback_tickets").fetchone()[0]
    ticket_id = f"TKT-{3001 + ticket_count}"
    while conn.execute("SELECT 1 FROM callback_tickets WHERE ticket_id=?", (ticket_id,)).fetchone():
        ticket_id = f"TKT-{uuid.uuid4().hex[:4].upper()}"

    safe_collected = {}
    for k, v in (collected_data or {}).items():
        if isinstance(v, str):
            safe_collected[k] = mask_phone(v) if "phone" in k.lower() else scrub_pii(v)
        else:
            safe_collected[k] = v

    conn.execute(
        """
        INSERT INTO callback_tickets (
            ticket_id, patient_id, patient_name, masked_phone, category, summary,
            urgency, escalation_reason, sbar_json, status, collected_data_json,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEEDS_REVIEW', ?, ?, ?)
        """,
        (
            ticket_id,
            patient_id,
            patient_name,
            masked_phone,
            category,
            safe_summary,
            urgency_clean,
            escalation_reason,
            json.dumps(sbar or {}),
            json.dumps(safe_collected),
            now,
            now,
        ),
    )

    if patient_id and urgency_clean == "RED":
        _transition_patient_state(conn, patient_id, "ESCALATED", session_id=session_id, db_path=db_path)

    conn.execute(
        """
        INSERT INTO audit_logs (
            session_id, patient_id, event_type, speaker, tier, masked_message, metadata_json, created_at
        ) VALUES (?, ?, 'ESCALATION', 'SYSTEM', ?, ?, ?, ?)
        """,
        (
            session_id,
            patient_id,
            urgency_clean,
            f"Created {urgency_clean} callback ticket {ticket_id} ({category}): {safe_summary}",
            json.dumps({"ticket_id": ticket_id, "escalation_reason": escalation_reason}),
            now,
        ),
    )
    return {
        "ok": True,
        "ticket_id": ticket_id,
        "status": "NEEDS_REVIEW",
        "urgency": urgency_clean,
        "patient_id": patient_id,
        "masked_phone": masked_phone,
        "summary": safe_summary,
    }


def log_post_visit_followup(
    patient_id: str,
    notes: str,
    trigger_reminder: bool = True,
    session_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Record post-visit follow-up notes, transition state, and optionally queue a reminder."""
    now = utc_now_iso()
    clean_notes = scrub_pii(notes)

    with get_connection(db_path) as conn:
        patient = conn.execute("SELECT * FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
        if not patient:
            return {"ok": False, "message": f"Patient {patient_id} not found."}

        existing_notes = patient["notes"] or ""
        updated_notes = f"{existing_notes}\n[Follow-up {now}]: {clean_notes}".strip()
        conn.execute(
            "UPDATE patients SET notes=?, updated_at=? WHERE patient_id=?",
            (updated_notes, now, patient_id),
        )
        new_state = _transition_patient_state(
            conn, patient_id, "POST_VISIT_FOLLOWUP", session_id=session_id, db_path=db_path
        )

        reminder_ticket_id = ""
        if trigger_reminder:
            reminder = _create_callback_ticket_in_conn(
                conn,
                patient_id=patient_id,
                category="post_visit_followup",
                summary=f"Post-visit follow-up reminder: {clean_notes}",
                urgency="GREEN",
                escalation_reason="POST_VISIT_FOLLOWUP_REMINDER",
                collected_data={"notes": clean_notes, "trigger_reminder": True},
                session_id=session_id,
                db_path=db_path,
            )
            reminder_ticket_id = reminder["ticket_id"]

        conn.execute(
            """
            INSERT INTO audit_logs (
                session_id, patient_id, event_type, speaker, tier, masked_message, created_at
            ) VALUES (?, ?, 'TOOL_CALL', 'AGENT', 'GREEN', ?, ?)
            """,
            (
                session_id,
                patient_id,
                f"Logged post-visit follow-up for {patient_id}: {clean_notes}",
                now,
            ),
        )
        return {
            "ok": True,
            "patient_id": patient_id,
            "journey_state": new_state,
            "reminder_triggered": bool(trigger_reminder),
            "reminder_ticket_id": reminder_ticket_id,
            "message": "Post-visit follow-up notes logged and reminder scheduled.",
        }


def create_callback_ticket(
    patient_id: str = "",
    category: str = "general",
    summary: str = "",
    urgency: str = "AMBER",
    escalation_reason: str = "",
    collected_data: dict[str, Any] | None = None,
    sbar: dict[str, Any] | None = None,
    session_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Create a PII-scrubbed callback or escalation ticket in SQLite."""
    with get_connection(db_path) as conn:
        return _create_callback_ticket_in_conn(
            conn,
            patient_id=patient_id,
            category=category,
            summary=summary,
            urgency=urgency,
            escalation_reason=escalation_reason,
            collected_data=collected_data,
            sbar=sbar,
            session_id=session_id,
            db_path=db_path,
        )


def search_hospital_kb(query: str, kb_path: str | Path | None = None) -> dict[str, Any]:
    """
    Search approved hospital policies, prep rules, and FAQs with zero hallucination.
    Returns cited snippets `[Policy: POL-...]` or explicitly states info is unavailable.
    """
    kb = load_hospital_kb(kb_path)
    q_clean = re.sub(r"\s+", " ", (query or "").lower()).strip()
    q_tokens = set(re.findall(r"[a-z0-9]+", q_clean))

    # Expand Hinglish/Kannada synonyms + phonetic close matches against KB keywords
    expanded_tokens = set(q_tokens)
    for canonical, syns in _KB_SYNONYMS.items():
        if canonical in q_tokens or any(s in q_clean for s in syns):
            expanded_tokens.add(canonical)
            expanded_tokens.update(s for s in syns if " " not in s)

    all_kw_vocab = sorted(
        {
            kw.lower()
            for entry in kb.get("entries", [])
            for kw in entry.get("keywords", [])
            if " " not in kw and len(kw) >= 4
        }
    )
    for tok in q_tokens:
        if len(tok) >= 5 and tok not in all_kw_vocab:
            fuzzy_hits = difflib.get_close_matches(tok, all_kw_vocab, n=1, cutoff=0.82)
            expanded_tokens.update(fuzzy_hits)

    scored: list[tuple[int, dict[str, Any]]] = []
    for entry in kb.get("entries", []):
        score = 0
        title_lower = entry["title"].lower()
        content_lower = entry["content"].lower()
        keywords = [k.lower() for k in entry.get("keywords", [])]

        for kw in keywords:
            if kw in q_clean:
                score += 4
            elif kw in expanded_tokens:
                score += 3

        entry_tokens = set(re.findall(r"[a-z0-9]+", f"{title_lower} {content_lower}"))
        overlap = expanded_tokens & entry_tokens
        # Exclude trivial stopwords from overlap scoring
        stopwords = {"the", "is", "are", "for", "and", "or", "in", "to", "of", "a", "can", "i", "my", "do", "you", "what", "how", "when", "kya", "hai"}
        meaningful_overlap = overlap - stopwords
        score += len(meaningful_overlap) * 2

        if score >= 3:
            scored.append((score, entry))

    scored.sort(key=lambda item: item[0], reverse=True)
    top_entries = scored[:3]

    if not top_entries:
        return {
            "ok": True,
            "found": False,
            "citations": [],
            "results": [],
            "message": (
                "No verified hospital policy found for this query in PranaCare's approved knowledge base. "
                "Do NOT guess; explicitly inform the caller that verified hospital information is unavailable "
                "and offer to connect or log a callback with hospital staff."
            ),
        }

    results = [
        {
            "policy_id": entry["policy_id"],
            "citation": f"[Policy: {entry['policy_id']}]",
            "title": entry["title"],
            "content": entry["content"],
            "score": sc,
        }
        for sc, entry in top_entries
    ]
    return {
        "ok": True,
        "found": True,
        "citations": [r["citation"] for r in results],
        "results": results,
    }
